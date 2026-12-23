"""Vivado tasks of the Dynamic Function eXchange (DFX) flow

Non-project flow of UG909, split in two builds. Every Vivado task runs
in a Vivado of its own and hands its result to the next ones as a
checkpoint, so tasks run in parallel where they can, and only what
changed is built again.

A platform build implements the static design with a reference module
in each reconfigurable partition, then packages the locked static design:

    StaticSynthesis --> ModuleSynthesis (per partition)
          |                  |
          +--> Implementation (all partitions) --> BitstreamWrite
                      |
                      +--> PlatformPackage

A module build implements one module in the locked static design of a
platform package:

    PlatformUnpack --> ModuleSynthesis --> Implementation
                                                 |
                       ConfigurationVerify --> BitstreamWrite
"""

from __future__ import annotations
import hashlib
import json
import zipfile
from dataclasses import dataclass
from pathlib import Path

from ...build import tcl
from ...build.task import BuildError, Task
from ...project.dfx import PACKAGE_MANIFEST
from .project import ProjectCommand
from .task import ReportingCommand

__all__ = ["ReconfigurableCell", "Platform", "StaticSynthesis", "ModuleSynthesis",
           "Implementation", "ConfigurationVerify", "BitstreamWrite", "PlatformPackage",
           "PlatformUnpack", "userid_of"]

# Resource types private to the flow
STATIC_SYNTH = "vivado-dfx-static-synth"
STATIC_ROUTED = "vivado-dfx-static-routed"
REFERENCE = "vivado-dfx-reference"
MODULE_SYNTH = "vivado-dfx-module-synth"
INTERFACE_ENTITY = "vivado-dfx-entity"
INTERFACE_CLOCKS = "vivado-dfx-clocks"
INTERFACE_PORTS = "vivado-dfx-ports"
# Cell of a partition in the static design, as found there: a partition
# without instance is the black box no other partition names
INTERFACE_INSTANCE = "vivado-dfx-instance"
INSTANCE_FILE = "instance.txt"
VIVADO_VERSION = "vivado-dfx-version"
MANIFEST = "vivado-dfx-manifest"
VERIFY_REPORT = "vivado-dfx-verify-report"

# Version of the platform package layout
PLATFORM_FORMAT = 1

# Files of a platform package, besides the interface of each partition,
# stored as <partition>/<file>
PACKAGE_STATIC = "static_routed.dcp"
PACKAGE_REFERENCE = "reference.dcp"
# PACKAGE_MANIFEST (manifest.json): gbs reads the part and partitions of
# a package from it when loading a project
# Description file of a partition, when it has one
PACKAGE_DESCRIPTION = "description.yaml"
INTERFACE_FILES = {
    INTERFACE_ENTITY: "entity.txt",
    INTERFACE_CLOCKS: "clocks.xdc",
    INTERFACE_PORTS: "ports.txt",
}

