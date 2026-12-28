"""Altera Quartus Dispatcher implementation"""

from __future__ import annotations
from pathlib import Path

from ...base import BaseDispatcher
from ...build.context import BuildContext
from ...build.task import Resource, ResourceTypology, ConfigurationError
from ...utils import expand_path
from ...timing_summary import QuartusTimingParser, TimingSummaryTask
from ...planner.planner import strip_type_suffixes
from . import task


class QuartusDispatcher(BaseDispatcher):
    """Altera Quartus FPGA synthesis backend

    Workflow (all tasks created on first process() call with HDL sources):

    1. ProjectSetup:
       - Generates .qpf and .qsf project files
       - Lists all HDL sources, device, pin assignments, SDC constraints

    2. QuartusMap (Analysis & Synthesis):
       - Runs quartus_map
       - Produces synthesis report

    3. QuartusFit (Fitter / Place & Route):
       - Runs quartus_fit
       - Produces fitting report

    4. QuartusSta (Timing Analysis):
       - Runs quartus_sta
       - Produces timing report

    5. QuartusAsm (Assembler):
       - Runs quartus_asm
       - Produces .sof bitstream

    6. QuartusPfg (Programming file generator):
       - Runs quartus_pfg
       - Produces .jam STAPL
    """

    # Outputs that need the design built, rather than the project only
    SYNTHESIS_TYPES = (
        "quartus-sof", "quartus-jam", "quartus-rbf",
        "quartus-hps-sof", "quartus-hps-jam", "quartus-hps-rbf",
        "quartus-hps-periph-rbf", "quartus-core-rbf",
        "quartus-synthesis-report", "quartus-pnr-report", "timing-summary",
    )

    def __init__(
            self,
            context: BuildContext,
            vhdl_std: str,
            tool: str,
            target: dict[str, str] = {},
            name: str = "quartus",
    ):
        super().__init__(context, name, tool_name=tool)
        self.project_name = "project"
        self.target = target
        self.device = target["part"]
        self.vhdl_std = vhdl_std

        self._setup_task = None
        self._map_task = None
        self._fit_task = None
        self._sta_task = None
        self._asm_task = None
        self._qsys_qip = {}
        self._qsys_scripts = {}
        self.__qsys_generated_dirs = []
        self.__staged_ip_dirs: dict[Path, Resource] = {}
        self._project_export_paths = set()

    def _assignments(self) -> list[str]:
        """Lines of the .qsf the flow needs besides sources"""
        return []

    def _setup_create(self, **kwargs) -> task.ProjectSetup:
        """Create the task writing the project files"""
        return task.ProjectSetup(**kwargs)

    def _get_quartus_bin(self) -> Path:
        """Get path to quartus bin directory"""
        quartus_path = expand_path(self.get_tool_option("path"))
        return quartus_path / "quartus" / "bin"

    def _get_qsys_bin(self) -> Path:
        """Get path to qsys bin directory (sibling of quartus/bin under the same install)"""
        quartus_path = expand_path(self.get_tool_option("path"))
        return quartus_path / "qsys" / "bin"

    def get_clean_paths(self) -> set:
        """Return paths that should be cleaned by this dispatcher

        Includes the gbs-build output path plus any quartus-project
        exports, since QuartusProjectExport writes directly to its
        requested destination rather than going through the generic
        output_copy mechanism (which tracks its own copied paths for
        cleaning) — so those exported .qpf/.qsf files would otherwise
        never be cleaned.
        """
        return super().get_clean_paths() | self._project_export_paths

    def output_requested(self, file_type: str) -> bool:
        """Whether a pending resource asks for ``file_type``, either
        directly or through a transform suffix (``quartus-rbf+gzip``)."""
        if self.context.filter_pending(file_type=file_type):
            return True
        return any(strip_type_suffixes(r.file_type) == file_type
                   for r in self.context.get_pending_unsatisfied_outputs())

    @property
    def is_pro(self) -> bool:
        """Detect Quartus Prime Pro edition (uses quartus_syn instead of quartus_map)

        Detected by checking the version string of quartus_sh, since both
        editions ship both executables (one as a stub that errors out).
        """
        if not hasattr(self, '_is_pro'):
            import subprocess
            try:
                from ...utils import resolve_tool_exe
                result = subprocess.run(
                    [str(resolve_tool_exe(self._get_quartus_bin() / "quartus_sh")), "--version"],
                    capture_output=True, text=True, timeout=10,
                )
                self._is_pro = "Pro Edition" in result.stdout
            except (subprocess.TimeoutExpired, FileNotFoundError):
                self._is_pro = False
        return self._is_pro

    async def process(self) -> None:
        """Process HDL sources and constraints"""
        if not self.context.project:
            raise ValueError("No project configured")

        if not self._setup_task:
            await self._task_graph_create()

        await self._sources_hookup()

    async def _sources_hookup(self) -> None:
        """Attach pending sources to the tasks that consume them.

        - HDL sources → quartus_map (reads the actual content)
                       + project setup (lists paths in QSF, consume=False)
        - Pin assignments → project setup (appended verbatim into QSF)
        - SDC constraints → project setup (path listed in QSF)
                           + quartus_map/fit/sta (read actual content, consume=False)
        - Qsys systems → qsys_generate (produces a .qip)
                       → project setup (.qip path listed in QSF, consume=False)
                       + quartus_map (reads the .qip, consume=False)
        - Qsys scripts → qsys_script (produces a .qsys)
                       → qsys_generate → project setup (as above)
        - Qsys generated directories → project setup (nested .qip files
                       listed in QSF, consume=False)
                       + quartus_map (reads the generated HDL)

        _map_task/_sta_task are None when only quartus-project was
        requested (no synthesis pipeline was built) — sources still get
        listed in the .qsf via _setup_task so the exported project has
        them ready, but there's nothing to feed them to for synthesis.
        """
        existing_map = {r.path for r in self._map_task.inputs} if self._map_task else set()
        existing_setup = {r.path for r in self._setup_task.inputs}
        existing_fit = {r.path for r in self._fit_task.inputs} if self._fit_task else set()
        existing_sta = {r.path for r in self._sta_task.inputs} if self._sta_task else set()

        for resource in self.context.filter_pending(file_type=["vhdl", "verilog"]):
            if self._map_task and resource.path not in existing_map:
                self._map_task.add_input(resource)
            if resource.path not in existing_setup:
                self._setup_task.add_input(resource, consume=False)

        for resource in self.context.filter_pending(file_type=["quartus-pin-assignment"]):
            if resource.path not in existing_setup:
                self._setup_task.add_input(resource)

        for resource in self.context.filter_pending(file_type=["quartus-sdc"]):
            if resource.path not in existing_setup:
                self._setup_task.add_input(resource)
            if self._map_task and resource.path not in existing_map:
                self._map_task.add_input(resource, consume=False)
            if self._fit_task and resource.path not in existing_fit:
                self._fit_task.add_input(resource, consume=False)
            if self._sta_task and resource.path not in existing_sta:
                self._sta_task.add_input(resource, consume=False)

        for resource in self.context.filter_pending(file_type=["quartus-qsys"]):
            if resource.path not in self._qsys_qip:
                self._qsys_qip[resource.path] = self._create_qsys_generate_task(resource)

        for resource in self.context.filter_pending(file_type=["quartus-qsys-script"]):
            if resource.path not in self._qsys_scripts:
                qsys_resource = self._create_qsys_script_task(resource)
                self._qsys_scripts[resource.path] = qsys_resource
                self._qsys_qip[qsys_resource.path] = self._create_qsys_generate_task(qsys_resource)

        for qip_resource in self._qsys_qip.values():
            if qip_resource.path not in existing_setup:
                self._setup_task.add_input(qip_resource, consume=False)
            if self._map_task and qip_resource.path not in existing_map:
                self._map_task.add_input(qip_resource, consume=False)

        for generated in self.__qsys_generated_dirs:
            if generated.path not in existing_setup:
                self._setup_task.add_input(generated, consume=False)
            if self._map_task and generated.path not in existing_map:
                self._map_task.add_input(generated, consume=False)

    def _create_qsys_script_task(self, tcl_resource: Resource) -> Resource:
        """Create a qsys_script task for a single .tcl file, returning its generated .qsys output

        Written under a dedicated scripts/<system_name>/ subfolder: separate
        from where _create_qsys_generate_task stages its own .qsys copy, so
        the two tasks never write into the same directory, and scoped per
        system (not just scripts/) because QsysScript.work() wipes this
        directory on every run to avoid colliding with qsys-script's
        auto-created companion project from a previous run — sharing it
        across systems would risk deleting a sibling's output mid-build.

        The whole ip/ tree next to the source .tcl (not just
        ip/<system_name>/) is an input too, since a script's
        add_component calls can reference any system's .ip files by
        relative path, not just its own. The staged copy of
        ip/<system_name>/ is declared as an output, for the
        qsys_generate task of the resulting system to read.
        """
        system_name = tcl_resource.path.stem
        qsys_out_dir = self.context.output_path / "output_files" / "qsys" / "scripts" / system_name
        qsys_resource = self.context.get_resource(
            qsys_out_dir / f"{system_name}.qsys",
            file_type="quartus-qsys",
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name,
        )

        script_task = task.QsysScript(
            dispatcher=self,
            qsys_bin=self._get_qsys_bin(),
            inputs=[tcl_resource],
            outputs=[qsys_resource],
        )
        self.attach_definition_dependencies(script_task)

        source_ip_dir = tcl_resource.path.parent / "ip"
        if source_ip_dir.is_dir():
            script_task.add_input(self.context.get_resource(
                source_ip_dir,
                file_type="quartus-qsys-ip-tree",
                typology=ResourceTypology.SOURCE,
                directory=True,
            ), consume=False)

            if (source_ip_dir / system_name).is_dir():
                staged_ip_dir = self.context.get_resource(
                    qsys_out_dir / "ip" / system_name,
                    file_type="quartus-qsys-ip-dir",
                    typology=ResourceTypology.INTERMEDIATE,
                    generated_by=self.name,
                    directory=True,
                )
                script_task.add_output(staged_ip_dir)
                self.__staged_ip_dirs[qsys_resource.path] = staged_ip_dir

        return qsys_resource

    def _create_qsys_generate_task(self, qsys_resource: Resource) -> Resource:
        """Create a qsys_generate task for a single .qsys file, returning its .qip output

        qsys-generate has no output-location flag: it always writes
        <system_name>/<system_name>.qip as a sibling directory of
        whatever .qsys file it's given (verified against qsys-generate
        --help — no --output-directory or similar option exists). To
        keep that output under gbs-build regardless of where the source
        .qsys lives, QsysGenerate.work() stages a copy of it here, at
        output_files/qsys/<system_name>.qsys, before running the tool —
        so the .qip Resource can be declared at the build-scoped
        sibling location computed below.

        An ip/<system_name>/ directory of Generic Component .ip files
        next to the source .qsys is attached as a non-consuming input
        too (not declared as project sources, so filter_pending never
        sees it — it has to be picked up here instead), so editing a
        file there marks this task stale the same way editing the .qsys
        itself would. For a .qsys produced by qsys_script, that
        directory is the one the script task declares.

        qsys-generate writes the system HDL next to the .qip, and breaks
        catalog IP cores out under ip/<system_name>/ beside the system
        directory. Both directories are outputs, read by project setup
        and synthesis.
        """
        system_name = qsys_resource.path.stem
        qsys_out_dir = self.context.output_path / "output_files" / "qsys" / system_name
        qip_resource = self.context.get_resource(
            qsys_out_dir / f"{system_name}.qip",
            file_type="quartus-qip",
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name,
        )

        generated = [
            self.context.get_resource(
                path,
                file_type=file_type,
                typology=ResourceTypology.INTERMEDIATE,
                generated_by=self.name,
                directory=True,
            )
            for path, file_type in (
                (qsys_out_dir, "quartus-qsys-generated-dir"),
                (qsys_out_dir.parent / "ip" / system_name, "quartus-qsys-generated-ip-dir"),
            )
        ]
        self.__qsys_generated_dirs += generated

        qsys_task = task.QsysGenerate(
            dispatcher=self,
            qsys_bin=self._get_qsys_bin(),
            inputs=[qsys_resource],
            outputs=[qip_resource] + generated,
        )
        self.attach_definition_dependencies(qsys_task)

        ip_dir = self.__staged_ip_dirs.get(qsys_resource.path)
        if ip_dir is None:
            source_ip_dir = qsys_resource.path.parent / "ip" / system_name
            if source_ip_dir.is_dir():
                ip_dir = self.context.get_resource(
                    source_ip_dir,
                    file_type="quartus-qsys-ip-dir",
                    typology=ResourceTypology.SOURCE,
                    directory=True,
                )
        if ip_dir is not None:
            qsys_task.add_input(ip_dir, consume=False)

        return qip_resource

    async def _task_graph_create(self) -> None:
        """Create all Quartus build tasks"""
        quartus_bin = self._get_quartus_bin()
        op = self.context.output_path
        output_files = op / "output_files"

        def intermediate(path, file_type, **kwargs):
            return self.context.get_resource(
                path, file_type=file_type,
                typology=ResourceTypology.INTERMEDIATE,
                generated_by=self.name, **kwargs)

        # Project files
        qpf_resource = intermediate(op / f"{self.project_name}.qpf", "quartus-qpf")
        qsf_resource = intermediate(op / f"{self.project_name}.qsf", "quartus-qsf")

        # Project setup — always needed, it's what produces the .qpf/.qsf
        self._setup_task = self._setup_create(
            dispatcher=self,
            device=self.device,
            vhdl_std=self.vhdl_std,
            project_name=self.project_name,
            inputs=[],
            outputs=[qpf_resource, qsf_resource],
            assignments=self._assignments(),
        )
        self.attach_definition_dependencies(self._setup_task)

        # quartus-project: export the project under the requested name,
        # independent of whether synthesis also runs below
        for dest in self.context.filter_pending(file_type="quartus-project"):
            task.QuartusProjectExport(
                dispatcher=self,
                inputs=[qpf_resource, qsf_resource],
                outputs=[dest],
            )
            # This task writes directly to dest (bypassing the generic
            # output_copy mechanism, which only ever touches resources
            # still "unsatisfied" once we're done), so gbs clean needs to
            # be told about both exported files explicitly.
            self._project_export_paths.add(dest.path)
            self._project_export_paths.add(dest.path.with_suffix(".qsf"))

        # If nothing that needs synthesis was requested, stop here.
        # Creating QuartusMap/Fit/Sta/Asm would make BuildContext._launch()
        # run them unconditionally regardless of whether anything depends
        # on their output (it launches every registered task), so the
        # only way to actually skip synthesis is to never construct these
        # tasks in the first place.
        # HPS FSBL configuration checks run before the needs_synthesis
        # early return so a misconfigured group errors out even when it
        # requests no synthesis output at all.
        hps_fsbl_resources = self.context.filter_pending(file_type="quartus-hps-fsbl")
        requested_hps_types = [
            t for t in ("quartus-hps-sof", "quartus-hps-jam", "quartus-hps-rbf",
                        "quartus-hps-periph-rbf", "quartus-core-rbf")
            if self.output_requested(t)
        ]
        if len(hps_fsbl_resources) > 1: # only one FSBL file is accepted, as only one HPS instance can exist in a design
            raise ConfigurationError(
                f"Only one quartus-hps-fsbl source is supported per project, found "
                f"{len(hps_fsbl_resources)}: "
                + ", ".join(str(r.path) for r in hps_fsbl_resources)
            )
        if requested_hps_types and not hps_fsbl_resources:
            raise ConfigurationError(
                "Outputs " + ", ".join(requested_hps_types)
                + " embed the HPS first-stage bootloader, but no "
                "quartus-hps-fsbl source is defined"
            )
        if hps_fsbl_resources and not requested_hps_types:
            raise ConfigurationError(
                f"quartus-hps-fsbl source {hps_fsbl_resources[0].path} is defined, "
                "but no quartus-hps-sof/jam/rbf output requests it — plain "
                "quartus-sof/jam/rbf outputs never embed the FSBL"
            )

        needs_synthesis = any(self.output_requested(t) for t in self.SYNTHESIS_TYPES)
        if not needs_synthesis:
            return

        # Primary build artifacts and report side-products
        pn = self.project_name

        # Pro edition uses .syn.rpt/.syn.summary instead of .map.rpt/.map.summary
        syn_prefix = "syn" if self.is_pro else "map"
        map_report = intermediate(output_files / f"{pn}.{syn_prefix}.rpt", "quartus-map-report")
        map_summary = intermediate(output_files / f"{pn}.{syn_prefix}.summary", "quartus-map-summary")
        fit_report = intermediate(output_files / f"{pn}.fit.rpt", "quartus-fit-report")
        fit_summary = intermediate(output_files / f"{pn}.fit.summary", "quartus-fit-summary")
        pin_report = intermediate(output_files / f"{pn}.pin", "quartus-pin-report")
        sta_report = intermediate(output_files / f"{pn}.sta.rpt", "quartus-sta-report")
        sta_summary = intermediate(output_files / f"{pn}.sta.summary", "quartus-sta-summary")
        flow_report = intermediate(output_files / f"{pn}.flow.rpt", "quartus-flow-report")
        sof_resource = intermediate(output_files / f"{pn}.sof", "quartus-sof")
        asm_report = intermediate(output_files / f"{pn}.asm.rpt", "quartus-asm-report")

        # Analysis & Synthesis
        # Pro edition renamed quartus_map to quartus_syn
        synthesis_executable = "quartus_syn" if self.is_pro else "quartus_map"
        self._map_task = task.QuartusMap(
            dispatcher=self,
            quartus_bin=quartus_bin,
            project_name=self.project_name,
            executable=synthesis_executable,
            inputs=[qsf_resource],
            outputs=[map_report, map_summary],
        )

        # Fitter
        self._fit_task = task.QuartusFit(
            dispatcher=self,
            quartus_bin=quartus_bin,
            project_name=self.project_name,
            inputs=[map_report],
            outputs=[fit_report, fit_summary, pin_report],
        )

        # Timing Analysis
        self._sta_task = task.QuartusSta(
            dispatcher=self,
            quartus_bin=quartus_bin,
            project_name=self.project_name,
            inputs=[fit_report],
            outputs=[sta_report, sta_summary],
        )

        # Assembler
        self._asm_task = task.QuartusAsm(
            dispatcher=self,
            quartus_bin=quartus_bin,
            project_name=self.project_name,
            inputs=[fit_report],
            outputs=[sof_resource, asm_report, flow_report],
        )

        # Report aggregation on demand
        for dest in self.context.filter_pending(file_type="quartus-synthesis-report"):
            task.AggregateReport(
                dispatcher=self,
                name="quartus_synthesis_report",
                title="Quartus Synthesis Report",
                inputs=[map_report, map_summary],
                outputs=[dest],
            )

        pnr_reports = list(self.context.filter_pending(file_type="quartus-pnr-report"))
        timing_summary = TimingSummaryTask.create(
            self, QuartusTimingParser, [sta_report], needed=bool(pnr_reports)
        )
        for dest in pnr_reports:
            task.AggregateReport(
                dispatcher=self,
                name="quartus_pnr_report",
                title="Quartus PnR Report",
                inputs=[timing_summary, fit_report, fit_summary, pin_report, sta_report, sta_summary, flow_report],
                outputs=[dest],
            )

        if self.output_requested("quartus-jam"):
            jam_resource = intermediate(output_files / f"{pn}.jam", "quartus-jam")
            task.QuartusPfgConvert(
                dispatcher=self,
                name="quartus_sof_jam",
                title="Generate JAM STAPL",
                inputs=[sof_resource],
                outputs=[jam_resource],
            )

        if self.output_requested("quartus-rbf"):
            rbf_resource = intermediate(output_files / f"{pn}.rbf", "quartus-rbf")
            task.QuartusPfgConvert(
                dispatcher=self,
                name="quartus_sof_rbf",
                title="Generate RBF",
                inputs=[sof_resource],
                outputs=[rbf_resource],
            )

        # Payload-bearing variants: same quartus_pfg conversion, always from
        # the payload-free .sof intermediate (quartus_pfg embeds the FSBL
        # during conversion; there is no tool that inserts it into a finished
        # .jam/.rbf). QuartusPfgConvert appends -o hps_path=<fsbl> when the
        # quartus-hps-fsbl input is attached, which it only is here.
        hps_conversions = (
            ("quartus-hps-sof", f"{pn}_hps.sof", "quartus_hps_sof", "Generate HPS SOF"),
            ("quartus-hps-jam", f"{pn}_hps.jam", "quartus_hps_jam", "Generate HPS JAM STAPL"),
            ("quartus-hps-rbf", f"{pn}_hps.rbf", "quartus_hps_rbf", "Generate HPS RBF"),
        )
        for file_type, filename, task_name, title in hps_conversions:
            if self.output_requested(file_type):
                hps_resource = intermediate(output_files / filename, file_type)
                hps_task = task.QuartusPfgConvert(
                    dispatcher=self,
                    name=task_name,
                    title=title,
                    inputs=[sof_resource],
                    outputs=[hps_resource],
                )
                hps_task.add_input(hps_fsbl_resources[0], consume=False)

        # HPS-first designs: one quartus_pfg run with -o hps=1 splits the
        # design into <base>.hps.rbf, the peripheral image with the FSBL,
        # and <base>.core.rbf, the fabric.
        if any(self.output_requested(t) for t in ("quartus-hps-periph-rbf", "quartus-core-rbf")):
            split_task = task.QuartusPfgConvert(
                dispatcher=self,
                name="quartus_split_rbf",
                title="Generate HPS-first peripheral and core RBFs",
                inputs=[sof_resource],
                outputs=[
                    intermediate(output_files / f"{pn}_split.hps.rbf", "quartus-hps-periph-rbf"),
                    intermediate(output_files / f"{pn}_split.core.rbf", "quartus-core-rbf"),
                ],
                options=["hps=1"],
                target=output_files / f"{pn}_split.rbf",
            )
            split_task.add_input(hps_fsbl_resources[0], consume=False)

        # Each conversion above reads the FSBL; it is consumed once all
        # of them have it.
        for resource in hps_fsbl_resources:
            self.context.remove_pending(resource.path)
