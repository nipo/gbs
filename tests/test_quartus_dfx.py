"""Tests for the partial reconfiguration flow of the Quartus backend

Projects are built for real, with executables standing for Quartus: they
write the files the flow reads, and log how they were called. They tell
nothing of what Quartus accepts.
"""

import json
import zipfile
from pathlib import Path

import pytest

from gbs.build.context import BuildContext
from gbs.build.task import BuildError
from gbs.builtin.quartus import dfx_task
from gbs.builtin.quartus.backend import QuartusBackend
from gbs.builtin.quartus.dfx_task import ReconfigurableCell, regions_parse, version_of
from gbs.config.model import GBSConfig, ToolConfig
from gbs.planner.planner import PlanningError
from gbs.project import Project

PART = "A5EB013BB23BE4SCS"

PROJECT = """
name: demo
repositories:
  - {path: lib/repository.gbs.yaml, loader: yaml}
root:
  - name: top
    deps: [demo.shell]
    sources:
      - {file_type: vhdl, files: [top.vhd]}
      - {file_type: quartus-pin-assignment, files: [pins.tcl]}
      - {file_type: quartus-sdc, files: [clocks.sdc]}
    dfx:
      partitions:
        slot:
          instance: shell/slot
          region: X10_Y20:X59_Y79
          reference: demo.rm_zeta
          constraints: [zeta.sdc]
        other:
          instance: shell/other
          region: ["X70_Y20:X89_Y39", "X70_Y40:X79_Y49"]
          reference: demo.rm_beta
          constraints: [beta.sdc]
  - name: alpha
    deps: [demo.rm_alpha]
    sources:
      - {file_type: dfx-platform, files: [build/platform.zip]}
    dfx: {partition: slot}
output:
  - name: platform
    partition: top
    topcell: top
    target: {part: A5EB013BB23BE4SCS}
    outputs:
      - {type: dfx-platform, path: build/platform.zip}
      - {type: bitstream, path: full.sof}
      - {type: partial-bitstream, dfx_partition: slot, path: zeta.rbf}
      - {type: partial-bitstream, dfx_partition: other, path: beta.rbf}
  - name: alpha
    partition: alpha
    topcell: alpha_entity
    outputs:
      - {type: partial-bitstream, path: alpha.rbf}
"""

FILES = {
    "lib/repository.gbs.yaml": "name: demo\nlibraries:\n  - path: .\n",
    "lib/library.gbs.yaml":
        "name: demo\npartitions: [shell, rm_zeta, rm_beta, rm_alpha, rm_bad]\n",
    "lib/shell.gbs.yaml": "sources:\n  - {file_type: vhdl, files: [shell.vhd]}\n",
    "lib/rm_zeta.gbs.yaml": "sources:\n  - {file_type: vhdl, files: [zeta.vhd]}\n",
    "lib/rm_beta.gbs.yaml": "sources:\n  - {file_type: vhdl, files: [beta.vhd]}\n",
    "lib/rm_alpha.gbs.yaml": "sources:\n  - {file_type: vhdl, files: [alpha.vhd]}\n",
    "lib/rm_bad.gbs.yaml":
        "sources:\n  - {file_type: quartus-pin-assignment, files: [bad.tcl]}\n",
    "top.vhd": "", "pins.tcl": "# pins\n", "clocks.sdc": "", "zeta.sdc": "", "beta.sdc": "",
    "lib/shell.vhd": "", "lib/zeta.vhd": "", "lib/beta.vhd": "", "lib/alpha.vhd": "",
    "lib/bad.tcl": "",
}

# One script stands for every executable, told apart by its name
FAKE = r"""#!/usr/bin/env python3
import os, pathlib, re, struct, sys
tool = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
root = pathlib.Path(sys.argv[0]).resolve().parents[2]
with open(root / "calls.log", "a") as f:
    f.write(" ".join([tool, *args]) + "\n")
if tool == "quartus_sh":
    print("Quartus Prime Shell")
    print("Version 25.3.1 Build 100 @EDITION@")
    sys.exit()
out = pathlib.Path("output_files")
out.mkdir(exist_ok=True)
def put(*names):
    for n in names:
        (out / f"project.{n}").write_text(n)
if tool == "quartus_syn": put("syn.rpt", "syn.summary")
if tool == "quartus_fit": put("fit.rpt", "fit.summary", "pin")
if tool == "quartus_sta": put("sta.rpt", "sta.summary")
if tool == "quartus_cdb" and args[0] == "-t":
    script = pathlib.Path(args[1]).read_text()
    entities = re.search(r"foreach entity {(.*)}", script).group(1).split()
    found = @INSTANCES@
    pathlib.Path(re.search(r"open {(.*)} w", script).group(1)).write_text(
        "".join("\t".join(found.get(e, [])) + "\n" for e in entities))
elif tool == "quartus_cdb":
    pathlib.Path(args[args.index("--file") + 1]).write_text(args[args.index("--export_block") + 1])
if tool == "quartus_asm":
    put("sof", "asm.rpt", "flow.rpt")
    qsf = pathlib.Path("project.qsf").read_text()
    for name in re.findall(r"-name PARTITION (\S+)", qsf):
        # As Quartus 26.3 writes it
        header = struct.pack("<3I4s", @MAGIC@, 0, 0x73000, b"PR")
        (out / f"project.{name}.rbf").write_bytes(header)
"""


