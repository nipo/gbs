"""Quartus tasks of the partial reconfiguration flow

Quartus Prime Pro builds such designs as revisions of a project. The
base revision has the static design and a module in each partition: here
the platform, with its reference modules. Its static region, once
routed, is exported as a partition database (.qdb), which goes in the
platform package. An implementation revision, here a module build, takes
the static region from it, binds another entity to a partition, and
gives a partial bitstream (.rbf) for that partition.

The Secure Device Manager refuses a partial bitstream made for another
static design (ENABLE_PR_POF_ID, on by default).
"""

from __future__ import annotations
import hashlib
import json
import re
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

from ...build.task import BuildError, Resource, Task
from ...project.dfx import PACKAGE_MANIFEST, PLATFORM_TYPE
from .task import ProjectSetup, QuartusSubprocess

__all__ = ["ReconfigurableCell", "Platform", "PlatformProjectSetup", "StaticExport", "PlatformPackage",
           "PlatformUnpack", "ModuleProjectSetup", "PartialCheck", "base_assignments",
           "module_assignments", "hierarchy_path", "regions_parse"]

STATIC_QDB = "quartus-dfx-static-qdb"
REFERENCE_QDB = "quartus-dfx-reference-qdb"
MANIFEST = "quartus-dfx-manifest"
VERSION = "quartus-dfx-version"
RAW_PARTIAL = "quartus-dfx-partial-rbf"
INSTANCES = "quartus-dfx-instances"

PLATFORM_FORMAT = 1
PLATFORM_TOOL = "quartus"
PACKAGE_STATIC = "static.qdb"
PACKAGE_REFERENCE = "reference.qdb"
PACKAGE_DESCRIPTION = "description.yaml"

# Header of a partial bitstream (UG 683834, bitstream compatibility):
# word 0x97566593, and the letters PR at 0xc
PARTIAL_MAGIC = bytes.fromhex("93655697")
PARTIAL_MARK = b"PR"

_REGION = re.compile(r"X(\d+)_Y(\d+):X(\d+)_Y(\d+)")


def hierarchy_path(instance: str) -> str:
    """Instance path, given with slashes, as Quartus writes it"""
    return instance.replace("/", "|")


def regions_parse(partition: str, ranges) -> list[tuple[int, int, int, int]]:
    """Rectangles of the region of a partition

    Raises:
        BuildError: If a range is not made of chip planner coordinates,
            or its corners are not in order
    """
    rectangles = []
    for item in ranges:
        match = _REGION.fullmatch(item)
        if match is None:
            raise BuildError(f"DFX partition '{partition}': region {item!r} is no Quartus "
                             f"region, expected coordinates such as X10_Y20:X59_Y79")
        x0, y0, x1, y1 = map(int, match.groups())
        if x1 < x0 or y1 < y0:
            raise BuildError(f"DFX partition '{partition}': region {item!r}: the first corner "
                             f"must be the lower left one")
        rectangles.append((x0, y0, x1, y1))
    return rectangles


def _rectangles(rectangles) -> str:
    return "; ".join(f"X{x0} Y{y0} X{x1} Y{y1}" for x0, y0, x1, y1 in rectangles)


@dataclass(frozen=True)
class ReconfigurableCell:
    """Instance of the static design modules are swapped in"""
    name: str
    instance: str
    region: tuple[str, ...] = ()
    # Entity of the instance, when a plugin generating it said so
    entity: str = ""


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
    def topcell(self) -> str:
        return self.data["topcell"]

    @property
    def quartus(self) -> str:
        return self.data["quartus"]

    @property
    def partitions(self) -> dict[str, dict]:
        return self.data["partitions"]

    def constraints(self, partition: str) -> list[str]:
        """Timing constraints a module build in a partition needs

        Those of the static design, and of the reference modules which
        stay in the other partitions.
        """
        return self.data["constraints"] + [
            c for name, data in self.partitions.items() if name != partition
            for c in data["constraints"]]


def _partition_assignments(name: str, instance: str) -> list[str]:
    path = hierarchy_path(instance)
    return [
        f'set_instance_assignment -name PARTITION {name} -to "{path}"',
        f'set_instance_assignment -name PARTIAL_RECONFIGURATION_PARTITION ON -to "{path}"',
    ]


