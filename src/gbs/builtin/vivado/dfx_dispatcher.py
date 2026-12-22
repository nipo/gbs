"""Vivado dispatchers of the Dynamic Function eXchange (DFX) flow"""

from __future__ import annotations
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...build.context import BuildContext
from ...build.task import Resource, ResourceTypology
from ...build.type_aliases import sibling_aliases
from ...project.dfx import PLATFORM_TYPE
from ...timing_summary import TIMING_SUMMARY_FILE_TYPE, TimingSummaryTask, VivadoTimingParser
from ..output_copy.task import CopyTask
from .base import VivadoDispatcherBase
from .dfx_task import (
    INSTANCE_FILE, INTERFACE_FILES, INTERFACE_INSTANCE, MANIFEST, MODULE_SYNTH, REFERENCE, STATIC_ROUTED, STATIC_SYNTH,
    VERIFY_REPORT, VIVADO_VERSION, BitstreamWrite, ConfigurationVerify, Implementation,
    ModuleSynthesis, PlatformPackage, PlatformUnpack, ReconfigurableCell, StaticSynthesis,
)
from .dispatcher import ACCEPTED_INPUT_TYPES, OUTPUT_FILES
from .task import AggregatePnrReport, AggregateSynthesisReport

__all__ = ["VivadoDfxPlatformDispatcher", "VivadoDfxModuleDispatcher"]

STATIC_INPUT_TYPES = {
    "vhdl", "verilog", "xilinx-xdc", "xilinx-constraints-tcl", "vivado-init-tcl",
}
MODULE_INPUT_TYPES = {"vhdl", "verilog", "xilinx-xdc", "xilinx-constraints-tcl"}

# Report and checkpoint outputs of an implementation
IMPLEMENTATION_FILES = {t: f for t, f in OUTPUT_FILES.items() if t != "bitstream"}


class _DfxDispatcher(VivadoDispatcherBase):
    """Common part of the platform and module dispatchers

    Outputs are wired here rather than left to the output copy, which only
    looks at types: a platform has one partial bitstream per partition.
    """

    def __init__(self, context: BuildContext, name: str, vhdl_std: str,
                 vivado_tool: str, target: dict[str, str] | None):
        super().__init__(context, name, vhdl_std=vhdl_std,
                         vivado_tool=vivado_tool, target=target)
        self.sessions = []
        self.created = False

    async def close(self) -> None:
        for session in self.sessions:
            await session.close()
        self.sessions = []

    @property
    def part(self) -> str:
        part = self.target.get("part")
        if not part:
            raise RuntimeError("Vivado backend requires 'part' in target configuration")
        return part

    def _session(self, stage: str):
        """Session running in a directory of its own

        Vivado instances sharing a directory can clash on their
        temporary files.
        """
        session = self.session_create(self.context.output_path / stage)
        self.sessions.append(session)
        return session

    def _resource(self, stage: str, filename: str, file_type: str,
                  partition: str | None = None) -> Resource:
        resource = self.context.get_resource(
            self.context.output_path / stage / filename,
            file_type=file_type,
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name,
        )
        if partition is not None:
            resource.metadata["dfx_partition"] = partition
        return resource

    @staticmethod
    def _types_check(where: str, resources, supported: set[str]) -> None:
        from ...planner.planner import PlanningError
        unsupported = [r for r in resources
                       if isinstance(r, Resource)
                       and r.typology != ResourceTypology.DEFINITION
                       and r.file_type not in supported]
        if unsupported:
            raise PlanningError(
                f"The Vivado DFX flow does not support these sources of {where}:\n"
                + "\n".join(f"  - {r.file_type} at {r.path}" for r in unsupported))

    def _generated_constraints(self, tasks) -> None:
        """Hand constraint scripts generated for the design to the modules"""
        for resource in self.context.filter_pending(file_type="xilinx-constraints-tcl"):
            if resource.typology == ResourceTypology.INTERMEDIATE:
                for task in tasks:
                    task.add_input(resource, consume=False)

    def _implementation_outputs(self, stage: str) -> dict[str, Resource]:
        return {file_type: self._resource(stage, filename, file_type)
                for file_type, filename in IMPLEMENTATION_FILES.items()}

    def _goals_satisfy(self, available: dict[str, Resource],
                       partials: dict[str, Resource]) -> None:
        """Produce the outputs the project asks for

        Args:
            available: File type to the resource to copy for it
            partials: Partition to its partial bitstream
        """
        plan = self.context.plan
        goals: dict[str, list[Resource]] = {}
        for output in plan.output_group.outputs:
            names = {output.type} | sibling_aliases(output.type)
            goal = self.context.get_resource(plan.output_path(output))
            if "partial-bitstream" in names:
                partition = output.dfx_partition or next(iter(partials))
                CopyTask(self, partials[partition], goal)
                goal.generated_by = self.name
                continue
            file_type = next((t for t in [
                *available, "synthesis-report", "pnr-report", TIMING_SUMMARY_FILE_TYPE,
            ] if t in names), None)
            if file_type is not None:
                goals.setdefault(file_type, []).append(goal)

        for goal in goals.pop("synthesis-report", []):
            AggregateSynthesisReport(
                self, [available[t] for t in AggregateSynthesisReport.REPORT_TYPES], [goal])

        pnr_reports = goals.pop("pnr-report", [])
        summaries = goals.pop(TIMING_SUMMARY_FILE_TYPE, [])
        if pnr_reports and not summaries:
            summaries = [self._resource(
                "reports", "timing-summary.yaml", TIMING_SUMMARY_FILE_TYPE)]
        if summaries:
            TimingSummaryTask(self, VivadoTimingParser,
                              [available["vivado-timing-report"]], summaries)
        for goal in pnr_reports:
            AggregatePnrReport(
                self, [summaries[0], *(available[t] for t in AggregatePnrReport.REPORT_TYPES)],
                [goal])

        for file_type, resources in goals.items():
            for goal in resources:
                CopyTask(self, available[file_type], goal)
                goal.generated_by = self.name


