from __future__ import annotations
import logging
import csv
from typing import Any
from pathlib import Path

from ...base import BaseDispatcher
from ...build.context import BuildContext
from ...build.task import ResourceTypology
from ...timing_summary import GowinTimingParser, TimingSummaryTask
from . import task
from .gw_sh import Session
from .device_info import DeviceInfo, get_device_info
from .version import GowinVersion, gowin_env

class GowinDispatcher(BaseDispatcher):
    """Gowin FPGA synthesis backend

    Workflow:

    First process() call (with HDL sources):
      - Creates all tasks: init, synthesis, constraint aggregation, PnR
      - Synthesis: VHDL/Verilog → netlist.vg
      - Constraint aggregation: .cst/.sdc → aggregated files
      - PnR: netlist + constraints → bitstream
      - Adds netlist to fileset for other backends

    Subsequent process() calls:
      - Dynamically adds new constraint files as inputs to aggregation tasks
      - Task system automatically re-runs tasks with new inputs

    This allows other backends (e.g., NSL) to generate constraints between
    iterations by inspecting the netlist.
    """

    def __init__(
        self,
            context: BuildContext,
            vhdl_std: str,
            tool_name: str,
            device_info: DeviceInfo,
            gowin_version: GowinVersion | None = None,
    ):
        super().__init__(context, "gowin", tool_name=tool_name)
        self.output_base_name = "project"
        self.vhdl_std = vhdl_std
        self.device_info = device_info
        self.gowin_version = gowin_version
        self._session: Session | None = None

        # Task references (created on first process() call with HDL)
        self._pin_cst_task: Task | None = None
        self._timing_sdc_task: Task | None = None

    @property
    def gowin_path(self) -> Path:
        from ...utils import expand_path
        return expand_path(self.get_tool_option("path"))

    def _get_session(self) -> Session:
        """Get or create shared gw_sh session"""
        if self._session is not None:
            return self._session

        from ...utils import resolve_tool_exe

        try:
            gw_sh = resolve_tool_exe(self.gowin_path / "IDE" / "bin" / "gw_sh")
        except FileNotFoundError:
            raise RuntimeError(f"gw_sh not found at {self.gowin_path / 'IDE' / 'bin' / 'gw_sh'}")

        env = gowin_env(self.gowin_path)

        # Inject user-specified environment variables from tool config
        env.update(self.tool_env)

        self._session = Session(
            argv=[str(gw_sh)],
            cwd=self.context.output_path,
            env = env,
            use_pty=True,
        )

        return self._session

    async def process(self) -> None:
        """Process HDL sources and constraints

        Creates all tasks on first call with HDL sources.
        On subsequent calls, adds new constraint files as inputs to existing tasks.
        """

        # Get target from output group configuration
        if not self.context.project:
            raise ValueError("No project configured")

        if not self.device_info:
            # No target device configured - skip Gowin backend (simulation-only project)
            self.warning("No target device configured, skipping Gowin backend")
            return

        # Get output base name
        output_base_name = self.output_base_name or self.context.get_topcell()

        # Check if we have HDL sources
        has_hdl = bool(list(self.context.filter_pending(file_type=["vhdl", "verilog"])))

        if has_hdl and self._pin_cst_task is None:
            # First call with HDL sources - create all tasks
            if self.gowin_version is None:
                self.warning("Could not detect Gowin suite version")
            else:
                self.info(f"Gowin suite version {self.gowin_version}")
            self.debug("Creating all Gowin build tasks")
            await self._create_all_tasks(output_base_name)

        elif self._pin_cst_task is not None:
            # Subsequent calls - add new constraint files to existing tasks
            await self._update_constraint_inputs()

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _create_all_tasks(
        self,
        output_base_name: str
    ) -> None:
        """Create all Gowin build tasks on first call

        Creates: init, synthesis, constraint aggregation (pin + timing), and PnR tasks.
        Stores references to constraint aggregation tasks for dynamic input updates.
        """

        session = self._get_session()

        # Define resource paths
        netlist_file = self.context.output_path / "impl" / "gwsynthesis" / f"{output_base_name}.vg"
        netlist_resource = self.context.get_resource(
            netlist_file,
            file_type="gowin-netlist",
            library="work",
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name
        )
        # Consumers inspecting the netlist to generate constraints for
        # this same tool adapt their syntax to the release that reads it.
        netlist_resource.metadata['gowin_version'] = self.gowin_version

        # Stamp file that marks "the gw_sh project description is consistent
        # with the current inputs". A real file rather than a VirtualResource
        # so its mtime gates Synthesis/PnR: when no input has changed, the
        # stamp is up-to-date and every downstream task is skipped before
        # gw_sh ever launches.
        init_stamp_resource = self.context.get_stamp(".gowin_project_init.stamp")

        # Get HDL sources in dependency order
        vhdl_sources = list(self.context.filter_pending(file_type=["vhdl"]))
        verilog_sources = list(self.context.filter_pending(file_type=["verilog"]))

        # Get constraint files (may be empty on first call)
        serdes_config_sources = list(self.context.filter_pending(file_type=["gowin-serdes-config"]))

        # Define constraint file paths
        pin_cst_file = self.context.output_path / "aggregate_pins.cst"
        timing_sdc_file = self.context.output_path / "aggregate_timing.sdc"
        pin_cst_resource = self.context.get_resource(
            pin_cst_file,
            file_type="gowin-cst",
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name
        )
        timing_sdc_resource = self.context.get_resource(
            timing_sdc_file,
            file_type="gowin-sdc",
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name
        )

        # Define bitstream output
        bitstream_file = self.context.output_path / "impl" / "pnr" / f"{output_base_name}.fs"
        bitstream_bin_file = self.context.output_path / "impl" / "pnr" / f"{output_base_name}.bin"
        bitstream_resource = self.context.get_resource(
            bitstream_file,
            file_type="bitstream",
            typology=ResourceTypology.OUTPUT,
            generated_by=self.name
        )
        bitstream_bin_resource = self.context.get_resource(
            bitstream_bin_file,
            file_type="gowin-bin",
            typology=ResourceTypology.OUTPUT,
            generated_by=self.name
        )
        timing_report_resource = self.context.get_resource(
            self.context.output_path / "impl" / "pnr" / f"{output_base_name}.tr",
            file_type="gowin-timing-report",
            typology=ResourceTypology.INTERMEDIATE,
            generated_by=self.name,
        )

        # Create HDL input resources with metadata
        hdl_input_resources = []

        # Create resources for bundled IEEE library files (math_real)
        # These will be generated by a task
        ieee_dir = self.context.output_path / "ieee"
        ieee_file_resources = []
        for filename in ["math_real.vhdl", "math_real-body.vhdl"]:
            ieee_path = ieee_dir / filename
            resource = self.context.get_resource(
                ieee_path,
                file_type='vhdl',
                library='ieee',
                typology=ResourceTypology.INTERMEDIATE,
                generated_by=self.name
            )
            resource.metadata['language'] = 'vhdl'
            ieee_file_resources.append(resource)
            hdl_input_resources.append(resource)

        # Create task to copy bundled IEEE files
        task.CopyBundledIeeeFiles(
            dispatcher=self,
            outputs=ieee_file_resources
        )

        for source in vhdl_sources + verilog_sources:
            # Add custom metadata for Gowin task
            source.metadata['language'] = 'vhdl' if source in vhdl_sources else 'verilog'
            hdl_input_resources.append(source)

        # Handle SerDes configuration if present (Gowin 5-series)
        # Must be done before ProjectInit since CSR file is added to project
        serdes_csr_resource = None
        if serdes_config_sources:
            if self.device_info.klut_count is None:
                self.warning(
                    f"SerDes config found but device {self.device_info} doesn't appear to support SerDes"
                )
            else:
                # Create CSR output path
                serdes_csr_file = self.context.output_path / "serdes_init.csr"
                serdes_csr_resource = self.context.get_resource(
                    serdes_csr_file,
                    file_type="gowin-serdes-init",
                    typology=ResourceTypology.INTERMEDIATE,
                    generated_by=self.name
                )

                # Get input TOML resource (use first if multiple)
                if len(serdes_config_sources) > 1:
                    self.warning(
                        f"Multiple SerDes configs found, using first: {serdes_config_sources[0].path}"
                    )
                toml_resource = serdes_config_sources[0]

                # Create SerDes to CSR conversion task
                task.SerDesToCsr(
                    dispatcher=self,
                    klut_count=self.device_info.klut_count,
                    inputs=[toml_resource],
                    outputs=[serdes_csr_resource]
                )

                # Add CSR to pending queue

                self.info(f"SerDes CSR will be generated from {serdes_config_sources[0].path}")

        # Build init task inputs: HDL files + optional CSR
        init_inputs = list(hdl_input_resources)
        if serdes_csr_resource is not None:
            serdes_csr_resource.metadata = {'file_type': 'gowin-serdes-init'}
            init_inputs.append(serdes_csr_resource)

        # Create project init task
        init_task = task.ProjectInit(
            dispatcher=self,
            session=session,
            output_base_name=output_base_name,
            output_dir=self.context.output_path,
            inputs=init_inputs,
            outputs=[init_stamp_resource],
        )
        self.attach_definition_dependencies(init_task)

        # Report directories, read as a whole by the report aggregation
        syn_report_dir, pnr_report_dir = (
            self.context.get_resource(
                self.context.output_path / "impl" / subdir,
                file_type=file_type,
                typology=ResourceTypology.INTERMEDIATE,
                generated_by=self.name,
                directory=True,
            )
            for subdir, file_type in (
                ("gwsynthesis", "gowin-synthesis-report-dir"),
                ("pnr", "gowin-pnr-report-dir"),
            )
        )

        # Create synthesis task
        synth_task = task.Synthesis(
            dispatcher=self,
            session=session,
            project_init=init_task,
            inputs=[init_stamp_resource],
            outputs=[netlist_resource, syn_report_dir]
        )

        # Add netlist to pending queue

        # Create pin constraint aggregation task (.cst files)
        # Store reference for dynamic input updates
        self._pin_cst_task = task.AggregateConstraints(
            dispatcher=self,
            file_type="gowin-cst",
            inputs=[],
            outputs=[pin_cst_resource]
        )

        # Create timing constraint aggregation task (.sdc files)
        # Store reference for dynamic input updates
        self._timing_sdc_task = task.AggregateConstraints(
            dispatcher=self,
            file_type="gowin-sdc",
            inputs=[],
            outputs=[timing_sdc_resource]
        )

        # Depend on the build definition files so that dropping a constraint
        # file from the sources (which changes a definition file's mtime but
        # none of the remaining constraint files) forces re-aggregation. These
        # are non-consuming inputs of a foreign file_type, so work() filters
        # them out and never concatenates their content.
        self.attach_definition_dependencies(self._pin_cst_task)
        self.attach_definition_dependencies(self._timing_sdc_task)

        # Create PnR task (depends on init + netlist + constraints)
        pnr_task = task.PnR(
            dispatcher=self,
            session=session,
            project_init=init_task,
            inputs=[init_stamp_resource, netlist_resource, pin_cst_resource, timing_sdc_resource],
            outputs=[bitstream_resource, bitstream_bin_resource, timing_report_resource,
                     pnr_report_dir]
        )

        # Create report aggregation tasks for any requested report outputs
        syn_report_outputs = list(self.context.filter_pending(file_type="gowin-synthesis-report"))
        if syn_report_outputs:
            for dest in syn_report_outputs:
                task.AggregateSynthesisReport(
                    dispatcher=self,
                    output_base_name=output_base_name,
                    inputs=[syn_report_dir],
                    outputs=[dest],
                )

        pnr_report_outputs = list(self.context.filter_pending(file_type="gowin-pnr-report"))
        timing_summary = TimingSummaryTask.create(
            self,
            GowinTimingParser,
            [timing_report_resource],
            needed=bool(pnr_report_outputs),
        )
        if pnr_report_outputs:
            for dest in pnr_report_outputs:
                task.AggregatePnrReport(
                    dispatcher=self,
                    output_base_name=output_base_name,
                    inputs=[timing_summary, pnr_report_dir],
                    outputs=[dest],
                )

        # Add bitstreams to pending queue

    async def _update_constraint_inputs(self) -> None:
        """Add new constraint files as inputs to existing aggregation tasks

        Called on subsequent process() iterations when new constraint files appear.
        """

        # Get all constraint files from pending queue
        cst_sources = list(self.context.filter_pending(file_type=["gowin-cst"]))
        sdc_sources = list(self.context.filter_pending(file_type=["gowin-sdc"]))

        # Get current input paths from tasks
        existing_cst_paths = {r.path for r in self._pin_cst_task.inputs}
        existing_sdc_paths = {r.path for r in self._timing_sdc_task.inputs}
        # Do not consider the file we generate ourselves either
        existing_cst_paths |= {r.path for r in self._pin_cst_task.outputs}
        existing_sdc_paths |= {r.path for r in self._timing_sdc_task.outputs}

        # Find new .cst files
        for source in cst_sources:
            if source.path not in existing_cst_paths:
                self.debug(f"Adding new .cst constraint: {source.path}")
                self._pin_cst_task.add_input(source, consume = False)

        # Find new .sdc files
        for source in sdc_sources:
            if source.path not in existing_sdc_paths:
                self.debug(f"Adding new .sdc constraint: {source.path}")
                self._timing_sdc_task.add_input(source, consume = False)