def project_make(tmp_path, edit=lambda s: s, magic="0x97566593", edition="Pro Edition",
                 instances=()):
    for name, content in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    bin_dir = tmp_path / "quartus_install" / "quartus" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("sh", "syn", "map", "fit", "sta", "asm", "cdb"):
        path = bin_dir / f"quartus_{tool}"
        path.write_text(FAKE.replace("@MAGIC@", magic).replace("@EDITION@", edition)
                        .replace("@INSTANCES@", repr(dict(instances))))
        path.chmod(0o755)
    (tmp_path / "project.gbs.yaml").write_text(edit(PROJECT))
    config = GBSConfig(tools=[
        ToolConfig("quartus", config={"path": str(tmp_path / "quartus_install")})])
    project = Project.load_from_file(tmp_path / "project.gbs.yaml", gbs_config=config)
    project.set_base_output_path(tmp_path / "gbs-build")
    return project


async def build(tmp_path, *groups, **kwargs):
    await project_make(tmp_path, **kwargs).build(list(groups))


def qsf(tmp_path, group):
    return (tmp_path / "gbs-build" / group / "project.qsf").read_text()


def test_backend_contributes_one_flow():
    config = {"target": {"part": PART}}
    types = {"bitstream", "partial-bitstream"}

    flat = QuartusBackend().contribute_passes(config, types)
    dfx = QuartusBackend().contribute_passes(
        {**config, "dfx": {"module": {"partition": "slot"}}}, types)

    assert [p.name for p in flat] == ["quartus-synthesize"]
    assert [p.name for p in dfx] == ["quartus-dfx"]


def test_regions_parse():
    assert regions_parse("p", ["X1_Y2:X3_Y4", "X5_Y6:X7_Y8"]) == [(1, 2, 3, 4), (5, 6, 7, 8)]


@pytest.mark.parametrize("region, message", [
    ("SLICE_X0Y0:SLICE_X1Y1", "is no Quartus region"),
    ("X9_Y2:X3_Y4", "lower left"),
    ("X1_Y9:X3_Y4", "lower left"),
])
def test_regions_errors(region, message):
    with pytest.raises(BuildError, match=message):
        regions_parse("p", [region])


def test_routing_region_exceeds_placement_and_stays_on_the_device():
    text = "\n".join(dfx_task.base_assignments(
        [ReconfigurableCell("slot", "a/b", ("X0_Y5:X9_Y9",))]))

    assert 'PLACE_REGION "X0 Y5 X9 Y9" -to "a|b"' in text
    assert 'ROUTE_REGION "X0 Y4 X10 Y10" -to "a|b"' in text


def test_version_of():
    assert version_of("Quartus\nVersion 25.3.1 Build 100 Pro Edition") == "25.3.1"
    with pytest.raises(BuildError):
        version_of("nothing")


@pytest.mark.asyncio
async def test_platform_and_module(tmp_path):
    await build(tmp_path, "platform", "alpha")

    base = qsf(tmp_path, "platform")
    assert "REVISION_TYPE PR_BASE" in base
    assert 'PARTITION slot -to "shell|slot"' in base
    assert 'PLACE_REGION "X70 Y20 X89 Y39; X70 Y40 X79 Y49" -to "shell|other"' in base
    for source in ("top.vhd", "shell.vhd", "zeta.vhd", "beta.vhd", "# pins"):
        assert source in base
    assert "alpha.vhd" not in base

    with zipfile.ZipFile(tmp_path / "build/platform.zip") as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert zf.read("static.qdb") == b"root_partition"
        assert zf.read("other/reference.qdb") == b"other"
    assert manifest["part"] == PART and manifest["quartus"] == "25.3.1"
    assert manifest["topcell"] == "top"
    assert manifest["partitions"]["slot"]["instance"] == "shell/slot"

    impl = qsf(tmp_path, "alpha")
    assert "REVISION_TYPE PR_IMPL" in impl
    assert "TOP_LEVEL_ENTITY top\n" in impl
    assert 'ENTITY_REBINDING alpha_entity -to "shell|slot"' in impl
    assert 'other.qdb" -to "shell|other"' in impl
    # What gives its clocks to the module, but nothing about the reference
    # module it replaces
    assert impl.count("SDC_FILE") == 2
    assert 'SDC_FILE "' + str(tmp_path / "gbs-build/alpha/platform/constraints") in impl
    assert "_clocks.sdc" in impl and "_beta.sdc" in impl
    assert (tmp_path / "gbs-build/alpha/platform/constraints/0_clocks.sdc").exists()
    assert "alpha.vhd" in impl and "shell.vhd" not in impl and "zeta.vhd" not in impl
    # The constraints of the static region come first
    assert impl.index("QDB_FILE_PARTITION") < impl.index("alpha.vhd")

    for name in ("full.sof", "zeta.rbf", "beta.rbf", "alpha.rbf"):
        assert (tmp_path / name).exists(), name
    calls = (tmp_path / "quartus_install/calls.log").read_text()
    assert "--export_block root_partition --snapshot final" in calls