def base_assignments(cells: list[ReconfigurableCell]) -> list[str]:
    """Assignments of the base revision: partitions and their floorplan"""
    lines = ["set_global_assignment -name REVISION_TYPE PR_BASE"]
    for cell in cells:
        path = hierarchy_path(cell.instance)
        place = regions_parse(cell.name, cell.region)
        # The routing region must exceed the placement one on each side
        route = [(max(x0 - 1, 0), max(y0 - 1, 0), x1 + 1, y1 + 1) for x0, y0, x1, y1 in place]
        lines += _partition_assignments(cell.name, cell.instance)
        lines += [
            f'set_instance_assignment -name PLACE_REGION "{_rectangles(place)}" -to "{path}"',
            f'set_instance_assignment -name RESERVE_PLACE_REGION ON -to "{path}"',
            f'set_instance_assignment -name CORE_ONLY_PLACE_REGION ON -to "{path}"',
            f'set_instance_assignment -name ROUTE_REGION "{_rectangles(route)}" -to "{path}"',
            f'set_instance_assignment -name REGION_NAME {cell.name} -to "{path}"',
        ]
    return lines


def module_assignments(platform: Platform, partition: str, entity: str,
                       static: Path, references: dict[str, Path]) -> list[str]:
    """Assignments of an implementation revision

    Args:
        platform: The platform
        partition: Partition the module is for
        entity: Entity to put there
        static: Database of the static region
        references: Databases of the reference modules, which stay in
            the other partitions
    """
    lines = [
        "set_global_assignment -name REVISION_TYPE PR_IMPL",
        f'set_instance_assignment -name QDB_FILE_PARTITION "{static}" -to |',
    ]
    for name, data in platform.partitions.items():
        path = hierarchy_path(data["instance"])
        lines += _partition_assignments(name, data["instance"])
        if name == partition:
            lines.append(
                f'set_instance_assignment -name ENTITY_REBINDING {entity} -to "{path}"')
        else:
            lines.append(f'set_instance_assignment -name QDB_FILE_PARTITION '
                         f'"{references[name]}" -to "{path}"')
    return lines


def version_of(text: str) -> str:
    """Version in the output of `quartus_sh --version`"""
    match = re.search(r"Version\s+(\S+)", text)
    if match is None:
        raise BuildError("cannot tell the version of Quartus")
    return match.group(1)


def _tagged(resources, file_type: str, partition: str | None = None) -> Path:
    resource, = [r for r in resources
                 if getattr(r, "file_type", None) == file_type
                 and (partition is None or r.metadata.get("dfx_partition") == partition)]
    return resource.path


# Instances of each entity of a synthesized design, one line per entity
_LOCATE = """\
load_package design
project_open {revision} -revision {revision}
design::load_design -snapshot synthesized
set out [open {{{result}}} w]
foreach entity {{{entities}}} {{
    puts $out [join [design::get_instances -entity $entity] "\\t"]
}}
close $out
project_close
"""


class _QuartusCommand(Task):
    """Task running Quartus executables of its choice"""

    async def command_run(self, executable: str, *args: str) -> list[str]:
        from ...utils import resolve_tool_exe
        process = QuartusSubprocess(
            argv=[str(resolve_tool_exe(self.dispatcher._get_quartus_bin() / executable)), *args],
            cwd=self.dispatcher.context.output_path,
            env=self.dispatcher.tool_env or None,
        )
        lines = []
        async for message in process:
            lines.append(message.message)
            await self.add_message_obj(message)
        if process.returncode != 0:
            raise process.failure(
                tool=executable,
                message=f"{executable} failed with return code {process.returncode}")
        return lines


class PlatformProjectSetup(ProjectSetup, _QuartusCommand):
    """Project of the base revision

    Partitions are assigned to instances. For those the project does not
    tell the instance of, the design is synthesized a first time, in a
    revision of its own, to find that of the entity.
    """

    REVISION = "locate"

    def __init__(self, *args, cells: list[ReconfigurableCell], **kwargs):
        super().__init__(*args, **kwargs)
        self.cells = cells

    async def _locate(self, entities: list[str]) -> list[str]:
        directory = self.dispatcher.context.output_path.absolute()
        project_name, self.project_name = self.project_name, self.REVISION
        try:
            await super().work()
        finally:
            self.project_name = project_name
        result = directory / "locate.txt"
        result.unlink(missing_ok=True)
        script = directory / "locate.tcl"
        script.write_text(_LOCATE.format(revision=self.REVISION, result=result,
                                         entities=" ".join(entities)))
        await self.command_run("quartus_syn", self.REVISION)
        await self.command_run("quartus_cdb", "-t", str(script))
        found = [line.split("\t") if line else [] for line in result.read_text().split("\n")]
        instances = []
        for entity, candidates in zip(entities, found):
            if len(candidates) != 1:
                raise BuildError(
                    f"entity {entity} has {len(candidates)} instances in the static design"
                    + (f" ({', '.join(candidates)})" if candidates else "")
                    + ": give the 'instance' of its DFX partition")
            instances.append(candidates[0].replace("|", "/"))
        return instances

    async def work(self) -> None:
        missing = [c for c in self.cells if not c.instance]
        if missing:
            instances = dict(zip((c.name for c in missing),
                                 await self._locate([c.entity for c in missing])))
            self.cells = [replace(c, instance=instances.get(c.name, c.instance))
                          for c in self.cells]
            for name, instance in instances.items():
                self.info(f"Partition {name} is {instance}")
        path = _tagged(self.outputs, INSTANCES)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({c.name: c.instance for c in self.cells}, indent=2) + "\n")
        self.assignments = base_assignments(self.cells)
        await super().work()


