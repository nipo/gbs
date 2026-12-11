"""Tests for sources declared ancillary: their types do not drive planning."""

from pathlib import Path

import pytest

from gbs.planner.planner import BuildPlanner
from gbs.project.model import OutputFile, OutputGroup
from gbs.project.partition import parse_partition_template
from gbs.repository.loader import load_repository

from .test_planner_search import FakeBackend, FakePass

PARTITION = """\
sources:
  - file_type: vhdl
    files: [core.vhd]
groups:
  toolchain:
    - condition: tool = "quartus"
      sources:
        - file_type: quartus-sdc
          ancillary: true
          files: [core.sdc]
"""


def write_repository(root: Path, partition: str = PARTITION) -> Path:
    lib = root / "lib"
    lib.mkdir(parents=True)
    (root / "repo.gbs.yaml").write_text(
        "name: repo\nlibraries:\n  - path: lib\n")
    (lib / "library.gbs.yaml").write_text(
        "name: lib\npartitions:\n  - core.gbs.yaml\n")
    (lib / "core.gbs.yaml").write_text(partition)
    return root / "repo.gbs.yaml"


def test_repository_leaves_ancillary_types_out(tmp_path):
    repository = load_repository(write_repository(tmp_path))

    assert repository.file_types() == {"vhdl"}


def test_repository_keeps_types_also_declared_regular(tmp_path):
    partition = PARTITION + """\
  always:
    - condition: default
      sources:
        - file_type: quartus-sdc
          files: [other.sdc]
"""
    repository = load_repository(write_repository(tmp_path, partition))

    assert repository.file_types() == {"vhdl", "quartus-sdc"}


def test_enumeration_keeps_ancillary_sources(tmp_path):
    repository = load_repository(write_repository(tmp_path))

    partition = repository.partition_lookup("lib.core", {"tool": "quartus"})

    sdc, = [s for s in partition.sources if s.file_type == "quartus-sdc"]
    assert sdc.ancillary
    assert not any(s.ancillary for s in partition.sources if s.file_type == "vhdl")


def test_repository_rejects_non_boolean(tmp_path, caplog):
    partition = PARTITION.replace("ancillary: true", "ancillary: maybe")
    repository = load_repository(write_repository(tmp_path, partition))

    assert repository.partition_lookup("lib.core", {}) is None
    assert "'ancillary' must be a boolean" in caplog.text


def test_root_template_leaves_ancillary_types_out(tmp_path):
    template = parse_partition_template({
        "sources": [
            {"file_type": "vhdl", "files": ["top.vhd"]},
            {"file_type": "xilinx-xdc", "ancillary": True, "files": ["top.xdc"]},
        ],
    }, tmp_path)

    assert template.get_all_file_types() == {"vhdl"}


async def test_planning_ignores_ancillary_types(tmp_path):
    repository = load_repository(write_repository(tmp_path))
    planner = BuildPlanner(
        [repository],
        [FakeBackend([FakePass.make("synth", {"vhdl"}, {"bitstream"})])],
    )
    og = OutputGroup(
        name="og",
        topcell="top",
        filter_vars={},
        backend_config={},
        outputs=[OutputFile(type="bitstream", path=Path("top.bit"))],
    )

    assert [p.name for p in (await planner.plan(og)).passes] == ["synth"]