@pytest.mark.asyncio
async def test_partial_must_be_one(tmp_path):
    with pytest.raises(BuildError) as error:
        await build(tmp_path, "platform", magic="0x12345678")

    assert "is no partial bitstream" in f"{error.value} {error.value.report}"
    assert not (tmp_path / "zeta.rbf").exists()


@pytest.mark.asyncio
async def test_needs_pro(tmp_path):
    with pytest.raises(Exception, match="Pro Edition"):
        await build(tmp_path, "platform", edition="Standard Edition")


@pytest.mark.asyncio
async def test_needs_instance_or_entity(tmp_path):
    with pytest.raises(Exception, match="needs its 'instance'"):
        await build(tmp_path, "platform",
                    edit=lambda s: s.replace("          instance: shell/slot\n", ""))


def slot_file(monkeypatch, tmp_path):
    """The slot partition described in a file, its entity told by a plugin"""
    description = tmp_path / "slot.yaml"
    description.write_text("region: X10_Y20:X59_Y79\n")
    create = BuildContext.__init__

    def register(self, *args, **kwargs):
        create(self, *args, **kwargs)
        self.dfx_cell_register(description, "slot_rm")

    monkeypatch.setattr(BuildContext, "__init__", register)
    return lambda s: s.replace("""          instance: shell/slot
          region: X10_Y20:X59_Y79
""", "          file: slot.yaml\n")


@pytest.mark.asyncio
async def test_instance_found_by_entity(tmp_path, monkeypatch):
    edit = slot_file(monkeypatch, tmp_path)
    await build(tmp_path, "platform", edit=edit, instances={"slot_rm": ["shell|x|rm"]})

    base = qsf(tmp_path, "platform")
    assert 'PARTITION slot -to "shell|x|rm"' in base
    assert 'PARTITION other -to "shell|other"' in base
    # The first synthesis has no partitions yet
    first = (tmp_path / "gbs-build/platform/locate.qsf").read_text()
    assert "zeta.vhd" in first and "PARTITION" not in first
    with zipfile.ZipFile(tmp_path / "build/platform.zip") as zf:
        partitions = json.loads(zf.read("manifest.json"))["partitions"]
    assert partitions["slot"]["instance"] == "shell/x/rm"
    assert partitions["slot"]["entity"] == "slot_rm"


@pytest.mark.asyncio
@pytest.mark.parametrize("found, message", [([], "has 0 instances"), (["a", "b"], "(a, b)")])
async def test_instance_must_be_unique(tmp_path, monkeypatch, found, message):
    edit = slot_file(monkeypatch, tmp_path)
    with pytest.raises(BuildError) as error:
        await build(tmp_path, "platform", edit=edit, instances={"slot_rm": found})

    assert message in f"{error.value} {error.value.report}"


@pytest.mark.asyncio
async def test_periphery_in_a_module(tmp_path):
    with pytest.raises(PlanningError, match="reference module of partition 'slot'"):
        await build(tmp_path, "platform",
                    edit=lambda s: s.replace("demo.rm_zeta", "demo.rm_bad"))


@pytest.mark.asyncio
async def test_module_needs_the_quartus_of_the_platform(tmp_path):
    await build(tmp_path, "platform")
    package = tmp_path / "build/platform.zip"
    with zipfile.ZipFile(package) as zf:
        members = {n: zf.read(n) for n in zf.namelist()}
    members["manifest.json"] = members["manifest.json"].replace(b"25.3.1", b"24.1")
    with zipfile.ZipFile(package, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)

    # The module alone, in a project which does not build the platform
    def edit(text):
        head, rest = text.split("  - name: platform\n")
        return head + rest[rest.index("  - name: alpha\n"):].replace(
            "    topcell: alpha_entity\n",
            "    topcell: alpha_entity\n    target: {part: %s}\n" % PART)

    with pytest.raises(BuildError) as error:
        await build(tmp_path, "alpha", edit=edit)

    assert "built with Quartus 24.1" in f"{error.value} {error.value.report}"
    assert not (tmp_path / "alpha.rbf").exists()


async def unpack(tmp_path, **changes):
    manifest = {"tool": "quartus", "format": 1, "part": PART, "static": "0" * 64,
                "partitions": {"slot": {}}}
    manifest.update(changes)
    package = tmp_path / "p.zip"
    with zipfile.ZipFile(package, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    task = dfx_task.PlatformUnpack.__new__(dfx_task.PlatformUnpack)
    task.part, task.partition = PART, "slot"
    task._check(package, manifest)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes, message", [
    ({"tool": None}, "not built with Quartus"),
    ({"format": 99}, "build the platform again"),
    ({"part": "A5ED065BB32AE6SR0"}, "this output group targets"),
    ({"partitions": {"else": {}}}, "no partition 'slot'"),
])
async def test_unpack_detects_mismatches(tmp_path, changes, message):
    with pytest.raises(BuildError, match=message):
        await unpack(tmp_path, **changes)