class VivadoDfxPlatformDispatcher(_DfxDispatcher):
    """Builds the static design of a platform with its reference modules

    The pending queue has the sources of the static design. Those of the
    reference modules are read from the build context.
    """

    def __init__(self, context: BuildContext, platform: dict[str, Any],
                 vhdl_std: str = "2008", vivado_tool: str = "vivado",
                 target: dict[str, str] | None = None):
        super().__init__(context, "vivado-dfx-platform", vhdl_std, vivado_tool, target)
        self.partitions = platform["partitions"]
        self.cells = [ReconfigurableCell(name, p["instance"], tuple(p["region"]))
                      for name, p in self.partitions.items()]
        self.static: StaticSynthesis | None = None
        self.implementation: Implementation | None = None

    async def process(self) -> None:
        if self.static is None:
            self._tasks_create()

        self.inputs_attach(self.static, ACCEPTED_INPUT_TYPES)
        self._types_check("the static design", self.static.inputs, STATIC_INPUT_TYPES)
        self._generated_constraints([self.implementation])

    def _reference_sources(self, partition: str) -> list[Resource]:
        """Sources of a reference module and its dependencies"""
        fileset = self.context.dfx_filesets[partition]
        resources = []
        for name in fileset.partitions:
            generated = self.context.generated_sources.get(name)
            if generated:
                # Built from a description: what a plugin generated from it
                resources.extend(r for r in generated if r not in resources)
                continue
            resources.extend(
                self.context.source_resource_get(
                    name, source, self.context.plan.types_with_library)
                for source in fileset.sources.get(name, []))
        self._types_check(f"the reference module of partition '{partition}'",
                          resources, MODULE_INPUT_TYPES)
        return resources

    def _cell_entities(self) -> None:
        """Entities of the cells, as plugins generating them registered"""
        cells = getattr(self.context, "dfx_cells", {})
        files = {name: p.get("file") for name, p in self.partitions.items()}
        self.cells = [replace(c, entity=cells.get(Path(files[c.name]).resolve(), ""))
                      if files.get(c.name) else c
                      for c in self.cells]

    def _tasks_create(self) -> None:
        self._cell_entities()
        part = self.part
        static_synth = self._resource("static", "static_synth.dcp", STATIC_SYNTH)
        interfaces = {
            cell.name: {t: self._resource(f"static/{cell.name}", f, t, cell.name)
                        for t, f in INTERFACE_FILES.items()}
            for cell in self.cells}
        instances = [self._resource(f"static/{cell.name}", INSTANCE_FILE, INTERFACE_INSTANCE,
                                    cell.name)
                     for cell in self.cells]
        self.static = StaticSynthesis(
            self, self._session("static"), part, self.cells, inputs=[],
            outputs=[static_synth, *instances,
                     *(r for i in interfaces.values() for r in i.values())])
        self.attach_definition_dependencies(self.static)

        module_synths = []
        for cell in self.cells:
            stage = f"reference_{cell.name}"
            synth = self._resource(stage, "synth.dcp", MODULE_SYNTH, cell.name)
            constraints = [
                self.context.get_resource(Path(c), file_type="xilinx-xdc",
                                          typology=ResourceTypology.SOURCE)
                for c in self.partitions[cell.name]["constraints"]]
            task = ModuleSynthesis(
                self, self._session(stage), part, cell.name,
                sources=self._reference_sources(cell.name), constraints=constraints,
                inputs=list(interfaces[cell.name].values()), outputs=[synth])
            self.attach_definition_dependencies(task)
            module_synths.append(synth)

        outputs = self._implementation_outputs("implementation")
        static_routed = self._resource("implementation", "static_routed.dcp", STATIC_ROUTED)
        version = self._resource("implementation", "vivado_version.txt", VIVADO_VERSION)
        self.implementation = Implementation(
            self, self._session("implementation"), "platform", self.cells,
            inputs=[static_synth, *module_synths, *instances],
            outputs=[*outputs.values(), static_routed, version])

        full = self._resource("bitstream", "full.bit", "bitstream")
        partials = {cell.name: self._resource("bitstream", f"{cell.name}_partial.bit",
                                              "partial-bitstream", cell.name)
                    for cell in self.cells}
        BitstreamWrite(
            self, self._session("bitstream"), "platform", self.cells,
            inputs=[outputs["vivado-checkpoint"], static_routed, *instances],
            outputs=[full, *partials.values()])

        reference = outputs["vivado-checkpoint"]
        package = self._resource("package", "platform.zip", PLATFORM_TYPE)
        # Registered by the project, as a build definition or a source
        descriptions = {
            cell.name: self.context.get_resource(Path(self.partitions[cell.name]["file"]))
            for cell in self.cells if self.partitions[cell.name].get("file")}
        PlatformPackage(
            self, part, self.context.get_topcell(), self.cells, descriptions,
            inputs=[static_routed, version, reference, *instances,
                    *(r for i in interfaces.values() for r in i.values())],
            outputs=[package])

        self._goals_satisfy({**outputs, "bitstream": full, PLATFORM_TYPE: package}, partials)
        self.info(f"Created Vivado DFX platform tasks for part {part}, "
                  f"partitions: {', '.join(c.name for c in self.cells)}")


