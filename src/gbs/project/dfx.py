"""Dynamic Function eXchange (partial reconfiguration) of an output group

A DFX design is built in two kinds of output groups, in the same project
or in different ones.

A platform group builds the static design. Its `dfx:` section names the
cells that can be reconfigured at run time, the region each one gets on
the device, and a reference module for each, which the static design is
implemented with:

    dfx:
      partitions:
        accelerator:
          instance: shell/accel
          region: ["SLICE_X38Y60:SLICE_X47Y119"]
          reference: mylib.rm_adder

The instance may be left out: the cell is then found in the static design
among the black boxes no other partition names, by the entity a plugin
generating it registered (BuildContext.dfx_cell_register()), or as the
only one.

What describes the partition itself rather than its use in a design,
the region for now, may be in a YAML file of its own, given as `file`,
so that it is tracked and shared as a source:

    dfx:
      partitions:
        accelerator:
          instance: shell/accel
          file: accelerator.dfx.yaml
          reference: mylib.rm_adder

Its output of type `dfx-platform` packages what is needed to build more
modules later, without the sources of the static design.

A module group builds one module for a partition of a platform. Its root
partition has the sources of the module and the platform package (type
`dfx-platform`), and its `dfx:` section names the partition:

    dfx:
      partition: accelerator

This module holds the model and its validation. Backends receive it as
a plain dictionary, like the target, since their configuration is
fingerprinted and may travel to another host.
"""

from __future__ import annotations
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

__all__ = ["DfxConfig", "DfxError", "DfxModule", "DfxPartition", "DfxPlatform",
           "PLATFORM_TYPE"]

# File type of a platform package
PLATFORM_TYPE = "dfx-platform"

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class DfxError(ValueError):
    """Invalid `dfx:` section"""


def _name_check(where: str, what: str, value: Any) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise DfxError(f"{where}: {what} {value!r}: names are letters, digits and "
                       f"underscores, starting with a letter")
    return value


@dataclass
class DfxPartition:
    """A reconfigurable cell of a platform

    Attributes:
        name: Partition name, used in reports, file names and outputs
        instance: Cell path below the topcell, as Vivado spells it, or
            empty to find it in the static design
        region: Device site or clock region ranges reserved for it
        reference: gbs partition (library.partition) of the module the
            static design is implemented with, or the name of a root
            partition of the project
        constraints: Extra XDC files for the synthesis of the reference
        file: Partition description file the region was read from
    """
    name: str
    instance: str
    region: list[str]
    reference: str
    constraints: list[Path] = field(default_factory=list)
    file: Optional[Path] = None

    _INSTANCE = re.compile(r"[^\s{}\\\"$;]+")
    _SITE = r"[A-Z][A-Z0-9_]*_X\d+Y\d+"
    _RANGE = re.compile(rf"{_SITE}(:{_SITE})?")
    # library.partition, or the name of a root partition of the project
    _SOURCE = re.compile(r"[^\s.]+(\.[^\s.]+)?")
    _KEYS = {"instance", "region", "reference", "constraints", "file"}
    # Keys a partition description file may have. gbs reads the region;
    # the interface is left to plugins, which may generate the units
    # around the partition from it.
    _FILE_KEYS = {"region", "interface"}

    @classmethod
    def _file_read(cls, where: str, data: dict, base_path: Path) -> tuple[dict, Optional[Path]]:
        """Merge the keys of the description file of a partition"""
        name = data.get("file")
        if name is None:
            return data, None
        if not isinstance(name, str):
            raise DfxError(f"{where}: 'file' must be the path of a YAML file")
        path = (base_path / name).resolve()
        try:
            import yaml
            content = yaml.safe_load(path.read_text())
        except OSError as e:
            raise DfxError(f"{where}: cannot read {path}: {e.strerror}")
        except yaml.YAMLError as e:
            raise DfxError(f"{where}: {path} is not valid YAML: {e}")
        if not isinstance(content, dict):
            raise DfxError(f"{where}: {path} must be a mapping")
        unknown = set(content) - cls._FILE_KEYS
        if unknown:
            raise DfxError(f"{where}: {path}: unknown keys: "
                           f"{', '.join(sorted(map(str, unknown)))}")
        both = set(content) & set(data)
        if both:
            raise DfxError(f"{where}: {', '.join(sorted(both))} given both in the project "
                           f"and in {path}")
        merged = {k: v for k, v in data.items() if k != "file"}
        merged.update({k: v for k, v in content.items() if k != "interface"})
        return merged, path

    @classmethod
    def parse(cls, name: Any, data: Any, base_path: Path) -> "DfxPartition":
        """Parse and validate one entry of `partitions:`

        Args:
            name: Key of the entry
            data: Its value
            base_path: Directory relative paths start from

        Raises:
            DfxError: If the entry is invalid
        """
        _name_check("partitions", "partition name", name)
        where = f"partition '{name}'"
        if not isinstance(data, dict):
            raise DfxError(f"{where}: must be a mapping")
        if "modules" in data:
            raise DfxError(f"{where}: 'modules' is gone: name one 'reference' module, "
                           f"and build the others in output groups of their own")
        unknown = set(data) - cls._KEYS
        if unknown:
            raise DfxError(f"{where}: unknown keys: {', '.join(sorted(map(str, unknown)))}")
        data, file = cls._file_read(where, data, base_path)
        for key in ("region", "reference"):
            if not data.get(key):
                raise DfxError(f"{where}: missing '{key}'")

        instance = data.get("instance", "")
        if instance != "" and (not isinstance(instance, str)
                               or not cls._INSTANCE.fullmatch(instance)):
            raise DfxError(f"{where}: 'instance' must be a cell path below the topcell, "
                           f"such as shell/accel")

        region = data["region"]
        if isinstance(region, str):
            region = [region]
        if not isinstance(region, list):
            raise DfxError(f"{where}: 'region' must be a list of ranges")
        for item in region:
            if not isinstance(item, str) or not cls._RANGE.fullmatch(item):
                raise DfxError(f"{where}: invalid region {item!r}, expected a range "
                               f"such as SLICE_X38Y60:SLICE_X47Y119")

        reference = data["reference"]
        if not isinstance(reference, str) or not cls._SOURCE.fullmatch(reference):
            raise DfxError(f"{where}: 'reference' must name a gbs partition as "
                           f"library.partition, or a root partition of the project")

        constraints = data.get("constraints") or []
        if isinstance(constraints, str):
            constraints = [constraints]
        if not isinstance(constraints, list) or not all(isinstance(c, str) for c in constraints):
            raise DfxError(f"{where}: 'constraints' must be a list of files")

        return cls(
            name=name,
            instance=instance,
            region=list(region),
            reference=reference,
            constraints=[(base_path / c).resolve() for c in constraints],
            file=file,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance,
            "region": list(self.region),
            "reference": self.reference,
            "constraints": [str(c) for c in self.constraints],
            **({"file": str(self.file)} if self.file is not None else {}),
        }