# Procedures the tasks use. Out-of-context synthesis sees nothing above
# the module: the entity, ports and clocks of the hole a module fills
# are read from the static design.
DFX_TCL = r"""
proc gbs_dfx_boxes {cells} {
  set ret {}
  foreach box $cells { lappend ret "$box ([get_property REF_NAME $box])" }
  expr {[llength $ret] ? [join $ret ", "] : "none"}
}

# Cell of a partition: its instance, or else among the black boxes no
# other partition has, the one of its entity when a plugin told it, the
# only one otherwise. Partitions found before count as taken.
set ::gbs_dfx_found {}
proc gbs_dfx_interface {partition instance entity taken instance_path entity_path clocks_path ports_path} {
  set boxes [get_cells -quiet -hierarchical -filter IS_BLACKBOX]
  if {$instance eq ""} {
    set free {}
    foreach box $boxes {
      if {[lsearch -exact [concat $taken $::gbs_dfx_found] $box] < 0} { lappend free $box }
    }
    if {$entity ne ""} {
      set match {}
      foreach box $free {
        if {[string equal -nocase [get_property REF_NAME $box] $entity]} { lappend match $box }
      }
      set what "black boxes of entity $entity"
    } else {
      set match $free
      set what "black boxes no other partition has"
    }
    if {[llength $match] != 1} {
      catch {send_msg_id {GBS 2-1} ERROR "DFX partition $partition has no instance, and the static design has [llength $match] $what. Black boxes found: [gbs_dfx_boxes $boxes]. Give its instance."}
      return
    }
    set cell [lindex $match 0]
  } else {
    set cell [get_cells -quiet $instance]
    if {[llength $cell] != 1 || ![get_property IS_BLACKBOX $cell]} {
      set what [expr {[llength $cell] == 1 ? "is not a black box" : "does not exist"}]
      catch {send_msg_id {GBS 2-1} ERROR "DFX instance $instance $what in the static design. Black boxes found: [gbs_dfx_boxes $boxes]"}
      return
    }
    if {$entity ne "" && ![string equal -nocase [get_property REF_NAME $cell] $entity]} {
      catch {send_msg_id {GBS 2-1} ERROR "DFX instance $instance of partition $partition is a black box of entity [get_property REF_NAME $cell], the partition is $entity"}
      return
    }
  }
  lappend ::gbs_dfx_found [get_property NAME $cell]
  set f [open $instance_path w]
  puts $f [get_property NAME $cell]
  close $f
  set f [open $entity_path w]
  puts $f [get_property REF_NAME $cell]
  close $f
  set f [open $clocks_path w]
  puts $f "# Clocks of the static design at the ports of $cell"
  foreach pin [get_pins -of_objects $cell -filter {DIRECTION == IN}] {
    set add ""
    foreach clock [get_clocks -quiet -of_objects $pin] {
      puts $f "create_clock -name {$clock} -period [get_property PERIOD $clock] -waveform {[get_property WAVEFORM $clock]}$add \[get_ports {[get_property REF_PIN_NAME $pin]}\]"
      set add " -add"
    }
  }
  close $f
  set f [open $ports_path w]
  foreach pin [get_pins -of_objects $cell] {
    puts $f "[string tolower [get_property DIRECTION $pin]] [get_property REF_PIN_NAME $pin]"
  }
  close $f
}

proc gbs_dfx_ports {path} {
  set f [open $path w]
  foreach port [get_ports] {
    puts $f "[string tolower [get_property DIRECTION $port]] [get_property NAME $port]"
  }
  close $f
}

proc gbs_dfx_version {path} {
  set f [open $path w]
  puts $f [version -short]
  close $f
}
"""


@dataclass(frozen=True)
class ReconfigurableCell:
    """Cell of the static design that modules are swapped in"""
    name: str
    instance: str
    region: tuple[str, ...] = ()
    # Entity of the black box, when a plugin generating it said so: finds
    # the cell without instance, checks it with one
    entity: str = ""

    @property
    def pblock(self) -> str:
        return f"pblock_{self.name}"

    @property
    def cell(self) -> tcl.Expansion:
        return tcl.Expansion(["get_cells", self.instance])

    def resolved(self, path: Path) -> "ReconfigurableCell":
        """The cell with the instance static synthesis found, from its
        instance file"""
        return ReconfigurableCell(self.name, path.read_text().strip(), self.region,
                                  self.entity)


class Platform:
    """Manifest of a platform package"""

    def __init__(self, data: dict):
        self.data = data

    @classmethod
    def load(cls, path: Path) -> "Platform":
        return cls(json.loads(path.read_text()))

    @property
    def part(self) -> str:
        return self.data["part"]

    @property
    def vivado(self) -> str:
        return self.data["vivado"]

    @property
    def userid(self) -> str:
        return self.data["userid"]

    @property
    def partitions(self) -> dict[str, dict]:
        return self.data["partitions"]

    def cell(self, name: str) -> ReconfigurableCell:
        return ReconfigurableCell(name, self.partitions[name]["instance"])


