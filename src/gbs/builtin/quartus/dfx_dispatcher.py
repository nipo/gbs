"""Quartus dispatchers of the partial reconfiguration flow

Both are the flat flow with other assignments, and tasks around it: all
it supports (HPS boot loader, Qsys, reports) works in a platform too.
"""

from __future__ import annotations
from pathlib import Path
from typing import Any

from ...build.context import BuildContext
from ...build.task import ConfigurationError, Resource, ResourceTypology
from ...project.dfx import PLATFORM_TYPE
from ..dfx_sources import reference_sources
from . import dfx_task
from .dfx_task import (
    INSTANCES, MANIFEST, RAW_PARTIAL, REFERENCE_QDB, STATIC_QDB, VERSION, ReconfigurableCell,
)
from .dispatcher import QuartusDispatcher

__all__ = ["QuartusDfxPlatformDispatcher", "QuartusDfxModuleDispatcher"]

# What a module may be made of: core logic only
MODULE_INPUT_TYPES = {"vhdl", "verilog", "quartus-sdc"}


class _DfxDispatcher(QuartusDispatcher):
    SYNTHESIS_TYPES = (*QuartusDispatcher.SYNTHESIS_TYPES, "partial-bitstream", PLATFORM_TYPE)

    def _resource(self, path: Path, file_type: str, partition: str | None = None) -> Resource:
        resource = self.context.get_resource(
            path, file_type=file_type, typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name)
        if partition is not None:
            resource.metadata["dfx_partition"] = partition
        return resource

    async def _task_graph_create(self) -> None:
        if not self.is_pro:
            raise ConfigurationError(
                "Partial reconfiguration needs Quartus Prime Pro Edition")
        await super()._task_graph_create()

    def _partials_create(self, partitions: list[str]) -> None:
        """Produce the partial bitstreams the project asks for

        The assembler names them <revision>.<partition>.rbf.
        """
        plan = self.context.plan
        goals: dict[str, list[Resource]] = {}
        for output in plan.output_group.outputs:
            if output.type == "partial-bitstream":
                goal = self.context.get_resource(plan.output_path(output))
                goal.generated_by = self.name
                goals.setdefault(output.dfx_partition or partitions[0], []).append(goal)
        for name, outputs in goals.items():
            raw = self._resource(
                self.context.output_path / "output_files" / f"{self.project_name}.{name}.rbf",
                RAW_PARTIAL, name)
            self._asm_task.add_output(raw)
            dfx_task.PartialCheck(self, name, inputs=[raw], outputs=outputs)

    @staticmethod
    def _types_check(where: str, resources) -> None:
        from ...planner.planner import PlanningError
        unsupported = [r for r in resources if r.file_type not in MODULE_INPUT_TYPES]
        if unsupported:
            raise PlanningError(
                f"The Quartus DFX flow does not support these sources of {where}:\n"
                + "\n".join(f"  - {r.file_type} at {r.path}" for r in unsupported))