class DfxConfig:
    """The `dfx:` section of an output group: a platform or a module"""

    @staticmethod
    def parse(data: Any, base_path: Path) -> "DfxPlatform | DfxModule":
        """Parse and validate a `dfx:` section

        Raises:
            DfxError: If the section is invalid
        """
        if not isinstance(data, dict):
            raise DfxError("must be a mapping")
        if "partitions" in data and "partition" in data:
            raise DfxError("'partitions' describes a platform, 'partition' names the "
                           "partition a module is for: not both")
        if "partitions" in data:
            return DfxPlatform.parse(data, base_path)
        if "partition" in data:
            return DfxModule.parse(data)
        raise DfxError("expected 'partitions' (for a platform) or 'partition' "
                       "(for a module)")

    def output_check(self, file_type: str, partition: Any) -> None:
        """Validate the `dfx_partition:` key of an output of the group

        Raises:
            DfxError: If the key is missing, misplaced or unknown, or the
                type has a transform suffix
        """
        raise NotImplementedError

    def to_dict(self) -> dict[str, Any]:
        """Plain form handed to backends"""
        raise NotImplementedError

    @staticmethod
    def _suffix_check(file_type: str) -> None:
        if "+" in file_type:
            raise DfxError(f"output '{file_type}': transform suffixes are not supported "
                           f"in DFX output groups")


@dataclass
class DfxPlatform(DfxConfig):
    """`dfx:` section of a platform group"""
    partitions: list[DfxPartition]

    @classmethod
    def parse(cls, data: dict, base_path: Path) -> "DfxPlatform":
        unknown = set(data) - {"partitions"}
        if unknown:
            raise DfxError(f"unknown keys: {', '.join(sorted(map(str, unknown)))}")
        partitions = data["partitions"]
        if not isinstance(partitions, dict) or not partitions:
            raise DfxError("'partitions' must be a non-empty mapping")
        result = cls([DfxPartition.parse(name, p, base_path)
                      for name, p in partitions.items()])
        instances = [p.instance for p in result.partitions if p.instance]
        if len(set(instances)) != len(instances):
            raise DfxError("partitions must have distinct instances")
        return result

    def definition_files(self) -> list[Path]:
        """Partition description files, which the build depends on"""
        return [p.file for p in self.partitions if p.file is not None]

    def partition_get(self, name: Optional[str]) -> DfxPartition:
        """Partition of a name, the only one for None"""
        if name is None and len(self.partitions) == 1:
            return self.partitions[0]
        for partition in self.partitions:
            if partition.name == name:
                return partition
        raise KeyError(name)

    def output_check(self, file_type: str, partition: Any) -> None:
        self._suffix_check(file_type)
        known = ", ".join(p.name for p in self.partitions)
        if file_type == "partial-bitstream":
            if partition is None and len(self.partitions) > 1:
                raise DfxError(f"output '{file_type}' must tell which 'dfx_partition' "
                               f"it is for ({known})")
            if partition is not None and partition not in [p.name for p in self.partitions]:
                raise DfxError(f"output '{file_type}': unknown dfx_partition "
                               f"{partition!r}, expected one of {known}")
        elif partition is not None:
            raise DfxError(f"output '{file_type}': only partial bitstreams belong to "
                           f"a partition")

    def to_dict(self) -> dict[str, Any]:
        return {"platform": {"partitions": {p.name: p.to_dict() for p in self.partitions}}}


@dataclass
class DfxModule(DfxConfig):
    """`dfx:` section of a module group

    Attributes:
        partition: Partition of the platform the module is for
    """
    partition: str

    @classmethod
    def parse(cls, data: dict) -> "DfxModule":
        unknown = set(data) - {"partition"}
        if unknown:
            raise DfxError(f"unknown keys: {', '.join(sorted(map(str, unknown)))}")
        return cls(_name_check("module", "partition", data["partition"]))

    def output_check(self, file_type: str, partition: Any) -> None:
        self._suffix_check(file_type)
        if partition is not None:
            raise DfxError(f"output '{file_type}': the outputs of a module group are all "
                           f"for partition '{self.partition}', drop 'dfx_partition'")

    def to_dict(self) -> dict[str, Any]:
        return {"module": {"partition": self.partition}}
