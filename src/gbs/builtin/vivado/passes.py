"""Vivado Pass definitions"""

from __future__ import annotations
from typing import Any
from pathlib import Path

from ...protocol import Dispatcher
from .base import VivadoPassBase
from .dfx_dispatcher import VivadoDfxModuleDispatcher, VivadoDfxPlatformDispatcher
from .dispatcher import VivadoDispatcher


class VivadoSynthesizePass(VivadoPassBase):
    """Pass that synthesizes HDL to Xilinx FPGA outputs

    This pass uses Vivado tools in non-project mode to:
    - Create an in-memory project with HDL sources
    - Run synthesis, optimization, placement, and routing
    - Generate bitstream and various reports

    Input types:
        - vhdl: VHDL source files
        - verilog: Verilog source files
        - xilinx-xci: Xilinx IP core files
        - xilinx-xdc: Xilinx Design Constraints
        - xilinx-constraints-tcl: TCL-based constraints
        - vivado-block-design: Vivado block design files
        - vivado-init-tcl: TCL scripts to run at project init
        - vivado-ip-zip: Packaged IP archives
        - vivado-ip-repository: IP repository directories
        - vivado-bus-definition: Custom bus interface XML definitions
        - vivado-bus-zip: Archive of custom bus interface XML definitions

    Output types:
        - vivado-routing-report: Route status report
        - vivado-timing-report: Timing summary report
        - vivado-power-report: Power estimation report
        - vivado-usage-report: Resource utilization report
        - vivado-netlist-edif: Post-implementation EDIF netlist
        - vivado-drc-report: Design Rule Check report
        - vivado-checkpoint: Post-implementation checkpoint
        - vivado-bitstream: Final bitstream file
    """
    name = "vivado-synthesize"
    input_types = {
        "vhdl",
        "verilog",
        "xilinx-xci",
        "xilinx-xdc",
        "xilinx-constraints-tcl",
        "vivado-block-design",
        "vivado-init-tcl",
        "vivado-ip-zip",
        "vivado-ip-repository",
        "vivado-bus-definition",
        "vivado-bus-zip",
    }
    output_types = {
        "vivado-routing-report",
        "vivado-io-report",
        "vivado-timing-report",
        "vivado-power-report",
        "vivado-usage-report",
        "vivado-netlist-edif",
        "vivado-drc-report",
        "vivado-checkpoint",
        # Canonical shared names + the legacy aliases planners have
        # been trained on. Passing both keeps existing project files
        # working; new projects should use the canonical form.
        "bitstream",           "vivado-bitstream",
        "synthesis-report",    "vivado-synthesis-report",
        "pnr-report",          "vivado-pnr-report",
        "timing-summary",
    }

    runs_pnr = True

    def dispatchers(self, context) -> list[Dispatcher]:
        """Create Vivado dispatcher for execution

        Args:
            context: Build context to pass to dispatcher

        Returns:
            VivadoDispatcher instance
        """
        vhdl_std = self.config.get("vhdl_standard", "1993")
        vivado_tool = self.resolve_tool_identifier("vivado")
        target = self.config.get("target", {})

        return [VivadoDispatcher(
            context=context,
            vhdl_std=vhdl_std,
            target=target,
            vivado_tool=vivado_tool,
        )]


class VivadoDfxPass(VivadoPassBase):
    """Pass running the Dynamic Function eXchange flow

    Takes the place of VivadoSynthesizePass for the output groups with a
    `dfx` section. A platform group builds the static design with a
    reference module in each partition, and packages it (dfx-platform).
    A module group builds partial bitstreams on such a package.
    """
    name = "vivado-dfx"
    # All the types of the flat flow, as the planner asks for those of
    # every loaded repository. The dispatcher rejects the sources the
    # flow has no support for.
    input_types = VivadoSynthesizePass.input_types | {"dfx-platform"}
    output_types = VivadoSynthesizePass.output_types | {"partial-bitstream", "dfx-platform"}

    runs_pnr = True
    implements_dfx = True

    def dispatchers(self, context) -> list[Dispatcher]:
        dfx = self.config["dfx"]
        if "platform" in dfx:
            cls, kwargs = VivadoDfxPlatformDispatcher, {"platform": dfx["platform"]}
        else:
            cls, kwargs = VivadoDfxModuleDispatcher, {"module": dfx["module"]}
        return [cls(
            context=context,
            **kwargs,
            vhdl_std=self.config.get("vhdl_standard", "1993"),
            target=self.config.get("target", {}),
            vivado_tool=self.resolve_tool_identifier("vivado"),
        )]