class VivadoDfxModuleDispatcher(_DfxDispatcher):
    """Builds a module for a partition of a platform package

    The pending queue has the sources of the module and the package.
    """

    def __init__(self, context: BuildContext, module: dict[str, Any],
                 vhdl_std: str = "2008", vivado_tool: str = "vivado",
                 target: dict[str, str] | None = None):
        super().__init__(context, "vivado-dfx-module", vhdl_std, vivado_tool, target)
        self.partition = module["partition"]
        self.synthesis: ModuleSynthesis | None = None
        self.implementation: Implementation | None = None

    async def process(self) -> None:
        if self.synthesis is None:
            if not self._tasks_create():
                return

        # Sources generated by other dispatchers come in later rounds
        taken = {r.path for r in self.synthesis.inputs} | {r.path for r in self.implementation.inputs}
        for _library, resources in self.context.get_pending_by_library_ordered():
            for source in resources:
                if (source.path in taken or source.file_type == PLATFORM_TYPE
                        or source.generated_by == self.name
                        or source.typology in (ResourceTypology.OUTPUT,
                                               ResourceTypology.DEFINITION)):
                    continue
                self._types_check("the module", [source], MODULE_INPUT_TYPES)
                resource = self.context.get_resource(source.path)
                if (resource.file_type == "xilinx-constraints-tcl"
                        and resource.typology == ResourceTypology.INTERMEDIATE):
                    # Generated for the netlist, applied to the module cell
                    self.implementation.add_input(resource)
                    continue
                if resource.file_type == "xilinx-xdc":
                    self.synthesis.constraints.append(resource)
                else:
                    self.synthesis.sources.append(resource)
                self.synthesis.add_input(resource, consume=True)
                taken.add(source.path)

    def _tasks_create(self) -> bool:
        from ...planner.planner import PlanningError
        packages = [r for r in self.context.filter_pending(file_type=PLATFORM_TYPE)]
        if not packages:
            raise PlanningError(
                f"Output group '{self.context.plan.output_group.name}' builds a DFX module, "
                f"its root partition needs the platform package (a {PLATFORM_TYPE} source)")
        if len(packages) > 1:
            raise PlanningError(
                "A DFX module is built for one platform, found "
                + ", ".join(str(p.path) for p in packages))
        part = self.part
        package, = packages

        unpacked = {t: self._resource("platform", f, t) for t, f in [
            (MANIFEST, "manifest.json"), (STATIC_ROUTED, "static_routed.dcp"),
            (REFERENCE, "reference.dcp"), *INTERFACE_FILES.items()]}
        unpack = PlatformUnpack(self, part, self.partition, inputs=[],
                                outputs=list(unpacked.values()))
        unpack.add_input(package)
        self.attach_definition_dependencies(unpack)
        interface = [unpacked[t] for t in (*INTERFACE_FILES, MANIFEST)]

        synth = self._resource("synthesis", "synth.dcp", MODULE_SYNTH, self.partition)
        version = self._resource("synthesis", "vivado_version.txt", VIVADO_VERSION)
        self.synthesis = ModuleSynthesis(
            self, self._session("synthesis"), part, "module",
            sources=[], constraints=[], inputs=interface, outputs=[synth, version],
            consume=True)
        self.attach_definition_dependencies(self.synthesis)

        outputs = self._implementation_outputs("implementation")
        self.implementation = _ModuleImplementation(
            self, self._session("implementation"), self.partition,
            inputs=[unpacked[STATIC_ROUTED], unpacked[MANIFEST], synth],
            outputs=list(outputs.values()))

        verified = self._resource("verify", "pr_verify.log", VERIFY_REPORT)
        ConfigurationVerify(self, self._session("verify"),
                            [unpacked[REFERENCE], outputs["vivado-checkpoint"]], [verified])

        wanted = {o.type for o in self.context.plan.output_group.outputs}
        full = ([self._resource("bitstream", "full.bit", "bitstream")]
                if wanted & ({"bitstream"} | sibling_aliases("bitstream")) else [])
        partial = self._resource("bitstream", "partial.bit", "partial-bitstream",
                                 self.partition)
        _ModuleBitstreamWrite(
            self, self._session("bitstream"), self.partition,
            inputs=[outputs["vivado-checkpoint"], unpacked[MANIFEST], verified],
            outputs=[*full, partial])

        self._goals_satisfy({**outputs, **({"bitstream": full[0]} if full else {})},
                            {self.partition: partial})
        self.info(f"Created Vivado DFX module tasks for partition {self.partition}")
        return True


class _ModuleCellMixin:
    """Takes the cell of the partition from the platform manifest at run time"""

    def _cell_resolve(self) -> None:
        from .dfx_task import Platform
        manifest, = [r for r in self.inputs_of_type(MANIFEST)]
        platform = Platform.load(manifest.path)
        self.cells = [platform.cell(self.partition)]


class _ModuleImplementation(_ModuleCellMixin, Implementation):
    def __init__(self, dispatcher, session, partition: str, inputs: list, outputs: list):
        super().__init__(dispatcher, session, "module", [], inputs, outputs)
        self.partition = partition

    async def work_in_session(self) -> None:
        self._cell_resolve()
        await super().work_in_session()


class _ModuleBitstreamWrite(_ModuleCellMixin, BitstreamWrite):
    def __init__(self, dispatcher, session, partition: str, inputs: list, outputs: list):
        super().__init__(dispatcher, session, "module", [], inputs, outputs)
        self.partition = partition

    async def work_in_session(self) -> None:
        self._cell_resolve()
        await super().work_in_session()