class StaticExport(_QuartusCommand):
    """Export the routed static region, and the reference modules

    A module build needs something in the partitions it does not fill:
    the reference modules.
    """

    def __init__(self, dispatcher, project_name: str, inputs: list, outputs: list):
        super().__init__(dispatcher, "dfx_static_export", inputs=inputs, outputs=outputs,
                         description="Export the static region")
        self.project_name = project_name

    async def work(self) -> None:
        for output in self.outputs:
            output.path.parent.mkdir(parents=True, exist_ok=True)
        version = version_of("\n".join(await self.command_run("quartus_sh", "--version")))
        _tagged(self.outputs, VERSION).write_text(version + "\n")
        blocks = [("root_partition", _tagged(self.outputs, STATIC_QDB))]
        blocks += [(r.metadata["dfx_partition"], r.path)
                   for r in self.outputs_of_type(REFERENCE_QDB)]
        for block, path in blocks:
            # The timing constraints of entities go along with the region
            await self.command_run(
                "quartus_cdb", self.project_name, "-c", self.project_name,
                "--export_block", block, "--snapshot", "final",
                "--include_sdc_entity_in_partition", "--file", str(path.absolute()))
            if not path.exists():
                raise BuildError(f"quartus_cdb did not export {block} to {path}")


class PlatformPackage(Task):
    """Pack what module builds need of a platform"""

    def __init__(self, dispatcher, part: str, topcell: str, cells: list[ReconfigurableCell],
                 descriptions: dict, inputs: list, outputs: list):
        super().__init__(dispatcher, "dfx_platform_package", inputs=inputs, outputs=outputs,
                         description="Package the DFX platform")
        self.part = part
        self.topcell = topcell
        self.cells = cells
        self.descriptions = descriptions
        self.constraints: list[tuple[str | None, Resource]] = []
        for resource in descriptions.values():
            self.add_input(resource, consume=False)

    def constraints_add(self, resource: Resource, partition: str | None = None) -> None:
        """Pack timing constraints, of the static design or of a reference module

        Sources are hooked up in several rounds: what a round already
        gave is left as it is.
        """
        if any(r.path == resource.path and (partition is None or owner in (None, partition))
               for owner, r in self.constraints):
            return
        self.constraints.append((partition, resource))
        self.add_input(resource, consume=False)

    def _constraints_members(self) -> list[tuple[str | None, str, Path]]:
        """Partition, name in the package and path of each file, in order"""
        return [(partition, f"constraints/{index}_{resource.path.name}", resource.path)
                for index, (partition, resource) in enumerate(self.constraints)]

    async def work(self) -> None:
        static = _tagged(self.inputs, STATIC_QDB)
        instances = json.loads(_tagged(self.inputs, INSTANCES).read_text())
        with open(static, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        # A module build reads them again: a database only holds the
        # constraints bound to an entity, not the clocks of the top
        constraints = self._constraints_members()

        def of(partition: str | None) -> list[str]:
            return [member for owner, member, _ in constraints if owner == partition]

        manifest = {
            "format": PLATFORM_FORMAT,
            "tool": PLATFORM_TOOL,
            "part": self.part,
            "topcell": self.topcell,
            "quartus": _tagged(self.inputs, VERSION).read_text().strip(),
            "static": digest,
            "constraints": of(None),
            "partitions": {
                c.name: {"instance": instances[c.name], "region": list(c.region),
                         "entity": c.entity, "constraints": of(c.name)}
                for c in self.cells},
        }
        for output in self.outputs:
            output.path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(output.path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(PACKAGE_MANIFEST, json.dumps(manifest, indent=2) + "\n")
                zf.write(static, PACKAGE_STATIC)
                for _, member, path in constraints:
                    zf.write(path, member)
                for cell in self.cells:
                    zf.write(_tagged(self.inputs, REFERENCE_QDB, cell.name),
                             f"{cell.name}/{PACKAGE_REFERENCE}")
                for name, resource in self.descriptions.items():
                    zf.write(resource.path, f"{name}/{PACKAGE_DESCRIPTION}")
        self.info(f"Packaged DFX platform, static region {digest[:8]}")


class PlatformUnpack(_QuartusCommand):
    """Extract a platform package, checking it fits the module build

    The databases of the reference modules go next to that of the static
    region, as <partition>.qdb: which there are is only known here.
    """

    def __init__(self, dispatcher, part: str, partition: str, inputs: list, outputs: list):
        super().__init__(dispatcher, "dfx_platform_unpack", inputs=inputs, outputs=outputs,
                         description="Unpack the DFX platform")
        self.part = part
        self.partition = partition

    def _check(self, package: Path, data: dict) -> None:
        if data.get("tool") != PLATFORM_TOOL:
            raise BuildError(f"{package}: this platform was not built with Quartus")
        if data.get("format") != PLATFORM_FORMAT:
            raise BuildError(f"{package}: platform package format {data.get('format')}, this "
                             f"gbs reads format {PLATFORM_FORMAT}: build the platform again")
        if data["part"].lower() != self.part.lower():
            raise BuildError(f"{package}: the platform is for part {data['part']}, "
                             f"this output group targets {self.part}")
        if self.partition not in data["partitions"]:
            raise BuildError(f"{package}: the platform has no partition '{self.partition}', "
                             f"only {', '.join(data['partitions'])}")

    async def work(self) -> None:
        package = _tagged(self.inputs, PLATFORM_TYPE)
        static = _tagged(self.outputs, STATIC_QDB)
        try:
            with zipfile.ZipFile(package) as zf:
                content = zf.read(PACKAGE_MANIFEST)
                data = json.loads(content)
                self._check(package, data)
                static.parent.mkdir(parents=True, exist_ok=True)
                static.write_bytes(zf.read(PACKAGE_STATIC))
                for name in data["partitions"]:
                    (static.parent / f"{name}.qdb").write_bytes(
                        zf.read(f"{name}/{PACKAGE_REFERENCE}"))
                for member in Platform(data).constraints(self.partition):
                    zf.extract(member, static.parent)
                _tagged(self.outputs, MANIFEST).write_bytes(content)
        except (zipfile.BadZipFile, KeyError, ValueError) as e:
            raise BuildError(f"{package} is no valid DFX platform package: {e}")
        # Databases of a partition only load in the version that wrote them
        version = version_of("\n".join(await self.command_run("quartus_sh", "--version")))
        if version != data["quartus"]:
            raise BuildError(f"{package}: the platform was built with Quartus "
                             f"{data['quartus']}, this is {version}: use the same version, "
                             f"or build the platform again")
        self.info(f"Platform for {data['part']}, static region {data['static'][:8]}")


class ModuleProjectSetup(ProjectSetup):
    """Project of an implementation revision, from the platform manifest"""

    def __init__(self, *args, partition: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.partition = partition
        self.platform: Platform | None = None

    def topcell_get(self) -> str:
        return self.platform.topcell

    async def work(self) -> None:
        self.platform = Platform.load(_tagged(self.inputs, MANIFEST))
        static = _tagged(self.inputs, STATIC_QDB).absolute()
        # The top of a module group is the entity to put in the partition
        entity = (self.dispatcher.context.get_topcell()
                  or self.platform.partitions[self.partition].get("entity"))
        if not entity:
            raise BuildError(f"the platform does not tell the entity of partition "
                             f"'{self.partition}': give the one of the module as 'topcell'")
        self.assignments = module_assignments(
            self.platform, self.partition, entity, static,
            {name: static.parent / f"{name}.qdb" for name in self.platform.partitions})
        self.assignments += [
            f'set_global_assignment -name SDC_FILE "{static.parent / member}"'
            for member in self.platform.constraints(self.partition)]
        await super().work()


class PartialCheck(Task):
    """Take a partial bitstream from the assembler, checking it is one"""

    def __init__(self, dispatcher, partition: str, inputs: list, outputs: list):
        super().__init__(dispatcher, f"dfx_{partition}_partial", inputs=inputs, outputs=outputs,
                         description=f"Partial bitstream of {partition}")
        self.partition = partition

    async def work(self) -> None:
        source = _tagged(self.inputs, RAW_PARTIAL)
        content = source.read_bytes()
        if not content.startswith(PARTIAL_MAGIC) or content[12:14] != PARTIAL_MARK:
            raise BuildError(f"{source} is no partial bitstream: loading it would "
                             f"reconfigure the whole device")
        for output in self.outputs:
            output.path.parent.mkdir(parents=True, exist_ok=True)
            output.path.write_bytes(content)