def userid_of(static: Path) -> str:
    """USERID of the bitstreams built on a locked static design

    A partial bitstream only fits the full ones of the same static
    design: the files that go together have the same USERID.
    """
    with open(static, "rb") as f:
        digest = hashlib.file_digest(f, "sha256")
    return f"0x{digest.hexdigest()[:8]}"


def ports_read(path: Path) -> dict[str, str]:
    """Port name to direction, from a ports file"""
    ports = {}
    for line in path.read_text().splitlines():
        if line.strip():
            direction, name = line.split(None, 1)
            ports[name] = direction
    return ports


def ports_compare(expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    """Differences between the ports of a partition and those of a module"""
    problems = []
    for name in sorted(expected.keys() - actual.keys()):
        problems.append(f"missing {expected[name]} port {name}")
    for name in sorted(actual.keys() - expected.keys()):
        problems.append(f"extra {actual[name]} port {name}")
    for name in sorted(expected.keys() & actual.keys()):
        if expected[name] != actual[name]:
            problems.append(f"port {name} is {actual[name]}, the partition has it {expected[name]}")
    return problems


class _SessionOwner:
    """Task mixin running work_in_session() in a Vivado of its own

    The session is closed as soon as the work is done: a Vivado holding
    an implemented design takes gigabytes of memory.
    """

    async def work(self) -> None:
        async with self.dispatcher.context.semaphore:
            for output in self.outputs:
                output.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                await self.work_in_session()
            finally:
                await self.session.close()

    async def step_run(self, step: str, *argv) -> None:
        """Run a command, failing the build if it reports an error"""
        await self.command_run(tcl.Command(list(argv)))
        self.error_check(step)

    async def procedures_load(self, directory: Path) -> None:
        script = directory / "gbs_dfx.tcl"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(DFX_TCL)
        await self.step_run("load the DFX procedures", "source", str(script))

    async def in_memory_project_create(self) -> None:
        await self.step_run("create the project", "create_project", "-in_memory",
                            "-part", self.part)
        await self.project_configure()

    async def checkpoint_write(self, path: Path) -> None:
        await self.step_run("write the checkpoint", "write_checkpoint", "-force", str(path))

    def input_path(self, file_type: str, tag: str | None = None) -> Path:
        resource, = [r for r in self.inputs_of_type(file_type)
                     if tag is None or r.metadata.get("dfx_partition") == tag]
        return resource.path

    def output_path(self, file_type: str, tag: str | None = None) -> Path:
        resource, = [r for r in self.outputs_of_type(file_type)
                     if tag is None or r.metadata.get("dfx_partition") == tag]
        return resource.path

    def cells_resolve(self) -> None:
        """Take the instances static synthesis found, given as inputs"""
        if self.inputs_of_type(INTERFACE_INSTANCE):
            self.cells = [c.resolved(self.input_path(INTERFACE_INSTANCE, c.name))
                          for c in self.cells]


class StaticSynthesis(_SessionOwner, ProjectCommand):
    """Synthesize the topcell, the reconfigurable cells left as black boxes

    Writes the interface of each cell, its resources tagged with the
    partition name.
    """

    def __init__(self, dispatcher, session, part: str, cells: list[ReconfigurableCell],
                 inputs: list, outputs: list):
        super().__init__(dispatcher=dispatcher, name="dfx_static_synth", session=session,
                         inputs=inputs, outputs=outputs,
                         description="Vivado DFX static synthesis")
        self.part = part
        self.cells = cells

    async def work_in_session(self) -> None:
        context = self.dispatcher.context
        topcell = context.get_topcell()

        await self.update_progress(0.0, "Init")
        await self.in_memory_project_create()
        for resource in self.inputs_of_type("vivado-init-tcl"):
            await self.step_run("run the user init scripts", "source", str(resource.path))
        await self.sources_add(self.inputs, 0.1, 0.1)
        await self.top_set(topcell, context.get_topcell_library() or "work")
        self.error_check("add the design sources")

        await self.update_progress(0.2, "IPs")
        await self.step_run(
            "generate the IP cores", "foreach", "ip", tcl.Expansion(["get_ips"]),
            "generate_target {synthesis implementation} $ip; synth_ip $ip")

        await self.update_progress(0.3, "Synth")
        await self.step_run("synthesize the static design", "synth_design",
                            "-top", topcell, "-part", self.part, "-assert")

        await self.update_progress(0.9, "Interface")
        await self.procedures_load(self.output_path(STATIC_SYNTH).parent)
        taken = [c.instance for c in self.cells if c.instance]
        for cell in self.cells:
            await self.step_run(
                f"read the interface of DFX partition {cell.name}", "gbs_dfx_interface",
                cell.name, cell.instance, cell.entity, " ".join(taken),
                str(self.output_path(INTERFACE_INSTANCE, cell.name)),
                *(str(self.output_path(t, cell.name)) for t in INTERFACE_FILES))
        await self.checkpoint_write(self.output_path(STATIC_SYNTH))


class ModuleSynthesis(_SessionOwner, ProjectCommand):
    """Synthesize a reconfigurable module out of context

    The sources are those of the module only, so each module may have
    its own version of the entity. The top is the entity of the
    partition, which a plugin may generate around the module.

    For a module built on a platform package, a Vivado version other than
    that of the platform is reported. In any case, the ports of the result
    must be those of the partition.
    """

    def __init__(self, dispatcher, session, part: str, name: str,
                 sources: list, constraints: list, inputs: list, outputs: list,
                 consume: bool = False):
        super().__init__(dispatcher=dispatcher, name=f"dfx_{name}_synth", session=session,
                         inputs=[], outputs=outputs,
                         description=f"Vivado DFX synthesis of {name}")
        self.part = part
        self.sources = sources
        self.constraints = constraints
        # A platform build shares sources with its static design: leave
        # them in the queue for it
        for resource in sources:
            self.add_input(resource, consume=consume)
        for resource in [*constraints, *inputs]:
            self.add_input(resource, consume=consume and resource in constraints)

    def _platform_checks(self) -> None:
        manifests = self.inputs_of_type(MANIFEST)
        if manifests:
            platform = Platform.load(manifests[0].path)
            version = self.output_path(VIVADO_VERSION).read_text().strip()
            if version != platform.vivado:
                # Not fatal: a newer Vivado opens the checkpoints of an older
                # one, pr_verify and the platform ID catch modules that do
                # not fit. An older Vivado fails opening them, saying so.
                self.warning(
                    f"The platform was built with Vivado {platform.vivado}, this is "
                    f"Vivado {version}: AMD expects one version for a DFX design")

    async def work_in_session(self) -> None:
        entity = self.input_path(INTERFACE_ENTITY).read_text().strip()
        work_dir = self.output_path(MODULE_SYNTH).parent

        await self.update_progress(0.0, "Init")
        await self.procedures_load(work_dir)
        if self.outputs_of_type(VIVADO_VERSION):
            await self.step_run("read the Vivado version", "gbs_dfx_version",
                                str(self.output_path(VIVADO_VERSION)))
        self._platform_checks()

        await self.in_memory_project_create()
        await self.sources_add(self.sources, 0.1, 0.1)
        # Out of context constraints stay out of the checkpoint: once the
        # module is in place, the clocks come from the static design.
        for path in [self.input_path(INTERFACE_CLOCKS), *(c.path for c in self.constraints)]:
            await self.command_run(tcl.Command([
                "read_xdc", "-mode", "out_of_context", str(path)]))
        self.error_check("add the module sources")

        await self.update_progress(0.2, "Synth")
        await self.step_run("synthesize the module", "synth_design", "-top", entity,
                            "-part", self.part, "-mode", "out_of_context")
        await self.step_run(
            "resolve every entity of the module", "foreach", "cell",
            tcl.Expansion(["get_cells", "-quiet", "-hierarchical", "-filter", "IS_BLACKBOX"]),
            'catch {send_msg_id {GBS 2-2} ERROR "Black box cell $cell '
            'of unresolved entity [get_property REF_NAME $cell]"}')

        ports = work_dir / "ports.txt"
        await self.step_run("list the ports of the module", "gbs_dfx_ports", str(ports))
        problems = ports_compare(ports_read(self.input_path(INTERFACE_PORTS)),
                                 ports_read(ports))
        if problems:
            raise BuildError(
                f"The ports of entity '{entity}' do not match those of the partition:\n"
                + "\n".join(f"  - {p}" for p in problems))
        await self.checkpoint_write(self.output_path(MODULE_SYNTH))


class Implementation(_SessionOwner, ReportingCommand):
    """Place and route the static design with modules in place

    With the synthesized static design as input, implements it along with
    a module in each cell, then strips the modules and locks the result.
    With a locked static design, implements one module in its cell, the
    other cells holding no logic.
    """

    def __init__(self, dispatcher, session, name: str, cells: list[ReconfigurableCell],
                 inputs: list, outputs: list):
        super().__init__(dispatcher=dispatcher, name=f"dfx_{name}_impl", session=session,
                         inputs=inputs, outputs=outputs,
                         description=f"Vivado DFX implementation of {name}")
        self.cells = cells

    @property
    def implements_static(self) -> bool:
        return bool(self.inputs_of_type(STATIC_SYNTH))

    def _empty_cells(self) -> list[ReconfigurableCell]:
        """Other cells of the platform, for a module build"""
        manifests = self.inputs_of_type(MANIFEST)
        if not manifests:
            return []
        platform = Platform.load(manifests[0].path)
        linked = {c.name for c in self.cells}
        return [platform.cell(name) for name in platform.partitions if name not in linked]

    async def work_in_session(self) -> None:
        self.cells_resolve()
        work_dir = self.output_path("vivado-checkpoint").parent
        await self.update_progress(0.0, "Open")
        await self.procedures_load(work_dir)
        static = STATIC_SYNTH if self.implements_static else STATIC_ROUTED
        await self.step_run("open the static design", "open_checkpoint",
                            str(self.input_path(static)))

        for cell in self.cells:
            if self.implements_static:
                await self.step_run("make the instance reconfigurable", "set_property",
                                    "HD.RECONFIGURABLE", "true", cell.cell)
            await self.step_run(f"link the module of partition {cell.name}",
                                "read_checkpoint", "-cell", cell.instance,
                                str(self.input_path(MODULE_SYNTH, cell.name)))
            # Generated constraints look cells up in the whole design,
            # which had holes when they ran for the static design
            for resource in self.inputs_of_type("xilinx-constraints-tcl"):
                await self.step_run("constrain the module", "read_xdc", "-unmanaged",
                                    "-cells", cell.instance, str(resource.path))
            if self.implements_static:
                await self._floorplan(cell)
        for cell in self._empty_cells():
            await self.step_run(f"leave partition {cell.name} empty", "update_design",
                                "-cell", cell.instance, "-buffer_ports")

        for progress, step, command in [
                (0.2, "optimize", "opt_design"),
                (0.3, "place", "place_design"),
                (0.5, "route", "route_design"),
        ]:
            await self.update_progress(progress, step.capitalize())
            await self.step_run(f"{step} the design", command)

        await self.reports_generate()
        for resource in self.outputs_of_type("vivado-usage-report"):
            for cell in self.cells:
                await self.command_run(tcl.Command([
                    "report_utilization", "-append", "-file", str(resource.path),
                    "-pblocks", tcl.Expansion(["get_pblocks", "-of_objects", cell.cell]),
                ]))
        self.error_check("write the reports")

        if self.implements_static:
            await self.update_progress(0.9, "Lock static")
            await self.step_run("read the Vivado version", "gbs_dfx_version",
                                str(self.output_path(VIVADO_VERSION)))
            for cell in self.cells:
                await self.step_run(f"strip the module of partition {cell.name}",
                                    "update_design", "-cell", cell.instance, "-black_box")
            await self.step_run("lock the static design", "lock_design",
                                "-level", "routing")
            await self.checkpoint_write(self.output_path(STATIC_ROUTED))

    async def _floorplan(self, cell: ReconfigurableCell) -> None:
        """Reserve the region of a reconfigurable cell"""
        pblock = tcl.Expansion(["get_pblocks", cell.pblock])
        await self.command_run(tcl.Command(["create_pblock", cell.pblock]))
        await self.command_run(tcl.Command(["add_cells_to_pblock", pblock, cell.cell]))
        for sites in cell.region:
            await self.command_run(tcl.Command(["resize_pblock", pblock, "-add", sites]))
        await self.command_run(tcl.Command([
            "set_property", "SNAPPING_MODE", "ON", pblock]))
        self.error_check(f"floorplan DFX partition {cell.name}")


class ConfigurationVerify(_SessionOwner, ProjectCommand):
    """Check that a module was implemented on the static design of its platform"""

    def __init__(self, dispatcher, session, inputs: list, outputs: list):
        super().__init__(dispatcher=dispatcher, name="dfx_verify", session=session,
                         inputs=inputs, outputs=outputs,
                         description="Vivado DFX configuration check")

    async def work_in_session(self) -> None:
        await self.step_run(
            "verify that the module fits the static design of the platform", "pr_verify",
            "-full_check", "-initial", str(self.input_path(REFERENCE)),
            "-additional", tcl.Expansion(["list", str(self.input_path("vivado-checkpoint"))]),
            "-file", str(self.output_path(VERIFY_REPORT)))


class BitstreamWrite(_SessionOwner, ProjectCommand):
    """Write the full bitstream and the partial ones of an implementation

    Partial bitstreams are tagged with their partition. The USERID comes
    from the locked static design, or from the manifest of its platform.
    """

    def __init__(self, dispatcher, session, name: str, cells: list[ReconfigurableCell],
                 inputs: list, outputs: list):
        super().__init__(dispatcher=dispatcher, name=f"dfx_{name}_bitstream",
                         session=session, inputs=inputs, outputs=outputs,
                         description=f"Vivado DFX bitstreams of {name}")
        self.cells = cells

    def userid(self) -> str:
        manifests = self.inputs_of_type(MANIFEST)
        if manifests:
            return Platform.load(manifests[0].path).userid
        return userid_of(self.input_path(STATIC_ROUTED))

    async def work_in_session(self) -> None:
        self.cells_resolve()
        await self.update_progress(0.0, "Open")
        await self.step_run("open the routed design", "open_checkpoint",
                            str(self.input_path("vivado-checkpoint")))
        # Also as USR_ACCESS, which the design can read (USR_ACCESSE2)
        for property_ in "BITSTREAM.CONFIG.USERID", "BITSTREAM.CONFIG.USR_ACCESS":
            await self.command_run(tcl.Command([
                "set_property", property_, self.userid(),
                tcl.Expansion(["current_design"])]))
        await self.command_run(tcl.Command([
            "set_param", "drc.maxLimitREQP1839and1840", "0"]))

        for resource in self.outputs_of_type("bitstream"):
            await self.update_progress(0.3, "Bitstream")
            await self.step_run("write the full bitstream", "write_bitstream", "-force",
                                "-no_partial_bitfile", str(resource.path))
        for cell in self.cells:
            await self.update_progress(0.7, "Partial bitstream")
            await self.step_run(f"write the partial bitstream of {cell.name}",
                                "write_bitstream", "-force", "-cell", cell.instance,
                                str(self.output_path("partial-bitstream", cell.name)))


class PlatformPackage(Task):
    """Gather what module builds need from a platform build in a zip"""

    def __init__(self, dispatcher, part: str, topcell: str,
                 cells: list[ReconfigurableCell], descriptions: dict,
                 inputs: list, outputs: list):
        super().__init__(dispatcher, "dfx_platform_package", inputs=inputs,
                         outputs=outputs, description="Package the DFX platform")
        self.part = part
        self.topcell = topcell
        self.cells = cells
        # Partition to the resource of its description file
        self.descriptions = descriptions
        for resource in descriptions.values():
            self.add_input(resource, consume=False)

    def _input(self, file_type: str, tag: str | None = None) -> Path:
        resource, = [r for r in self.inputs_of_type(file_type)
                     if tag is None or r.metadata.get("dfx_partition") == tag]
        return resource.path

    async def work(self) -> None:
        if self.inputs_of_type(INTERFACE_INSTANCE):
            self.cells = [c.resolved(self._input(INTERFACE_INSTANCE, c.name))
                          for c in self.cells]
        static = self._input(STATIC_ROUTED)
        manifest = {
            "format": PLATFORM_FORMAT,
            "part": self.part,
            "topcell": self.topcell,
            "vivado": self._input(VIVADO_VERSION).read_text().strip(),
            "userid": userid_of(static),
            "partitions": {
                cell.name: {
                    "instance": cell.instance,
                    "region": list(cell.region),
                    "entity": self._input(INTERFACE_ENTITY, cell.name).read_text().strip(),
                } for cell in self.cells},
        }
        for output in self.outputs:
            output.path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(output.path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(PACKAGE_MANIFEST, json.dumps(manifest, indent=2) + "\n")
                zf.write(static, PACKAGE_STATIC)
                zf.write(self._input("vivado-checkpoint"), PACKAGE_REFERENCE)
                for cell in self.cells:
                    for file_type, filename in INTERFACE_FILES.items():
                        zf.write(self._input(file_type, cell.name), f"{cell.name}/{filename}")
                for name, resource in self.descriptions.items():
                    zf.write(resource.path, f"{name}/{PACKAGE_DESCRIPTION}")
        self.info(f"Packaged DFX platform, USERID {manifest['userid']}")


class PlatformUnpack(Task):
    """Extract a platform package, for one partition, checking it fits

    Outputs: the manifest, the locked static design, the reference
    implementation, and the interface of the partition.
    """

    def __init__(self, dispatcher, part: str, partition: str, inputs: list, outputs: list):
        super().__init__(dispatcher, "dfx_platform_unpack", inputs=inputs, outputs=outputs,
                         description="Unpack the DFX platform")
        self.part = part
        self.partition = partition

    def _check(self, package: Path, platform: Platform) -> None:
        if platform.data.get("format") != PLATFORM_FORMAT:
            raise BuildError(f"{package}: platform package format "
                             f"{platform.data.get('format')}, this gbs reads format "
                             f"{PLATFORM_FORMAT}: build the platform again")
        if platform.part.lower() != self.part.lower():
            raise BuildError(f"{package}: the platform is for part {platform.part}, "
                             f"this output group targets {self.part}")
        if self.partition not in platform.partitions:
            raise BuildError(f"{package}: the platform has no partition '{self.partition}', "
                             f"only {', '.join(platform.partitions)}")

    async def work(self) -> None:
        package, = [r.path for r in self.inputs if getattr(r, "file_type", None)
                    == "dfx-platform"]
        try:
            with zipfile.ZipFile(package) as zf:
                platform = Platform(json.loads(zf.read(PACKAGE_MANIFEST)))
                self._check(package, platform)
                members = {
                    MANIFEST: PACKAGE_MANIFEST,
                    STATIC_ROUTED: PACKAGE_STATIC,
                    REFERENCE: PACKAGE_REFERENCE,
                    **{t: f"{self.partition}/{f}" for t, f in INTERFACE_FILES.items()},
                }
                for file_type, member in members.items():
                    resource, = self.outputs_of_type(file_type)
                    resource.path.parent.mkdir(parents=True, exist_ok=True)
                    resource.path.write_bytes(zf.read(member))
        except (zipfile.BadZipFile, KeyError, ValueError) as e:
            raise BuildError(f"{package} is no valid DFX platform package: {e}")
        self.info(f"Platform for {platform.part}, USERID {platform.userid}")
