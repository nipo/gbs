"""Type-Based Build Planner

This module implements the type-based build planner that finds transformation
paths from source file types to desired output file types.

The planner works backwards from outputs:

1. Query backends for passes that produce desired outputs
2. For each pass, check if inputs are satisfied by available source file types
3. Recursively plan for unsatisfied input types
4. Combine filter_vars from all selected passes
5. Return BuildPlan with pass chain and combined filter variables
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional
from pathlib import Path

from .passes import PassMetadata
from ..protocol import Backend, Pass
from ..repository.model import Repository, SourceFileSet
from ..project.model import OutputGroup, OutputFile
from ..ui.reporter import UIReporter

if TYPE_CHECKING:
    from ..remote.toolhost import ToolHost


def strip_type_suffixes(type_str: str) -> str:
    """Strip transform suffixes from a type string.

    Removes suffixes like "+gzip", "+base64" that are handled by
    post-processing dispatchers, not by the planner.

    Args:
        type_str: Type string like "ise-bitstream+gzip" or "gowin-fs"

    Returns:
        Base type without suffixes (e.g., "ise-bitstream")

    Examples:
        >>> strip_type_suffixes("ise-bitstream")
        "ise-bitstream"
        >>> strip_type_suffixes("ise-bitstream+gzip")
        "ise-bitstream"
        >>> strip_type_suffixes("gowin-fs+gzip+base64")
        "gowin-fs"
    """
    if '+' not in type_str:
        return type_str
    return type_str.split('+')[0]


class PlanningError(Exception):
    """Raised when build planning fails"""
    pass

class BuildPlan(UIReporter):
    """Result of build planning for one OutputGroup

    Contains the selected transformation chain (passes) and metadata
    needed to execute the plan.

    Attributes:
        output_group: The OutputGroup this plan is for
        passes: Ordered list of PassMetadata (in planning order)
        filter_vars: Merged filter variables from all passes + output_group
        repositories: List of repositories to search for sources
        types_with_library: Union of all file types requiring library classification
    """
    output_group: OutputGroup
    passes: list[PassMetadata]
    filter_vars: dict[str, Any]
    repositories: list[Repository]
    types_with_library: set[str]

    def __init__(self,
                 output_group: OutputGroup,
                 passes: list[PassMetadata],
                 filter_vars: dict[str, Any],
                 repositories: list[Repository],
                 types_with_library: set[str],
                 parent_reporter: Optional['UIReporter'] = None):
        # Initialize UIReporter
        UIReporter.__init__(
            self,
            reporter_name=f"Plan({output_group.name})",
            parent_reporter=parent_reporter
        )

        self.output_group = output_group
        self.passes = passes
        self.filter_vars = filter_vars
        self.repositories = repositories
        self.types_with_library = types_with_library

    def output_path(self, output: OutputFile) -> Path:
        """Path an output goal is created at.

        Every plan pass producing the output type, directly or through
        a terminal-type alias, may adjust the declared path. Those
        passes must agree on the result.

        Raises:
            PlanningError: If producing passes disagree on the path.
        """
        if strip_type_suffixes(output.type) != output.type:
            return output.path

        from ..build.type_aliases import sibling_aliases
        types = {output.type} | sibling_aliases(output.type)

        paths = {
            pm.name: pm.pass_obj.output_path(output.type, output.path)
            for pm in self.passes
            if pm.output_types & types
        }
        distinct = set(paths.values())
        if len(distinct) > 1:
            raise PlanningError(
                f"Passes disagree on the path of output {output}: "
                + ", ".join(f"{name} -> {path}" for name, path in sorted(paths.items()))
            )
        if distinct:
            return distinct.pop()
        return output.path

    def __str__(self) -> str:
        return (
            f"BuildPlan("
            f"output_group={self.output_group.name}, "
            f"{len(self.passes)} passes, "
            f"{len(self.filter_vars)} filter_vars)"
        )

@dataclass
class PartialPlan:
    required: set[str]
    acceptable: set[str]
    passes: list[str]

    def __hash__(self):
        return hash((
            tuple(sorted(self.outputs)),
            tuple(sorted(p.name for p in self.passes)),
        ))

class BuildPlanner(UIReporter):
    """Type-based iterative build planner

    Finds transformation paths from available source file types to
    desired output file types by querying backends for passes and
    working backwards.

    Backends are queried on every tool host. A pass contributed on
    several hosts is taken from the first host accepting it, so a
    remote host listed before the local one takes over the passes it
    can run. A pass needing a tool redirected to a remote host is
    only taken from that host.

    Example:
        planner = BuildPlanner(repositories, backends)
        plan = await planner.plan(output_group)
        print(f"Selected passes: {[p.name for p in plan.passes]}")
        print(f"Filter variables: {plan.filter_vars}")
    """

    def __init__(
        self,
        repositories: list[Repository],
        backends: list[Backend],
        project_config: dict[str, Any] | None = None,
        gbs_config: 'GBSConfig | None' = None,
        root_partition_template: Any = None,
        parent_reporter: Optional['UIReporter'] = None,
        partial_source_coverage: bool = False,
        tool_hosts: Optional[list['ToolHost']] = None,
        redirect_host: Optional[Callable[[str], Awaitable['ToolHost']]] = None,
    ):
        """Initialize planner

        Args:
            repositories: List of source repositories
            backends: List of backends that provide passes
            project_config: Project-level configuration (raw_config)
            gbs_config: GBS configuration (tools, etc.)
            root_partition_template: Optional root partition template to include file types from
            parent_reporter: Optional parent UIReporter (typically a Project)
            partial_source_coverage: Accept a chain that consumes only
                part of the available source types. A build must consume
                everything the repositories can offer, or the resulting
                artifact would silently omit sources; a partition
                validation only inspects what its validators can read and
                lists the rest as skipped, so it plans in this mode.
            tool_hosts: Hosts to query backends on, in order of
                preference. Defaults to the local host alone.
            redirect_host: Host a tool is redirected to, from its
                destination; it may raise RedirectDisabled. Without
                it, passes needing a redirected tool stay rejected.
        """
        # Initialize UIReporter
        UIReporter.__init__(
            self,
            reporter_name="BuildPlanner",
            parent_reporter=parent_reporter
        )

        self.repositories = repositories
        self.backends = backends
        self.project_config = project_config or {}
        self.gbs_config = gbs_config
        self.partial_source_coverage = partial_source_coverage
        if tool_hosts is None:
            from ..remote.toolhost import LocalToolHost
            tool_hosts = [LocalToolHost(gbs_config)]
        self.tool_hosts = tool_hosts
        self.redirect_host = redirect_host
        # Rejection log keyed by ("backend.name/pass.name", host name)
        # -> reason. Populated by _query_backends when a pass's probe
        # on a host returns a reason. Used only by the plan-failure
        # diagnostic.
        self._rejected_passes: dict[tuple[str, str], str] = {}
        # Every candidate chain the planner considered; kept so the
        # diagnostic can print the full search when no viable chain
        # remains.
        self._considered_chains: list[list[str]] = []

        # Compute available source file types. Repository sources are
        # only reachable through dependencies, so when the root
        # partition template is known and declares none, the repository
        # file types cannot enter the build and must not require a
        # consuming pass.
        self.available_source_types = set()
        if root_partition_template is None or root_partition_template.has_deps():
            for repo in repositories:
                self.available_source_types.update(repo.file_types())

        # Add file types from root partition template if provided
        if root_partition_template is not None:
            root_file_types = root_partition_template.get_all_file_types()
            self.available_source_types.update(root_file_types)
            self.debug(f"Added {len(root_file_types)} file types from root partition template")

        self.debug(
            f"Initialized planner with {len(repositories)} repositories, "
            f"{len(backends)} backends"
        )
        self.debug(
            f"Available source types: {sorted(self.available_source_types)}"
        )

    async def plan(self, output_group: OutputGroup) -> BuildPlan:
        """Plan build for an output group

        Finds a transformation chain from available sources to desired outputs.

        Args:
            output_group: Output group specification

        Returns:
            BuildPlan with selected passes and combined filter variables

        Raises:
            PlanningError: If no valid plan can be found

        Example:
            >>> og = OutputGroup(
            ...     name="simulation",
            ...     topcell="testbench",
            ...     filter_vars={"target-usage": "simulation"},
            ...     backend_config={"gbs.builtin.ghdl": {"vhdl_standard": "2008"}},
            ...     outputs=[OutputFile(type="ghdl-simulator", path=Path("sim"))]
            ... )
            >>> plan = await planner.plan(og)
        """
        self.info(f"Planning build for output group: {output_group.name}")

        # Extract desired output types, stripping transform suffixes
        # (e.g., "ise-bitstream+gzip" -> "ise-bitstream")
        # The suffixes are handled by post-processing dispatchers, not the planner
        raw_output_types = {output.type for output in output_group.outputs}
        output_types = {strip_type_suffixes(t) for t in raw_output_types}

        if output_types != raw_output_types:
            self.debug(
                f"Stripped transform suffixes: {sorted(raw_output_types)} -> {sorted(output_types)}"
            )

        # Get source types
        source_types = set(self.available_source_types)

        self.debug(f"Planning path {sorted(source_types)} -> {sorted(output_types)}")

        initial_plan = PartialPlan(required = output_types,
                                   acceptable = output_types,
                                   passes = [])

        # Reset per-plan diagnostic state so each plan() call reports
        # only its own search.
        self._rejected_passes = {}
        self._considered_chains = []

        possibilities = await self._progress_to_sources(output_group, source_types, initial_plan)

        self.debug(f"-> {possibilities}")

        # Record every full candidate the search enumerated, before
        # user filters kick in — the diagnostic lists these too.
        for pp in possibilities:
            self._considered_chains.append([p.name for p in pp.passes])

        selected = []
        for pp in possibilities:
            names = set(p.name for p in pp.passes)
            backends = set(p.backend_name for p in pp.passes)
            if set(output_group.require_passes) - names:
                continue
            if set(output_group.exclude_passes) & names:
                continue
            if set(output_group.require_backends) - backends:
                continue
            if set(output_group.exclude_backends) & backends:
                continue
            # Other flows would build a static design with a hole in it
            if output_group.dfx and not any(
                    getattr(p.pass_obj, "implements_dfx", False) for p in pp.passes):
                continue

            selected.append(pp)

        # Collapse plans that share the same pass set. Execution is
        # dataflow-driven (dispatchers drain a shared pending queue until
        # it stabilises), so two candidates that differ only in the
        # order the search discovered a shared producer are the same
        # plan. This arises with diamond dependencies, e.g. two passes
        # both consuming one synthesis netlist.
        unique: dict[frozenset[str], PartialPlan] = {}
        for pp in selected:
            unique.setdefault(frozenset(p.name for p in pp.passes), pp)
        selected = list(unique.values())

        # Prune non-minimal plans: a plan whose pass set is a strict
        # superset of another candidate's carries redundant passes
        pass_sets = [set(p.name for p in pp.passes) for pp in selected]
        selected = [pp for i, pp in enumerate(selected)
                    if not any(other < pass_sets[i] for other in pass_sets)]

        if not selected:
            raise PlanningError(self._format_plan_failure(
                output_group,
                source_types,
                output_types,
                "Cannot find passes",
            ))

        if len(selected) > 1:
            selected = self._precedence_select(selected)

        if len(selected) != 1:
            raise PlanningError(self._format_plan_failure(
                output_group,
                source_types,
                output_types,
                f"{len(selected)} viable plans remain",
                surviving=[([p.name for p in pp.passes],
                             {p.backend_name for p in pp.passes})
                            for pp in selected],
            ))

        # Collect union of all types_with_library from all passes
        types_with_library = set()
        for pass_meta in selected[0].passes:
            types_with_library.update(pass_meta.types_with_library)

        return BuildPlan(
            output_group = output_group,
            passes = selected[0].passes,
            filter_vars = self._combine_filter_vars(output_group, selected[0].passes),
            repositories = self.repositories,
            types_with_library = types_with_library,
            parent_reporter = self)
        
    def _precedence_select(self, plans: list[PartialPlan]) -> list[PartialPlan]:
        """Plans backend precedence keeps among viable ones

        Plans are compared on the backends they do not all share: the
        plans holding the highest-precedence such backend are kept. A
        plan made of shared backends only leaves precedence nothing to
        compare, and every plan is kept.
        """
        backend_sets = [{p.backend_name for p in pp.passes} for pp in plans]
        common = set.intersection(*backend_sets)
        bests = []
        for backends in backend_sets:
            own = backends - common
            if not own:
                return plans
            bests.append(max(self.backend_precedence(b) for b in own))
        top = max(bests)
        kept = [pp for pp, best in zip(plans, bests) if best == top]
        if len(kept) == 1:
            self.debug(f"Backend precedence {top} selects "
                       f"{' -> '.join(p.name for p in kept[0].passes)}")
        return kept

    def backend_precedence(self, backend_name: str) -> int:
        if self.gbs_config is None:
            return 0
        return self.gbs_config.precedence_of(backend_name)

    async def _progress_to_sources(self,
                             output_group: OutputGroup,
                             source_types: set(str),
                             partial_plan: PartialPlan) -> list[PartialPlan]:
        """Enumerate chains extending partial_plan back to the sources.

        A chain is only complete once it both consumes every source
        type and produces every requested output. Consuming the sources
        alone is not enough: an output group may request outputs made by
        unrelated passes, and stopping at the first one would leave the
        others without a producer.
        """
        if self._plan_complete(source_types, partial_plan):
            return [partial_plan]

        # Once the sources are consumed, the only reason to extend the
        # chain is a missing output. Passes that do not make one would
        # only add redundant chains for plan() to prune.
        sources_covered = not (source_types - partial_plan.acceptable)

        self.debug(
            f"{' '*len(partial_plan.passes)} to go: {partial_plan.required}/{partial_plan.acceptable} with {partial_plan.passes}"
        )

        candidates = await self._query_backends(output_group, partial_plan.acceptable)

        if not candidates:
            self.debug(f"No pass wanted to generate {partial_plan.acceptable}")
            return []

        self.debug(f"{' '*len(partial_plan.passes)} candidates: {candidates}")

        ret = []
        for p in candidates:
            if p in partial_plan.passes:
                self.debug(f"{' '*len(partial_plan.passes)} avoiding loop with {p}")
                continue

            # Check if this pass produces any of the types we can convert
            if not (p.output_types & partial_plan.acceptable):
                self.debug(f"{' '*len(partial_plan.passes)} does not fit {p}")
                continue

            if sources_covered and not (p.output_types & partial_plan.required):
                self.debug(f"{' '*len(partial_plan.passes)} produces no missing output {p}")
                continue

            # Calculate the new set of types we can accept
            # - Remove what this pass produces from required
            # - Add what this pass accepts as acceptable
            required = partial_plan.required - p.output_types
            acceptable = partial_plan.acceptable | p.input_types

            self.debug(f"{' '*len(partial_plan.passes)} with {p}, acceptable: {acceptable}, required: {required}")

            n = PartialPlan(acceptable = acceptable,
                            required = required,
                            passes = partial_plan.passes + [p])
            for sub in await self._progress_to_sources(output_group, source_types, n):
                if (self._plan_complete(source_types, sub)
                        or self._partial_plan_acceptable(source_types, sub)):
                    ret.append(sub)

        if self._partial_plan_acceptable(source_types, partial_plan):
            # This chain already answers the request; the caller tolerates
            # the source types it leaves unconsumed. Candidates that
            # extend it stay in the running, and plan() keeps whichever
            # is minimal.
            ret.append(partial_plan)

        return ret

    @staticmethod
    def _plan_complete(source_types: set, plan: PartialPlan) -> bool:
        """Whether a chain consumes every source type and yields every
        requested output.

        A requested output of a source type needs no producer: it is
        copied from the sources.
        """
        return (not (source_types - plan.acceptable)
                and not (plan.required - source_types))

    def _partial_plan_acceptable(self, source_types: set, plan: PartialPlan) -> bool:
        """Whether a chain leaving some source types unconsumed will do.

        Only in partial coverage mode, and only for a chain that:

        - produces every requested output not copied from the sources,
        - consumes at least one type the repositories provide — a chain
          reading nothing validates nothing,
        - and gives every one of its passes something to read, either
          from the sources or from another pass in the chain. Without
          this a terminal pass alone would qualify, its producer never
          being planned.
        """
        if not self.partial_source_coverage:
            return False
        if (plan.required - source_types) or not plan.passes:
            return False
        if not (source_types & plan.acceptable):
            return False

        produced = set()
        for p in plan.passes:
            produced |= p.output_types
        available = source_types | produced
        return all(p.input_types & available for p in plan.passes)

    async def _query_backends(
        self,
        output_group: OutputGroup,
        desired_outputs: set[str]
    ) -> list[PassMetadata]:
        """Query all backends on every tool host for passes that can help

        See __query_backend() for the host each pass is taken from.

        Args:
            output_group: Output group with backend configs
            desired_outputs: Set of desired output file types

        Returns:
            List of PassMetadata for candidate passes
        """
        candidates = []

        # Expand desired_outputs with terminal-type sibling aliases so
        # backends that only trigger on their historic vendor-prefixed
        # names still contribute when the user (or an upstream pass)
        # requests the canonical name.
        from ..build.type_aliases import sibling_aliases
        aliased_outputs = set(desired_outputs)
        for t in desired_outputs:
            aliased_outputs |= sibling_aliases(t)

        for backend in self.backends:
            # Get backend-specific config
            backend_config = output_group.backend_config.get(backend.name, {}).copy()

            # Merge output group's target into backend config
            # This makes target available to passes via self.config instead of self.project_config
            if output_group.target:
                backend_config['target'] = output_group.target
            if output_group.simulation:
                backend_config['simulation'] = output_group.simulation
            if output_group.dfx:
                backend_config['dfx'] = output_group.dfx.to_dict()

            # Apply -t/--tool and --tool-version overrides captured at
            # the top-level CLI onto this backend's config, right
            # before it reaches the pass. Overrides are keyed by
            # backend-name substring so `-t vivado=...` matches
            # gbs.builtin.vivado without the user typing the full
            # module path.
            if self.gbs_config is not None:
                backend_config = self.gbs_config.apply_backend_overrides(
                    backend.name, backend_config
                )

            candidates.extend(await self.__query_backend(backend, backend_config, aliased_outputs))

        return candidates

    async def __query_backend(
        self,
        backend: Backend,
        backend_config: dict[str, Any],
        requested_types: set[str],
    ) -> list[PassMetadata]:
        """Query a backend on every tool host, following redirections

        A pass a host rejects because a tool it needs is redirected to
        another host is taken from that host only, which is reached
        on first use through `redirect_host`. Of the other passes, the
        one of the first host accepting it is kept.

        Args:
            backend: Backend to query
            backend_config: Its configuration for the output group
            requested_types: Output types asked for

        Returns:
            Metadata of the accepted passes
        """
        contributions = []
        for host in self.tool_hosts:
            passes = await self.__contributions_get(host, backend, backend_config, requested_types)
            contributions.append((host, passes))

        # Pass name -> (destination, rejection key, reason on the host
        # that redirected it)
        redirected: dict[str, tuple[str, tuple[str, str], str]] = {}
        for host, passes in contributions:
            for pass_obj, reason in passes:
                if reason and pass_obj.redirect is not None:
                    redirected.setdefault(pass_obj.name, (
                        pass_obj.redirect, (f"{backend.name}/{pass_obj.name}", host.name), reason))

        for destination in dict.fromkeys(d for d, _, _ in redirected.values()):
            host = await self.__redirect_host_get(destination, redirected)
            if host is None:
                continue
            passes = await self.__contributions_get(host, backend, backend_config, requested_types)
            contributions.append((host, [
                (pass_obj, reason) for pass_obj, reason in passes
                if pass_obj.name in redirected and redirected[pass_obj.name][0] == destination
            ]))

        accepted: dict[str, tuple[str, PassMetadata]] = {}
        for host, passes in contributions:
            for pass_obj, reason in passes:
                key = f"{backend.name}/{pass_obj.name}"
                redirect = redirected.get(pass_obj.name)
                if redirect is not None and host.name != redirect[0]:
                    self.debug(f"{key} on {host.name} left out: its tool runs on {redirect[0]}")
                    continue
                if reason:
                    self._rejected_passes[(key, host.name)] = reason
                    self.debug(f"Probe rejected {key} on {host.name}: {reason}")
                    continue
                if pass_obj.name in accepted:
                    self.debug(
                        f"{key} on {host.name} superseded by "
                        f"{accepted[pass_obj.name][0]}"
                    )
                    continue
                accepted[pass_obj.name] = (host.name, PassMetadata(
                    pass_obj=pass_obj,
                    config=backend_config,
                    backend_name=backend.name,
                    requested_types=requested_types,
                ))

        for name, (destination, key, reason) in redirected.items():
            if name not in accepted:
                self._rejected_passes.setdefault(key, reason)

        return [metadata for _, metadata in accepted.values()]

    async def __contributions_get(self, host: 'ToolHost', backend: Backend,
                                 backend_config: dict[str, Any],
                                 requested_types: set[str]) -> list[tuple[Any, Optional[str]]]:
        """Passes a backend contributes on a host, with their probe verdict

        A backend the host cannot use contributes nothing; the reason
        is kept for the diagnostic.
        """
        from ..remote.toolhost import BackendUnavailable
        try:
            passes = await host.passes_contribute(
                backend, backend_config, requested_types, self.project_config)
        except BackendUnavailable as e:
            self._rejected_passes[(backend.name, host.name)] = e.reason
            self.debug(f"Backend {backend.name} unavailable on {host.name}: {e.reason}")
            return []
        self.debug(
            f"Backend {backend.name} contributed passes on {host.name}: "
            f"{[p for p, _ in passes]}"
        )
        return passes

    async def __redirect_host_get(self, destination: str,
                                 redirected: dict[str, tuple[str, tuple[str, str], str]]
                                 ) -> Optional['ToolHost']:
        """Host of a redirection, None when it may not be reached

        When it may not, the rejections of the passes redirected there
        carry the reason.
        """
        from ..remote.toolhost import RedirectDisabled
        if self.redirect_host is None:
            return None
        try:
            return await self.redirect_host(destination)
        except RedirectDisabled as e:
            for name, (d, key, reason) in redirected.items():
                if d == destination:
                    redirected[name] = (d, key, f"{reason}; {e.reason}")
            return None

    def _format_plan_failure(
        self,
        output_group: OutputGroup,
        source_types: set,
        output_types: set,
        headline: str,
        surviving: list[tuple[list[str], set[str]]] | None = None,
    ) -> str:
        """Assemble a diagnostic for the plan-failure exception.

        Lists every candidate chain the search enumerated and every
        pass a probe dropped, so the user can tell whether the plan
        failed because no chain exists, because a needed backend was
        filtered out, or because two backends both applied.
        """
        lines = [
            f"{headline} from {sorted(source_types)} "
            f"to {sorted(output_types)} for output group "
            f"{output_group.name!r}."
        ]

        if surviving:
            lines.append("")
            lines.append("Surviving plans (disambiguate with backend_precedence "
                         "or --precedence, or with require_backends or "
                         "require_passes):")
            for chain, backends in surviving:
                precedences = ", ".join(
                    f"{b}={self.backend_precedence(b)}" for b in sorted(backends))
                lines.append(f"  - {' -> '.join(chain)}  [{precedences}]")

        if self._considered_chains:
            lines.append("")
            lines.append("Considered chains:")
            for chain in self._considered_chains:
                lines.append(f"  - {' -> '.join(chain)}")

        if self._rejected_passes:
            lines.append("")
            lines.append("Passes dropped by probe() or host compatibility:")
            for (key, host), reason in sorted(self._rejected_passes.items()):
                lines.append(f"  - {key} on {host}: {reason}")

        return "\n".join(lines)

    def _combine_filter_vars(
        self,
        output_group: OutputGroup,
        passes: set[PassMetadata]
    ) -> dict[str, Any]:
        """Combine filter variables from output group and all passes

        Filter variables from passes are merged with output_group.filter_vars.
        Later variables override earlier ones. After that, every
        registered plugin's ``transform_filter_vars`` hook is invoked
        and its output is merged in, but only for keys not already
        present in the canonical set.

        Args:
            output_group: Output group with base filter_vars
            passes: Passes that contribute filter_vars

        Returns:
            Combined dictionary of filter variables
        """
        combined = dict(output_group.filter_vars)

        for pass_meta in passes:
            # Pass filter_vars override output_group filter_vars
            combined.update(pass_meta.filter_vars)

            if pass_meta.filter_vars:
                self.debug(
                    f"Pass {pass_meta.name} contributed filter_vars: "
                    f"{pass_meta.filter_vars}"
                )

        from ..plugins import get_plugin_registry
        registry = get_plugin_registry()
        for plugin in registry.get_all_plugins():
            extras = plugin.transform_filter_vars(combined)
            if not extras:
                continue
            self.debug(
                f"Plugin {plugin.name} contributed extra filter_vars: "
                f"{extras}"
            )
            for key, value in extras.items():
                if key in combined:
                    self.debug(
                        f"Plugin {plugin.name} tried to overwrite "
                        f"canonical {key}={combined[key]!r} with {value!r}; "
                        f"canonical value kept"
                    )
                    continue
                combined[key] = value

        return combined
