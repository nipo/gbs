"""Project loading and execution

Provides the Project class for loading, building, and managing GBS projects.
"""

import sys
import asyncio
import asyncclick as click

from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Optional, TYPE_CHECKING, AsyncIterable
from dataclasses import dataclass, field

from .model import ProjectModel
from ..logging import get_logger
from ..build import BuildContext
from ..build.task import ResourceTypology, BuildStep
from ..protocol import Backend
from ..plugins import get_plugin_registry
from ..repository.model import SourceFileSet, Repository

# Avoid circular imports by using TYPE_CHECKING
if TYPE_CHECKING:
    from ..config.model import GBSConfig
    from ..planner.planner import BuildPlan

logger = get_logger(__name__)


class LoadError(Exception):
    """Error loading project or configuration file"""
    pass


def _lazy_imports():
    """Lazy import to avoid circular dependencies"""
    from ..repository.loader import (
        load_project as load_project_model,
        load_repositories_from_project,
    )
    return load_project_model, load_repositories_from_project

from ..ui.reporter import UIReporter

class Project(UIReporter):
    """GBS Project execution context

    Manages a loaded project including its data model, repositories, and
    build configuration. Provides methods for building and managing the project.

    Attributes:
        model: The project data model (ProjectModel)
        repositories: List of loaded repositories
        path: Path to the project file
        gbs_config: Optional GBS configuration
    """
    model: ProjectModel
    repositories: list
    path: Optional[Path]
    gbs_config: Optional[any]

    # A build must consume every source type the repositories can
    # offer. Subclasses that only inspect part of the sources relax it.
    partial_source_coverage = False

    def __init__(self,
                 model: ProjectModel,
                 repositories: list,
                 path: Optional[Path],
                 gbs_config: Optional[any],
                 max_parallel: Optional[int] = None,
                 parent_reporter: Optional[UIReporter] = None,
                 resource_registry: Optional[any] = None,
                 shared_cache_root: Optional[Path] = None):
        # Initialize UIReporter (parent is Suite if building within a suite)
        UIReporter.__init__(self,
            reporter_name=f"Project({model.name})" if model.name else "Project",
            parent_reporter=parent_reporter
        )

        self.model = model
        self.repositories = repositories
        self.path = path
        self.gbs_config = gbs_config
        self.base_output_path = None  # Can be set for suite builds to scope output directories
        self.shared_cache_root = shared_cache_root  # Suite-shared cache root, None for single-project
        self.__realizations = None
        self.__remote_destination: Optional[str] = None
        self.__remote_keep = False
        self.__redirects_disabled: Optional[str] = None
        # Connected remote hosts by name, None outside hosts_open()
        self.__hosts: Optional[dict] = None
        self.__hosts_lock = asyncio.Lock()

        # Shared resource registry for cross-output-group dependencies.
        # When a suite passes one in, it spans the whole suite so identical
        # content-addressed intermediates are deduplicated across projects.
        if resource_registry is None:
            from ..build.registry import ResourceRegistry
            resource_registry = ResourceRegistry()
        self._resource_registry = resource_registry

        # Determine max_parallel using precedence chain:
        # 1. Explicitly provided parameter (command line will use this)
        # 2. Project config (model.max_parallel)
        # 3. GBS config (gbs_config.max_parallel)
        # 4. Default (4)
        if max_parallel is not None:
            self._max_parallel = max_parallel
        elif model.max_parallel is not None:
            self._max_parallel = model.max_parallel
        elif gbs_config is not None and gbs_config.max_parallel is not None:
            self._max_parallel = gbs_config.max_parallel
        else:
            self._max_parallel = 4  # Default

        # Shared semaphore for parallel execution across all output groups
        self._semaphore: Optional[asyncio.Semaphore] = None
    
    @property
    def semaphore(self) -> asyncio.Semaphore:
        """Get shared semaphore for all build contexts, creating it lazily if needed"""
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_parallel)
        return self._semaphore

    def set_max_parallel(self, max_parallel: int):
        """Override max_parallel setting (e.g., from command line)

        Args:
            max_parallel: Maximum number of parallel tasks

        Raises:
            ValueError: If semaphore already initialized
        """
        if self._semaphore is not None:
            raise ValueError("Cannot change max_parallel after semaphore is initialized")
        self._max_parallel = max_parallel

    def set_base_output_path(self, base_output_path: Path):
        """Set base output path for this project

        Used by suite executor to scope project builds to separate directories.

        Args:
            base_output_path: Base directory for build outputs
        """
        self.base_output_path = base_output_path

    def set_shared_cache_root(self, shared_cache_root: Path):
        """Set the root for content-addressed intermediates shared across projects.

        Used by SuiteExecutor to point all projects at the same cache root so
        identical intermediates produced from identical inputs are deduplicated
        through the shared ResourceRegistry.

        Args:
            shared_cache_root: Suite-scoped cache root path
        """
        self.shared_cache_root = shared_cache_root

    def remote_set(self, destination: str, keep: bool = False) -> None:
        """Plan with a remote host, see gbs.remote.RemoteHost.open()

        Args:
            destination: Configured remote host name or ssh destination
            keep: Have remote hosts keep their workspace, this one and
                those tools are redirected to
        """
        if self.__hosts is not None:
            raise RuntimeError("Cannot change the remote host while hosts are connected")
        self.__remote_destination = destination
        self.__remote_keep = keep

    def redirects_disable(self, reason: str) -> None:
        """Keep passes needing a tool redirected to a remote host rejected

        Args:
            reason: Why, added to their rejection reason
        """
        self.__redirects_disabled = reason

    @asynccontextmanager
    async def hosts_open(self):
        """Keep remote hosts connected for the enclosed work

        The remote host set by remote_set(), if any, is connected on
        entry; hosts tools are redirected to are connected when the
        planner first needs them, see redirect_host(). Nested uses share
        the connections of the outermost one, which closes them all on
        exit, whatever the outcome.

        Raises:
            RemoteHostError: If the remote host cannot be reached.
        """
        if self.__hosts is not None:
            yield
            return
        self.__hosts = {}
        try:
            if self.__remote_destination is not None:
                await self.__host_open(self.__remote_destination)
            yield
        finally:
            hosts, self.__hosts = self.__hosts, None
            results = await asyncio.gather(*(host.close() for host in hosts.values()),
                                           return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    async def __host_open(self, destination: str):
        """The connected remote host of a destination, connecting it if needed"""
        from ..remote.client import RemoteHost
        if self.__hosts is None:
            raise RuntimeError(f"Remote host {destination} is not connected; plan within hosts_open()")
        name = RemoteHost.host_config(destination, self.gbs_config).name
        async with self.__hosts_lock:
            host = self.__hosts.get(name)
            if host is None:
                host = await RemoteHost.open(destination, self.gbs_config, self.__remote_keep)
                self.__hosts[name] = host
        return host

    async def redirect_host(self, destination: str):
        """Tool host a tool is redirected to, connected until hosts_open() exits

        Raises:
            RedirectDisabled: If redirects_disable() was called.
            RemoteHostError: If the host cannot be reached.
        """
        from ..remote.toolhost import RedirectDisabled
        if self.__redirects_disabled is not None:
            raise RedirectDisabled(self.__redirects_disabled)
        host = await self.__host_open(destination)
        return host.tool_host

    def remote_host(self, name: str):
        """The connected remote host of a given name

        Raises:
            RuntimeError: If no such host is connected, see hosts_open().
        """
        host = None if self.__hosts is None else self.__hosts.get(name)
        if host is None:
            raise RuntimeError(f"Remote host {name} is not connected")
        return host

    @property
    def tool_hosts(self) -> list:
        """Hosts to plan on, in order of preference

        Hosts tools are redirected to are not listed, see
        redirect_host().

        Raises:
            RuntimeError: If a remote host is set but not connected,
                see hosts_open().
        """
        from ..remote.client import RemoteHost
        from ..remote.toolhost import LocalToolHost
        local = LocalToolHost(self.gbs_config)
        if self.__remote_destination is None:
            return [local]
        name = RemoteHost.host_config(self.__remote_destination, self.gbs_config).name
        if self.__hosts is None or name not in self.__hosts:
            raise RuntimeError(
                f"Remote host {self.__remote_destination} is not connected; "
                f"plan within hosts_open()"
            )
        return [self.__hosts[name].tool_host, local]

    def planner(self, output_group):
        """Planner for one output group, on the project's tool hosts"""
        from ..planner.planner import BuildPlanner
        return BuildPlanner(
            self.repositories,
            get_plugin_registry().get_all_backends(),
            self.model.raw_config,
            self.gbs_config,
            root_partition_template=self.planner_root_template(output_group),
            parent_reporter=self,
            partial_source_coverage=self.partial_source_coverage,
            tool_hosts=self.tool_hosts,
            redirect_host=self.redirect_host,
        )

    @classmethod
    def load_from_file(cls, path: Path, gbs_config=None,
                       parent_reporter: Optional[UIReporter] = None,
                       resource_registry: Optional[any] = None,
                       shared_cache_root: Optional[Path] = None) -> 'Project':
        """Load a project from a YAML file

        This is the primary factory method for creating Project instances.
        Loads the project definition and any referenced repositories.

        Args:
            path: Path to project.gbs.yaml file
            gbs_config: Optional GBSConfig for repository merging
            parent_reporter: Optional parent UIReporter (e.g., SuiteExecutor)
            resource_registry: Optional shared ResourceRegistry. SuiteExecutor
                passes one in so all projects share the same Resource singleton
                map and deduplicate identical content-addressed intermediates.
            shared_cache_root: Optional suite-shared cache root for
                content-addressed intermediates.

        Returns:
            Project instance

        Raises:
            LoadError: If project or repositories cannot be loaded

        Example:
            >>> proj = Project.load_from_file(Path("project.gbs.yaml"))
            >>> proj.build()
        """
        # Import loader functions lazily to avoid circular imports
        load_project_model, load_repositories_from_project = _lazy_imports()

        logger.info(f"Loading project: {path}")

        # Load the project data model
        try:
            project_model = load_project_model(path)
        except Exception as e:
            raise LoadError(f"Failed to load project from {path}: {e}")

        # Load repositories specified in the project
        repositories = load_repositories_from_project(
            project_model.raw_config,
            path.parent,
            gbs_config=gbs_config
        )

        return cls(
            model=project_model,
            repositories=repositories,
            path=path,
            gbs_config=gbs_config,
            parent_reporter=parent_reporter,
            resource_registry=resource_registry,
            shared_cache_root=shared_cache_root,
        )

    @classmethod
    def find_and_load(cls, start_path: Optional[Path] = None, gbs_config=None) -> 'Project':
        """Find and load a project from the current or parent directories

        Searches for project.gbs.yaml starting from start_path and walking
        up the directory tree.

        Args:
            start_path: Starting directory (defaults to current working directory)
            gbs_config: Optional GBSConfig

        Returns:
            Project instance

        Raises:
            LoadError: If no project file is found
        """
        if start_path is None:
            start_path = Path.cwd()

        current = start_path.resolve()

        # Walk up the directory tree
        while True:
            project_file = current / "project.gbs.yaml"
            if project_file.exists():
                return cls.load_from_file(project_file, gbs_config=gbs_config)

            # Move to parent directory
            parent = current.parent
            if parent == current:
                # Reached filesystem root
                break
            current = parent

        raise LoadError(f"No project.gbs.yaml found in {start_path} or parent directories")

    @property
    def root_library_name(self) -> str:
        """Library the root partition is built into."""
        return self.model.root_library_name

    def planner_root_template(self, output_group) -> Optional[any]:
        """Root partition template whose file types the planner must cover."""
        return self.model.get_root_partition_template(output_group)

    def filter_vars_finalize(self, plan: 'BuildPlan') -> None:
        """Last word on the plan's filter variables before resolution.

        The planner lets pass-contributed variables override the output
        group's. Nothing to change for a project build; subclasses whose
        variables come from a command line override this.
        """
        return

    def root_partitions(self, output_group, plan: 'BuildPlan') -> list:
        """Root partitions to resolve dependencies from."""
        template = self.model.get_root_partition_template(output_group)
        return [template.evaluate(plan.filter_vars, self.root_library_name)]

    async def realizations(
        self,
        output_group_names: Optional[list[str]] = None,
    ) -> AsyncIterable: # [PlanRealization]
        """Yield PlanRealization for each requested output group.

        Args:
            output_group_names: Restrict to output groups with these
                names. ``None`` means every output group defined in
                the project. Unknown names raise ValueError.
        """
        output_groups = self.__select_output_groups(output_group_names)

        if self.__realizations is not None:
            for p in self.__realizations:
                if output_group_names is None or p.plan.output_group.name in output_group_names:
                    yield p
            return

        # Plan build for the selected output groups
        logger.info("")
        logger.info(
            f"Planning build for {len(output_groups)} output group(s)..."
        )

        # Only cache when we planned the full set. A partial run must
        # not poison later calls that ask for a different subset.
        # Realizations dispatched with a remote host depend on the
        # connection they were dispatched on, which ends with
        # hosts_open(): they are never reused. Whether a redirected
        # tool involves one is only known once planned.
        cache = [] if output_group_names is None and self.__remote_destination is None else None

        for output_group in output_groups:
            plan = await self.planner(output_group).plan(output_group)
            self.filter_vars_finalize(plan)

            root_partitions = self.root_partitions(output_group, plan)

            # Resolve dependencies
            from ..repository.resolver import DependencyResolver
            resolver = DependencyResolver(plan.repositories, plan.filter_vars)
            source_fileset = resolver.resolve(root_partitions)

            realization = PlanRealization(
                project = self,
                plan = plan,
                source_fileset = source_fileset,
                dfx_filesets = self.__dfx_filesets(plan, source_fileset),
            )

            await realization.dispatch()

            if realization.segments.segments:
                cache = None
            if cache is not None:
                cache.append(realization)

            yield realization

        if cache is not None:
            self.__realizations = cache

    def __dfx_filesets(self, plan: 'BuildPlan',
                       static: SourceFileSet) -> dict[str, SourceFileSet]:
        """Resolve the sources of the reference modules of a DFX platform

        Each module is resolved on its own, dependencies included: they
        usually define the same entities, and must not meet in one
        synthesis run.

        Args:
            plan: Plan of an output group
            static: Resolved sources of the static design

        Returns:
            Partition name to the sources of its reference module, empty
            for a group that is no DFX platform

        Raises:
            PlanningError: If a reference module is part of the static design.
        """
        from ..planner.planner import PlanningError
        from ..repository.model import Partition
        from ..repository.resolver import DependencyResolver
        from .dfx import DfxPlatform

        dfx = plan.output_group.dfx
        if not isinstance(dfx, DfxPlatform):
            return {}

        filesets = {}
        for partition in dfx.partitions:
            if partition.reference in static.partitions:
                raise PlanningError(
                    f"Output group '{plan.output_group.name}': the static design depends "
                    f"on '{partition.reference}', the reference module of DFX partition "
                    f"'{partition.name}'. Remove it from the dependencies of the root "
                    f"partition, so that '{partition.instance}' is a black box."
                )
            if "." in partition.reference:
                root = Partition(name=f"{self.root_library_name}.dfx_{partition.name}",
                                 deps={partition.reference})
            else:
                # A root partition of the project: modules need no library
                template = self.model.root_partition_templates.get(partition.reference)
                if template is None:
                    raise PlanningError(
                        f"Output group '{plan.output_group.name}': the reference module "
                        f"of DFX partition '{partition.name}', '{partition.reference}', "
                        f"is no root partition of the project, nor library.partition")
                root = template.evaluate(plan.filter_vars, self.root_library_name)
            filesets[partition.name] = DependencyResolver(
                plan.repositories, plan.filter_vars).resolve([root])
        return filesets

    def __select_output_groups(
        self,
        output_group_names: Optional[list[str]],
    ) -> list:
        """Resolve `output_group_names` against the model.

        Returns the ordered list of output groups to consider. Raises
        ValueError with the list of known names when any requested
        name is unknown.
        """
        if output_group_names is None:
            return self.model.output_groups

        by_name = {og.name: og for og in self.model.output_groups}
        unknown = [n for n in output_group_names if n not in by_name]
        if unknown:
            known = ", ".join(sorted(by_name)) or "(none)"
            raise ValueError(
                f"Unknown output group(s): {', '.join(unknown)}. "
                f"Known: {known}"
            )
        # Preserve project-file order among the requested subset.
        requested = set(output_group_names)
        return [og for og in self.model.output_groups if og.name in requested]

    async def build(
        self,
        output_group_names: Optional[list[str]] = None,
    ):
        """Build the project

        Args:
            output_group_names: Restrict the build to these output
                groups. ``None`` builds every output group.

        Raises:
            ValueError: If a requested name is not defined in the
                project.
            Exception: If build fails.

        Example:
            >>> proj = Project.load_from_file(Path("project.gbs.yaml"))
            >>> await proj.build()
            >>> await proj.build(["simulation"])
        """
        async with self.hosts_open():
            realizations = []
            async for realization in self.realizations(output_group_names):
                realizations.append(realization)

            # Execute all output groups concurrently.
            # Cross-output-group dependencies resolve naturally through
            # the shared resource registry: if group A produces a file
            # that group B consumes, both reference the same Resource
            # future, so group B's task blocks until group A's completes.
            for realization in realizations:
                logger.info(f"  Realizing build plan {realization.plan}...")
                await realization.execute()

    async def clean(
        self,
        dry_run: bool = False
    ):
        """Clean the project

        Delegates to each output group's realization to clean their build artifacts.
        Dispatchers decide what paths to clean based on what they created.
        If base output path becomes empty, it is also removed.

        Args:
            dry_run: If True, show what would be deleted without actually deleting
        """
        # Track all cleaned paths to check if base output path becomes empty
        all_cleaned_paths = set()

        # Clean each realization by asking its dispatchers what to clean
        async with self.hosts_open():
            async for realization in self.realizations():
                # Cleaning deletes this group's outputs and the shared
                # cache entries it produced, so it waits for any run
                # using either.
                locks = (nullcontext() if dry_run
                         else realization.build_ctx.tree_locks(cache_exclusive=True))
                async with locks:
                    cleaned_paths = realization.clean(dry_run)
                all_cleaned_paths |= cleaned_paths
            
    async def show_graph(self, diagram_path: Optional[Path] = None):
        """Show build dependency graph

        Displays detailed information about the build plan including source files,
        passes, outputs, library dependencies, and build task graph.

        Args:
            diagram_path: Optional path to save graphviz diagram (SVG format)

        Example:
            >>> proj = Project.load_from_file(Path("project.gbs.yaml"))
            >>> await proj.show_graph()
            >>> await proj.show_graph(diagram_path=Path("build_graph.svg"))
        """
        async with self.hosts_open():
            async for realization in self.realizations():
                if diagram_path:
                    realization.task_graph_diagram(diagram_path)
                else:
                    realization.task_graph_show()

    async def get_source_files(
        self,
        output_group_names: Optional[list[str]] = None
    ) -> dict[str, set[Path]]:
        """Get source files for output groups without building

        Runs planning phase only to extract source file lists.
        Useful for determining if a project needs rebuilding.

        Args:
            output_group_names: Which output groups to plan for (None = all)

        Returns:
            Dict mapping output_group_name -> set of source file paths

        Example:
            >>> sources = await project.get_source_files(["simulation"])
            >>> sources
            {'simulation': {Path('src/top.vhd'), Path('src/uart.vhd')}}
        """
        result = {}
        async with self.hosts_open():
            async for realization in self.realizations(output_group_names):
                source_files = {sf.path for sf in realization.source_fileset.get_all_files()}
                result[realization.plan.output_group.name] = source_files
        return result

    async def needs_rebuild(
        self,
        changed_files: set[Path],
        output_group_names: Optional[list[str]] = None,
        always_rebuild_patterns: Optional[list[str]] = None
    ) -> tuple[bool, str]:
        """Check if project needs rebuild based on changed files

        Args:
            changed_files: Set of changed file paths (absolute)
            output_group_names: Which output groups to check
            always_rebuild_patterns: Glob patterns that always trigger rebuild

        Returns:
            (needs_rebuild, reason) tuple

        Example:
            >>> needs, reason = await project.needs_rebuild(
            ...     changed_files={Path("src/uart.vhd").resolve()},
            ...     always_rebuild_patterns=["**/*.gbs.yaml"]
            ... )
            >>> needs, reason
            (True, "Source file changed in simulation: uart.vhd")
        """
        from pathlib import PurePath

        # Check always_rebuild_patterns first
        if always_rebuild_patterns:
            for changed_file in changed_files:
                for pattern in always_rebuild_patterns:
                    if PurePath(changed_file).match(pattern):
                        return (True, f"Always-rebuild pattern matched: {pattern} ({changed_file.name})")

        # Get source files for relevant output groups
        sources_by_group = await self.get_source_files(output_group_names)

        # Check if any changed file is in the source files
        for group_name, source_files in sources_by_group.items():
            # Resolve all source files to absolute paths for comparison
            resolved_sources = {f.resolve() for f in source_files}

            # Check for overlap with changed files
            overlapping_files = changed_files & resolved_sources

            if overlapping_files:
                # Get first overlapping file for message
                first_file = next(iter(overlapping_files))
                return (True, f"Source file changed in {group_name}: {first_file.name}")

        # No overlap found
        return (False, "No source files changed")

    def __str__(self) -> str:
        return f"Project({self.model.name}, {len(self.model.output_groups)} output groups, {len(self.repositories)} repositories)"

class ConfigFingerprintStep(BuildStep):
    """Build step that writes the config fingerprint file.

    Compares the effective configuration against the existing fingerprint
    file content. Only rewrites when content changes, preserving timestamps
    for incremental builds.
    """

    _EMIT_UI_PROGRESS = False

    def __init__(self, context, fingerprint_data: dict, output):
        import json
        super().__init__(context, "config-fingerprint")
        self._content = json.dumps(fingerprint_data, sort_keys=True, indent=2) + "\n"
        self._output = output
        # Output resource depends on this step completing
        output.depends_on.add(self)
        self.expected_by.add(output)

    async def work(self):
        path = self._output.path
        path.parent.mkdir(parents=True, exist_ok=True)

        try:
            existing = path.read_text()
        except FileNotFoundError:
            existing = None

        if existing != self._content:
            path.write_text(self._content)


class PlanRealization:
    def __init__(self,
                 project: Project,
                 plan: 'BuildPlan',
                 source_fileset: SourceFileSet,
                 dfx_filesets: Optional[dict[str, SourceFileSet]] = None):
        plugin_registry = get_plugin_registry()
        backends = plugin_registry.get_all_backends()
        backend_names = plugin_registry.list_backends()


        self.project = project
        self.plan = plan
        self.source_fileset = source_fileset
        # Names of the registered generic dispatchers, by plugin
        self.generic_dispatchers: dict[str, list[str]] = {}

        # Use the project's shared semaphore so all output groups share parallelism limit
        self.build_ctx: BuildContext = BuildContext(
            project = self.project.model,
            gbs_config = self.project.gbs_config,
            semaphore = self.project.semaphore,
            base_output_path = self.project.base_output_path,
            parent_reporter = self.plan,
            resource_registry = self.project._resource_registry,
            shared_cache_root = self.project.shared_cache_root)

        self.build_ctx.plan = plan
        self.build_ctx.source_fileset = source_fileset
        self.build_ctx.dfx_filesets = dfx_filesets or {}

        num_files = len(self.source_fileset.get_all_files())
        # Extract unique library names from partition names (library.partition format)
        library_names = {p.split('.', 1)[0] for p in self.source_fileset.partitions}
        num_libs = len(library_names)
        num_partitions = len(self.source_fileset.partitions)
        logger.info(f"  Output group '{self.plan.output_group.name}':")
        logger.info(f"    Topcell: {self.plan.output_group.topcell}")
        logger.info(f"    Sources: {num_files} files in {num_partitions} partitions ({num_libs} libraries)")
        logger.info(f"    Passes: {self.plan.passes}")
        logger.info(f"    Outputs: {len(self.plan.output_group.outputs)}")
        logger.info(f"Dispatching output group '{self.plan.output_group.name}'...")
        
        # Set topcell and library for this output group
        self.build_ctx.set_output_group_context(
            topcell = self.plan.output_group.topcell,
            topcell_library = self.project.root_library_name,
            output_group = self.plan.output_group
        )

        # Populate pending work queue from plan's source fileset
        # Pass types_with_library from plan so only declared types get library classification
        self.build_ctx.populate_pending(self.source_fileset, self.plan.types_with_library)

        # Register build definition files as DEFINITION resources
        self._register_definition_files()

        # Add output goals to pending queue. get_resource() auto-aliases
        # terminal file types (bitstream, synthesis-report, pnr-report,
        # simulator) with their vendor-prefixed siblings, so an output
        # written with any name in that family still matches whichever
        # producer name the picked backend chose.
        for output in self.plan.output_group.outputs:
            output_path = self.plan.output_path(output).resolve()
            output_resource = self.build_ctx.get_resource(
                output_path,
                file_type=output.type,
                typology=ResourceTypology.OUTPUT,
                generated_by=None,  # No producer yet
            )
            self.build_ctx.add_pending(output_resource)
            logger.debug(f"  Added output goal: {output.type} -> {output_path}")

        # Register dispatchers for this plan (into BuildContext). Passes
        # running on a remote host are dispatched by their segment.
        from ..remote.execution import PlanSegments, RemoteSegmentDispatcher
        self.segments = PlanSegments(self.plan)
        for pass_metadata in self.plan.passes:
            segment = self.segments.segment_of(pass_metadata)
            if segment is None:
                dispatchers = pass_metadata.pass_obj.dispatchers(self.build_ctx)
            elif segment.passes[0] is pass_metadata:
                dispatchers = [RemoteSegmentDispatcher(self.build_ctx, self, segment)]
            else:
                dispatchers = []
            for dispatcher in dispatchers:
                self.build_ctx.register_dispatcher(dispatcher)
                logger.info(f"  Registered dispatcher: {dispatcher.name}")

        generic = self.generic_dispatchers_of(self.build_ctx, self.plan.output_group)
        self.generic_dispatchers_register(self.build_ctx, generic)
        self.generic_dispatchers = {
            plugin: [d.name for d in dispatchers] for plugin, dispatchers in generic.items()
        }

    # Dispatch rounds before giving up on convergence. Each remote
    # segment dispatch takes rounds of its own, once the queue settles.
    DISPATCH_ITERATIONS = 20

    @staticmethod
    def generic_dispatchers_of(build_ctx: BuildContext, output_group) -> dict[str, list]:
        """The generic dispatchers of every plugin, by plugin name

        An output group may opt out of specific ones by name via
        exclude_dispatchers. Plugins left without any are left out.
        """
        excluded_dispatchers = set(output_group.exclude_dispatchers)
        seen_dispatchers = set()
        found: dict[str, list] = {}

        for plugin in get_plugin_registry().get_all_plugins():
            for dispatcher in plugin.generic_dispatchers(build_ctx):
                seen_dispatchers.add(dispatcher.name)
                if dispatcher.name in excluded_dispatchers:
                    logger.info(f"  Excluding generic dispatcher: {dispatcher.name}")
                    continue
                found.setdefault(plugin.name, []).append(dispatcher)

        unknown_excluded = excluded_dispatchers - seen_dispatchers
        if unknown_excluded:
            logger.warning(
                f"Output group '{output_group.name}' excludes unknown "
                f"generic dispatcher(s): {', '.join(sorted(unknown_excluded))}"
            )
        return found

    @staticmethod
    def generic_dispatchers_register(build_ctx: BuildContext, generic: dict[str, list]) -> None:
        """Register generic dispatchers, see generic_dispatchers_of()"""
        for dispatchers in generic.values():
            for dispatcher in dispatchers:
                build_ctx.register_dispatcher(dispatcher)
                logger.info(f"  Registered generic dispatcher: {dispatcher.name}")

    def _register_definition_files(self):
        """Register build definition files as DEFINITION resources.

        These are files that influence the build plan: GBS configs,
        the project file, repository definition files, and a config
        fingerprint that captures the effective merged configuration.

        The fingerprint resource is registered but NOT written here —
        it is only written during an actual build (see _write_config_fingerprint).
        """
        definition_paths = set()

        # GBS config files
        if self.project.gbs_config:
            for p in self.project.gbs_config.loaded_files:
                definition_paths.add(p)

        # Project file
        if self.project.path:
            definition_paths.add(self.project.path.resolve())

        # Repository definition files
        for repo in self.plan.repositories:
            for p in repo.definition_files:
                definition_paths.add(p)

        # DFX partition description files, unless they are sources: a
        # plugin may generate HDL from them, and a path has one typology
        definition_files = getattr(self.plan.output_group.dfx, "definition_files", None)
        if definition_files is not None:
            sources = {r.path for r in self.build_ctx.filter_pending()}
            definition_paths.update(p for p in definition_files() if p not in sources)

        # Register each as a DEFINITION resource
        for path in sorted(definition_paths):
            if path.exists():
                resource = self.build_ctx.get_resource(
                    path,
                    file_type="build-definition",
                    typology=ResourceTypology.DEFINITION,
                )
                self.build_ctx.add_pending(resource)

        # Config fingerprint — a build step that writes the effective
        # merged config to a file, only when content changes.
        fp_path = self.build_ctx.output_path / "gbs-config-fingerprint.json"
        fp_resource = self.build_ctx.get_resource(
            fp_path.resolve(),
            file_type="build-definition",
            typology=ResourceTypology.DEFINITION,
        )
        self.build_ctx.add_pending(fp_resource)

        ConfigFingerprintStep(
            self.build_ctx,
            self.fingerprint_data_build(self.plan, self.project.gbs_config),
            fp_resource)

    @staticmethod
    def fingerprint_data_build(plan: 'BuildPlan',
                               gbs_config: Optional['GBSConfig']) -> dict:
        """Configuration a build's outputs depend on, for the config
        fingerprint.

        Backend configuration is taken from the planned passes, as
        they received it, CLI tool overrides included.
        """
        fingerprint_data = {
            "output_group": plan.output_group.name,
            "topcell": plan.output_group.topcell,
            "filter_vars": plan.filter_vars,
            "target": plan.output_group.target,
            "backend_config": {pm.backend_name: pm.config for pm in plan.passes},
            "passes": [pm.pass_obj.name for pm in plan.passes],
        }
        if gbs_config:
            fingerprint_data["tools"] = [
                {"name": t.name, "variant": t.variant, "config": t.config}
                for t in gbs_config.tools
            ]
        return fingerprint_data

    async def dispatch(self, max_iterations = DISPATCH_ITERATIONS) -> None:
        # Run dispatcher iteration
        iterations = await self.build_ctx.run_dispatcher_iteration(
            max_iterations=max_iterations
        )
        logger.info(f"  Converged after {iterations} iteration(s)")

        # A partial coverage plan leaves the sources its passes cannot
        # read on purpose; any other plan must read every source.
        if self.project.partial_source_coverage:
            return
        unconsumed = self.build_ctx.get_pending_unconsumed_sources()
        if unconsumed:
            from ..planner.planner import PlanningError
            raise PlanningError(
                f"{len(unconsumed)} source(s) are consumed by no pass of the plan:\n"
                + "\n".join(f"  - {r.file_type} at {r.path}" for r in unconsumed)
            )

    async def execute(self):
        # Launch all steps and await them
        if self.build_ctx.steps:
            import asyncio
            from ..build.task import BuildError
            async with self.build_ctx.build():
                # build() calls _launch() which launches all steps
                # Now await all running tasks
                await asyncio.gather(*self.build_ctx.running)

            # After cleanup, check if build failed and raise if needed
            if self.build_ctx.build_failed:
                raise BuildError("Build failed",
                                 report=self.build_ctx.failure_report,
                                 headline=self.build_ctx.failure_headline)

    def task_graph_show(self, print_func = None):
        from ..build.task import Resource, VirtualResource, Task

        if print_func is None:
            print_func = click.echo

        # Organize steps by type
        resources = []
        virtual_resources = []
        tasks = []

        for step in self.build_ctx.steps:
            if isinstance(step, Resource):
                resources.append(step)
            elif isinstance(step, VirtualResource):
                virtual_resources.append(step)
            elif isinstance(step, Task):
                tasks.append(step)

        print_func(f"    Resources ({len(resources)} files):")
        for resource in sorted(resources, key=lambda r: r.name):
            deps = [d.name for d in resource.depends_on if d in tasks]
            if deps:
                print_func(f"      {resource.name}")
                for dep_name in sorted(deps):
                    print_func(f"        ← produced by: {dep_name}")
            else:
                print_func(f"      {resource.name} ({resource.file_type} source in {resource.library})")

        print_func("")
        print_func(f"    Tasks ({len(tasks)} tasks):")
        for task in sorted(tasks, key=lambda t: t.name):
            print_func(f"      {task.name}")

            # Show what this task depends on (inputs)
            input_resources = [d for d in task.depends_on if isinstance(d, (Resource, VirtualResource))]
            if input_resources:
                for dep in sorted(input_resources, key=lambda r: r.name):
                    print_func(f"        → reads: {dep.name}")

            # Show what depends on this task (outputs)
            output_resources = [e for e in task.expected_by if isinstance(e, (Resource, VirtualResource))]
            if output_resources:
                for exp in sorted(output_resources, key=lambda r: r.name):
                    print_func(f"        ← produces: {exp.name}")

        if virtual_resources:
            print_func("")
            print_func(f"    Virtual resources ({len(virtual_resources)}):")
            for vr in sorted(virtual_resources, key=lambda r: r.name):
                print_func(f"      {vr.name}")

    def task_graph_diagram(self, output_path: Path):
        """Generate a graphviz diagram of the build graph

        Args:
            output_path: Path to save the SVG diagram
        """
        from ..build.task import Resource, VirtualResource, Task, ResourceTypology
        import hashlib
        from collections import defaultdict

        try:
            from graphviz import Digraph
        except ImportError:
            raise ImportError("graphviz package required for diagram generation. Install with: pip install graphviz")

        # Get file URL template from config (same as used for OSC-8 links)
        file_url_template = self.build_ctx.gbs_config.file_url_template

        # Organize steps by type
        resources = []
        virtual_resources = []
        tasks = []

        for step in self.build_ctx.steps:
            if isinstance(step, VirtualResource):
                virtual_resources.append(step)
            elif isinstance(step, Resource):
                resources.append(step)
            elif isinstance(step, Task):
                tasks.append(step)

        # Create digraph
        dot = Digraph(comment='Build Graph')
        dot.attr(rankdir='TB')  # Top to bottom layout

        # Helper function to get stable hue from task name
        def get_task_hue(name: str) -> str:
            """Get a stable hue (0-360) from task name hash"""
            hash_val = int(hashlib.md5(name.encode()).hexdigest(), 16)
            hue = hash_val % 360
            return f"{hue / 360.0} 0.3 0.95"  # HSV: hue, 30% saturation, 95% value

        # Helper function to create file URL from path
        def get_file_url(file_path: Path) -> str:
            """Create file URL using template"""
            abs_path = file_path.resolve()
            return file_url_template.format(
                path=abs_path,
                line=1,
                column=0
            )

        # Helper function to group source resources by file type
        def group_sources_by_task(task: Task) -> dict:
            """Group source resources that are inputs to a task by file_type"""
            grouped = defaultdict(list)
            for dep in task.depends_on:
                if isinstance(dep, Resource) and dep.typology == ResourceTypology.SOURCE:
                    file_type = dep.file_type or "unknown"
                    grouped[file_type].append(dep)
            return grouped

        # Track which resources are used (to avoid creating nodes for unused ones)
        used_resources = set()
        for task in tasks:
            for dep in task.depends_on:
                if isinstance(dep, Resource):
                    used_resources.add(dep)
            for exp in task.expected_by:
                if isinstance(exp, Resource):
                    used_resources.add(exp)

        # Add task nodes
        for task in tasks:
            hue = get_task_hue(task.name)
            dot.node(
                f"task_{id(task)}",
                label=task.description or task.name,
                shape="cds",
                style="filled",
                fillcolor=hue
            )

        # Process resources and create grouped/individual nodes
        resource_to_node = {}  # Map resource to its node ID

        for task in tasks:
            # Group source inputs if more than 5 of same type
            grouped_sources = group_sources_by_task(task)

            for file_type, source_list in grouped_sources.items():
                if len(source_list) > 5:
                    # Create a grouped node
                    group_id = f"group_{id(task)}_{file_type}"
                    label = f"{len(source_list)} {file_type} files"
                    # Create tooltip with list of basenames
                    tooltip = "\\n".join(sorted([res.path.name for res in source_list]))
                    dot.node(
                        group_id,
                        label=label,
                        shape="folder",
                        style="filled",
                        fillcolor="0.6 0.5 1.0",  # Blue with 50% saturation
                        tooltip=tooltip
                    )
                    # Map all these resources to the group node
                    for res in source_list:
                        resource_to_node[res] = group_id
                else:
                    # Create individual nodes
                    for res in source_list:
                        if res not in resource_to_node:
                            node_id = f"res_{id(res)}"
                            label = res.path.name
                            file_url = get_file_url(res.path)
                            dot.node(
                                node_id,
                                label=label,
                                shape="note",
                                style="filled",
                                fillcolor="0.6 0.5 1.0",  # Blue
                                URL=file_url
                            )
                            resource_to_node[res] = node_id

        # Add nodes for non-source resources (INTERMEDIATE and OUTPUT)
        for res in used_resources:
            if res.typology != ResourceTypology.SOURCE and res not in resource_to_node:
                node_id = f"res_{id(res)}"
                label = res.path.name

                # Determine color based on typology
                if res.typology == ResourceTypology.OUTPUT:
                    fillcolor = "0.33 0.5 1.0"  # Green with 50% saturation
                elif res.typology == ResourceTypology.DEFINITION:
                    fillcolor = "0.08 0.3 0.95"  # Orange
                else:  # INTERMEDIATE
                    fillcolor = "0.16 0.5 1.0"  # Yellow with 50% saturation

                file_url = get_file_url(res.path)
                dot.node(
                    node_id,
                    label=label,
                    shape="note",
                    style="filled",
                    fillcolor=fillcolor,
                    URL=file_url
                )
                resource_to_node[res] = node_id

        # Add nodes for virtual resources
        # Virtual resources are represented as octagon shapes
        virtual_to_node = {}
        for vres in virtual_resources:
            node_id = f"vres_{id(vres)}"
            label = vres.name
            dot.node(
                node_id,
                label=label,
                shape="octagon",
                style="filled",
                fillcolor="0.83 0.3 0.95"  # Purple-ish with 30% saturation
            )
            virtual_to_node[vres] = node_id

        # Add edges: resource/virtual -> task (task reads resource/virtual)
        # Use task.inputs instead of task.depends_on to show only explicit inputs
        # Track edges to avoid duplicates when resources are grouped
        edges_drawn = set()
        for task in tasks:
            task_node = f"task_{id(task)}"
            for inp in task.inputs:
                if isinstance(inp, VirtualResource) and inp in virtual_to_node:
                    edge = (virtual_to_node[inp], task_node)
                    if edge not in edges_drawn:
                        dot.edge(edge[0], edge[1])
                        edges_drawn.add(edge)
                elif isinstance(inp, Resource) and inp in resource_to_node:
                    edge = (resource_to_node[inp], task_node)
                    if edge not in edges_drawn:
                        dot.edge(edge[0], edge[1])
                        edges_drawn.add(edge)

        # Add edges: task -> resource/virtual (task produces resource/virtual)
        # Use task.outputs instead of task.expected_by to show only explicit outputs
        for task in tasks:
            task_node = f"task_{id(task)}"
            for out in task.outputs:
                if isinstance(out, VirtualResource) and out in virtual_to_node:
                    edge = (task_node, virtual_to_node[out])
                    if edge not in edges_drawn:
                        dot.edge(edge[0], edge[1])
                        edges_drawn.add(edge)
                elif isinstance(out, Resource) and out in resource_to_node:
                    edge = (task_node, resource_to_node[out])
                    if edge not in edges_drawn:
                        dot.edge(edge[0], edge[1])
                        edges_drawn.add(edge)

        # Add edges: task -> task (task dependencies)
        # These are lighter gray to distinguish from resource dependencies
        for task in tasks:
            task_node = f"task_{id(task)}"
            for dep in task.depends_on:
                if isinstance(dep, Task):
                    dep_task_node = f"task_{id(dep)}"
                    edge = (dep_task_node, task_node)
                    if edge not in edges_drawn:
                        dot.edge(edge[0], edge[1], color="gray60")
                        edges_drawn.add(edge)

        # Add implicit dependency edges: any BuildStep -> any BuildStep (not in inputs/outputs but in depends_on)
        # These are very light gray (30% gray) to show dependencies without cluttering
        # Collect all explicit relationships
        for step in self.build_ctx.steps:
            if isinstance(step, Task):
                step_node = f"task_{id(step)}"
                explicit_inputs = set(step.inputs)
                explicit_outputs = set(step.outputs)

                # Find implicit dependencies (in depends_on but not in explicit inputs/outputs)
                for dep in step.depends_on:
                    if dep not in explicit_inputs and dep not in explicit_outputs:
                        dep_node = None
                        if isinstance(dep, VirtualResource) and dep in virtual_to_node:
                            dep_node = virtual_to_node[dep]
                        elif isinstance(dep, Resource) and dep in resource_to_node:
                            dep_node = resource_to_node[dep]
                        elif isinstance(dep, Task):
                            # Task->task dependencies are already handled above
                            continue

                        if dep_node:
                            edge = (dep_node, step_node)
                            if edge not in edges_drawn:
                                dot.edge(edge[0], edge[1], color="gray30", style="dashed")
                                edges_drawn.add(edge)

        # Render to SVG
        dot.render(output_path.stem, directory=output_path.parent, format='svg', cleanup=True)
        logger.info(f"Diagram saved to {output_path}")

    def clean(self, dry_run: bool = False) -> set:
        """Clean build artifacts for this realization

        Asks each dispatcher what paths it wants cleaned and returns them.

        Args:
            dry_run: If True, just return paths without cleaning

        Returns:
            Set of paths that were cleaned (or would be cleaned if dry_run)
        """
        from ..utils import clean_paths

        # Collect paths to clean from all dispatchers
        paths_to_clean = set()
        for dispatcher in self.build_ctx._dispatchers:
            dispatcher_paths = dispatcher.get_clean_paths()
            paths_to_clean |= dispatcher_paths
        paths_to_clean |= self.build_ctx.to_clean()

        # Clean paths using utility function
        return clean_paths(paths_to_clean, dry_run=dry_run, echo_func=click.echo)

__all__ = [
    'LoadError',
    'Project',
    'PlanRealization',
]