class QuartusDfxPlatformDispatcher(_DfxDispatcher):
    """Builds the static design with its reference modules (base revision)"""

    def __init__(self, context: BuildContext, platform: dict[str, Any], **kwargs):
        super().__init__(context, name="quartus-dfx-platform", **kwargs)
        self.partitions = platform["partitions"]
        self.cells: list[ReconfigurableCell] = []
        self._packages: list[dfx_task.PlatformPackage] = []

    def _cells_create(self) -> None:
        entities = self.context.dfx_cells
        for name, p in self.partitions.items():
            entity = (entities.get(Path(p["file"]).resolve(), "") if p.get("file") else "")
            if not p["instance"] and not entity:
                raise ConfigurationError(
                    f"DFX partition '{name}' needs its 'instance', the path of the "
                    f"reconfigurable cell below the topcell: no plugin told its entity")
            self.cells.append(
                ReconfigurableCell(name, p["instance"], tuple(p["region"]), entity))

    def _setup_create(self, **kwargs):
        return dfx_task.PlatformProjectSetup(cells=self.cells, **kwargs)

    async def _task_graph_create(self) -> None:
        self._cells_create()
        await super()._task_graph_create()
        directory = self.context.output_path / "dfx"
        instances = self._resource(directory / "instances.json", INSTANCES)
        self._setup_task.add_output(instances)
        if self._asm_task is None:
            return

        fitted = next(iter(self._fit_task.outputs))
        static = self._resource(directory / "static.qdb", STATIC_QDB)
        version = self._resource(directory / "quartus_version.txt", VERSION)
        references = [self._resource(directory / f"{c.name}.qdb", REFERENCE_QDB, c.name)
                      for c in self.cells]
        dfx_task.StaticExport(self, self.project_name, inputs=[fitted],
                              outputs=[static, version, *references])

        packages = [r for r in self.context.get_pending_unsatisfied_outputs()
                    if r.file_type == PLATFORM_TYPE]
        if packages:
            descriptions = {
                name: self.context.get_resource(Path(p["file"]))
                for name, p in self.partitions.items() if p.get("file")}
            self._packages.append(dfx_task.PlatformPackage(
                self, self.device, self.context.get_topcell(), self.cells, descriptions,
                inputs=[static, version, instances, *references],
                outputs=packages))
        self._partials_create([c.name for c in self.cells])

    async def _sources_hookup(self) -> None:
        await super()._sources_hookup()
        self._constraints_pack(self._setup_task.inputs)
        # Unlike with Vivado, the static design is synthesized with the
        # reference modules in place
        for cell in self.cells:
            sources = reference_sources(self.context, cell.name)
            constraints = [
                self.context.get_resource(Path(c), file_type="quartus-sdc",
                                          typology=ResourceTypology.SOURCE)
                for c in self.partitions[cell.name]["constraints"]]
            self._types_check(f"the reference module of partition '{cell.name}'", sources)
            self._constraints_pack([*sources, *constraints], cell.name)
            for resource in [*sources, *constraints]:
                for consumer in (self._setup_task, self._map_task):
                    if consumer and resource.path not in {r.path for r in consumer.inputs}:
                        consumer.add_input(resource, consume=False)


    def _constraints_pack(self, resources, partition: str | None = None) -> None:
        for package in self._packages:
            for resource in resources:
                if resource.file_type == "quartus-sdc":
                    package.constraints_add(resource, partition)


class QuartusDfxModuleDispatcher(_DfxDispatcher):
    """Builds a module on a platform package (implementation revision)"""

    def __init__(self, context: BuildContext, module: dict[str, Any], **kwargs):
        super().__init__(context, name="quartus-dfx-module", **kwargs)
        self.partition = module["partition"]

    def _setup_create(self, **kwargs):
        return dfx_task.ModuleProjectSetup(partition=self.partition, **kwargs)

    async def _task_graph_create(self) -> None:
        from ...planner.planner import PlanningError
        packages = list(self.context.filter_pending(file_type=PLATFORM_TYPE))
        if len(packages) != 1:
            raise PlanningError(
                f"Output group '{self.context.plan.output_group.name}' builds a DFX module, "
                f"its root partition needs one platform package (a {PLATFORM_TYPE} source), "
                f"found {len(packages)}")
        await super()._task_graph_create()

        directory = self.context.output_path / "platform"
        static = self._resource(directory / "static.qdb", STATIC_QDB)
        manifest = self._resource(directory / "manifest.json", MANIFEST)
        unpack = dfx_task.PlatformUnpack(self, self.device, self.partition, inputs=[],
                                         outputs=[manifest, static])
        unpack.add_input(packages[0])
        self.attach_definition_dependencies(unpack)
        for resource in (manifest, static):
            self._setup_task.add_input(resource, consume=False)
        if self._asm_task is None:
            return
        for consumer in (self._map_task, self._fit_task):
            consumer.add_input(static, consume=False)
        self._partials_create([self.partition])

    async def _sources_hookup(self) -> None:
        self._types_check("the module", [
            r for r in self.context.filter_pending(file_type=[
                "quartus-pin-assignment", "quartus-qsys", "quartus-qsys-script",
                "quartus-hps-fsbl"])])
        await super()._sources_hookup()
