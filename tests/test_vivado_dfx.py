"""Tests for the Dynamic Function eXchange flow of the Vivado backend

Projects are loaded, planned and dispatched for real. Tasks then run
with a session that records the TCL instead of talking to Vivado.
"""

import json
import zipfile
from pathlib import Path

import pytest

from gbs.build.task import BuildError
from gbs.builtin.vivado import dfx_task
from gbs.builtin.vivado.backend import VivadoBackend
from gbs.builtin.vivado.dfx_task import ports_compare, userid_of
from gbs.builtin.vivado.passes import VivadoSynthesizePass
from gbs.config.model import GBSConfig, ToolConfig
from gbs.planner.planner import PlanningError
from gbs.project import Project
from gbs.project.dfx import DfxConfig, DfxError, DfxModule, DfxPlatform
from gbs.repository.loader import LoadError, load_project
from gbs.ui.messages import MessageSeverity, ToolMessage
from gbs.builtin.vivado.vivado_tcl import Session

PART = "xczu2eg-sfvc784-1-i"

PROJECT = """
name: demo
repositories:
  - {path: lib/repository.gbs.yaml, loader: yaml}
root:
  - name: top
    deps: [%(deps)s]
    sources:
      - {file_type: vhdl, files: [top.vhd]}
      - {file_type: xilinx-xdc, files: [pins.xdc]}
    dfx:
      partitions:
        slot:
          instance: shell/slot
          region: ["SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11"]
          reference: demo.rm_zeta
          constraints: [extra.xdc]
        other:
          instance: shell/other
          region: SLICE_X20Y0:SLICE_X29Y59
          reference: demo.rm_beta
  - name: alpha
    deps: [demo.rm_alpha]
    sources:
      - {file_type: dfx-platform, files: [build/platform.zip]}
      - {file_type: xilinx-xdc, files: [alpha.xdc]}
    dfx:
      partition: slot
output:
  - name: platform
    partition: top
    topcell: top
    target: {part: %(part)s}
    outputs:
      - {type: dfx-platform, path: build/platform.zip}
      - {type: bitstream, path: full.bit}
      - {type: partial-bitstream, dfx_partition: slot, path: zeta_partial.bit}
      - {type: partial-bitstream, dfx_partition: other, path: beta_partial.bit}
      - {type: timing-summary, path: platform.yaml}
  - name: alpha
    partition: alpha
    outputs:
      - {type: partial-bitstream, path: alpha_partial.bit}
      - {type: timing-summary, path: alpha.yaml}
      - {type: pnr-report, path: alpha.html}
"""

FILES = {
    "lib/repository.gbs.yaml": "name: demo\nlibraries:\n  - path: .\n",
    "lib/library.gbs.yaml":
        "name: demo\npartitions: [common, shell, rm_zeta, rm_beta, rm_alpha, rm_bad]\n",
    "lib/common.gbs.yaml": "sources:\n  - {file_type: vhdl, files: [common.vhd]}\n",
    "lib/shell.gbs.yaml":
        "deps: [demo.common]\nsources:\n  - {file_type: vhdl, files: [shell.vhd]}\n",
    "lib/rm_zeta.gbs.yaml":
        "deps: [demo.common]\nsources:\n  - {file_type: vhdl, files: [zeta.vhd]}\n",
    "lib/rm_beta.gbs.yaml": "sources:\n  - {file_type: vhdl, files: [beta.vhd]}\n",
    "lib/rm_alpha.gbs.yaml":
        "deps: [demo.common]\nsources:\n  - {file_type: vhdl, files: [alpha.vhd]}\n",
    "lib/rm_bad.gbs.yaml": "sources:\n  - {file_type: xilinx-xci, files: [bad.xci]}\n",
    "top.vhd": "", "pins.xdc": "", "extra.xdc": "", "alpha.xdc": "",
    "lib/common.vhd": "", "lib/shell.vhd": "", "lib/zeta.vhd": "", "lib/beta.vhd": "",
    "lib/alpha.vhd": "", "lib/bad.xci": "",
    "vivado/bin/vivado": "",
}


class RecordingSession(Session):
    """Session recording commands, with an ERROR for those matching"""

    def __init__(self, failing=None, effects=None):
        super().__init__(argv=["vivado"])
        self.commands = []
        self.failing = failing
        self.effects = effects or {}
        self.closed = False

    async def interact(self, cmd):
        text = self._cmd_serialize(cmd)
        self.commands.append(text)
        for word, effect in self.effects.items():
            if text.startswith(word):
                effect(text)
        if self.failing and self.failing in text:
            yield ToolMessage(severity=MessageSeverity.ERROR,
                              message="something went wrong", identifier="X 1-1")

    async def close(self):
        self.closed = True


def project_make(tmp_path, deps="demo.shell", part=PART, edit=lambda s: s):
    for name, content in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    path = tmp_path / "project.gbs.yaml"
    path.write_text(edit(PROJECT % {"deps": deps, "part": part}))
    return path


async def dispatch(tmp_path, group="platform", **kwargs):
    config = GBSConfig(tools=[
        ToolConfig("vivado", config={"path": str(tmp_path / "vivado")})])
    project = Project.load_from_file(project_make(tmp_path, **kwargs), gbs_config=config)
    project.set_base_output_path(tmp_path / "gbs-build")
    async with project.hosts_open():
        realization, = [r async for r in project.realizations([group])]
    return realization


def tasks_of(realization):
    from gbs.build.task import Task
    return {t.name: t for t in realization.build_ctx.steps
            if isinstance(t, Task) and t.name.startswith("dfx_")}


def names(resources, file_type="vhdl"):
    return [r.path.name for r in resources if r.file_type == file_type]


def position(commands, text):
    """Index of the only command containing a text"""
    index, = [i for i, c in enumerate(commands) if text in c]
    return index


def dispatcher_of(realization):
    dispatcher, = [d for d in realization.build_ctx._dispatchers
                   if d.name.startswith("vivado-dfx")]
    return dispatcher


# --- Project file ------------------------------------------------------------

def partition(**changes):
    data = {"instance": "a/b", "region": ["SLICE_X0Y0:SLICE_X1Y1"],
            "reference": "lib.m"}
    data.update(changes)
    return {"partitions": {"slot": {k: v for k, v in data.items() if v is not None}}}


def test_parse_platform():
    dfx = DfxConfig.parse(partition(region="CLOCKREGION_X1Y1", constraints="c.xdc"),
                          Path("/base"))

    assert isinstance(dfx, DfxPlatform)
    slot, = dfx.partitions
    assert slot.region == ["CLOCKREGION_X1Y1"]
    assert slot.constraints == [Path("/base/c.xdc")]
    assert dfx.to_dict()["platform"]["partitions"]["slot"]["reference"] == "lib.m"


def test_parse_module():
    dfx = DfxConfig.parse({"partition": "slot"}, Path("/base"))

    assert dfx == DfxModule("slot")
    assert dfx.to_dict() == {"module": {"partition": "slot"}}


def test_parse_several_partitions_keeps_their_order():
    data = partition()
    data["partitions"]["other"] = dict(data["partitions"]["slot"], instance="a/c")

    dfx = DfxConfig.parse(data, Path("/base"))

    assert [p.name for p in dfx.partitions] == ["slot", "other"]


def test_parse_instance_left_out():
    dfx = DfxConfig.parse(partition(instance=None), Path("."))

    assert dfx.partitions[0].instance == ""


def test_parse_instances_left_out():
    data = partition(instance=None)
    data["partitions"]["b"] = dict(data["partitions"]["slot"])

    assert [p.instance for p in DfxConfig.parse(data, Path(".")).partitions] == ["", ""]


@pytest.mark.parametrize("data, message", [
    ([], "must be a mapping"),
    ({}, "expected 'partitions'"),
    ({"partitions": {}, "partition": "a"}, "not both"),
    ({"partitions": {}}, "non-empty mapping"),
    ({"partitions": {}, "x": 1}, "unknown keys: x"),
    ({"partition": "a", "x": 1}, "unknown keys: x"),
    ({"partition": "a b"}, "letters"),
    ({"partitions": {"a b": {}}}, "letters"),
    (partition(region=None), "missing 'region'"),
    (partition(reference=None), "missing 'reference'"),
    (partition(modules={"m": "lib.m"}), "'modules' is gone"),
    (partition(instance="a b"), "cell path"),
    (partition(instance="a];exit"), "cell path"),
    (partition(region=["everywhere"]), "invalid region 'everywhere'"),
    (partition(reference="a b"), "library.partition"),
    (partition(entity="x"), "unknown keys: entity"),
])
def test_parse_errors(data, message):
    with pytest.raises(DfxError, match=message):
        DfxConfig.parse(data, Path("/base"))


def test_parse_description_file(tmp_path):
    (tmp_path / "dfx").mkdir()
    (tmp_path / "dfx" / "slot.yaml").write_text("region: [SLICE_X0Y0:SLICE_X9Y59]\n")

    dfx = DfxConfig.parse(partition(region=None, file="dfx/slot.yaml"), tmp_path)

    slot, = dfx.partitions
    assert slot.region == ["SLICE_X0Y0:SLICE_X9Y59"]
    assert dfx.definition_files() == [tmp_path / "dfx" / "slot.yaml"]
    assert dfx.to_dict()["platform"]["partitions"]["slot"]["file"] == str(
        tmp_path / "dfx" / "slot.yaml")


@pytest.mark.parametrize("content, data, message", [
    (None, dict(region=None), "cannot read .*slot.yaml"),
    ("region: [a", dict(region=None), "not valid YAML"),
    ("- SLICE_X0Y0", dict(region=None), "must be a mapping"),
    ("region: [SLICE_X0Y0]\ninstance: x", dict(region=None), "unknown keys: instance"),
    ("region: [SLICE_X0Y0]", {}, "region given both in the project and in"),
    ("{}", dict(region=None), "missing 'region'"),
    ("region: [nowhere]", dict(region=None), "invalid region 'nowhere'"),
])
def test_description_file_errors(tmp_path, content, data, message):
    if content is not None:
        (tmp_path / "slot.yaml").write_text(content)

    with pytest.raises(DfxError, match=message):
        DfxConfig.parse(partition(file="slot.yaml", **data), tmp_path)


@pytest.mark.asyncio
async def test_description_file_is_a_build_definition(tmp_path):
    def edit(s):
        return s.replace(
            'region: ["SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11"]',
            "file: slot.dfx.yaml")
    (tmp_path / "slot.dfx.yaml").write_text(
        "region: [SLICE_X0Y0:SLICE_X9Y59, RAMB36_X0Y0:RAMB36_X0Y11]\n")

    realization = await dispatch(tmp_path, edit=edit)

    impl = tasks_of(realization)["dfx_platform_impl"]
    slot, other = impl.cells
    assert slot.region == ("SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11")
    definitions = [r.path for r in realization.build_ctx.filter_pending()
                   if r.file_type == "build-definition"]
    assert tmp_path / "slot.dfx.yaml" in definitions


def test_description_file_interface_is_left_to_plugins(tmp_path):
    (tmp_path / "slot.yaml").write_text(
        "region: [SLICE_X0Y0:SLICE_X9Y59]\ninterface: {anything: 1}\n")

    dfx = DfxConfig.parse(partition(region=None, file="slot.yaml"), tmp_path)

    assert "interface" not in dfx.to_dict()["platform"]["partitions"]["slot"]


def test_partitions_need_distinct_instances():
    data = partition()
    data["partitions"]["other"] = dict(data["partitions"]["slot"])

    with pytest.raises(DfxError, match="distinct instances"):
        DfxConfig.parse(data, Path("/base"))


@pytest.mark.parametrize("old, new, message", [
    ("dfx_partition: slot, path: zeta", "path: zeta", "must tell which 'dfx_partition'"),
    ("dfx_partition: slot, path: zeta", "dfx_partition: nope, path: zeta",
     "unknown dfx_partition 'nope', expected one of slot, other"),
    ("{type: bitstream, path: full.bit}",
     "{type: bitstream, dfx_partition: slot, path: full.bit}",
     "only partial bitstreams"),
    ("{type: partial-bitstream, path: alpha",
     "{type: partial-bitstream, dfx_partition: slot, path: alpha",
     "drop 'dfx_partition'"),
    ("{type: bitstream,", "{type: bitstream+gzip,", "transform suffixes"),
])
def test_output_errors(tmp_path, old, new, message):
    path = project_make(tmp_path, edit=lambda s: s.replace(old, new))

    with pytest.raises(LoadError, match=message):
        load_project(path)


def test_output_partition_without_dfx(tmp_path):
    def edit(s):
        s = s[:s.index("  - name: alpha\n    partition")]
        return s[:s.index("    dfx:\n      partitions")] + s[s.index("  - name: alpha\n    deps"):]

    with pytest.raises(LoadError, match="'dfx_partition' needs a 'dfx' section"):
        load_project(project_make(tmp_path, edit=edit))


def test_dfx_goes_in_the_root_partition(tmp_path):
    def edit(s):
        return s.replace("    partition: alpha\n", "    partition: alpha\n    dfx: {partition: slot}\n")

    with pytest.raises(LoadError, match="'dfx' goes in the root partition 'alpha'"):
        load_project(project_make(tmp_path, edit=edit))


def test_module_takes_part_and_partition_from_the_platform_group(tmp_path):
    platform, alpha = load_project(project_make(tmp_path)).output_groups

    assert alpha.target == platform.target == {"part": PART}
    assert alpha.dfx == DfxModule("slot")
    # Known once the platform is built: the module build reads it then
    assert alpha.topcell == ""


def test_module_of_a_platform_with_partitions_names_one(tmp_path):
    def edit(s):
        return s.replace("    dfx:\n      partition: slot\n", "")

    with pytest.raises(LoadError, match="partitions slot, other: name the one of the module"):
        load_project(project_make(tmp_path, edit=edit))


def test_module_partition_must_be_in_the_platform(tmp_path):
    def edit(s):
        return s.replace("      partition: slot\n", "      partition: nope\n")

    with pytest.raises(LoadError, match="no partition 'nope', only slot, other"):
        load_project(project_make(tmp_path, edit=edit))


MODULE_PROJECT = """
name: module
repositories:
  - {path: lib/repository.gbs.yaml, loader: yaml}
root:
  - name: alpha
    deps: [demo.rm_alpha]
    sources:
      - {file_type: dfx-platform, files: [platform.zip]}
output:
  - name: alpha
    outputs:
      - {type: partial-bitstream, path: alpha.bit}
"""


def module_project_make(tmp_path, partitions=("slot",), project=MODULE_PROJECT):
    path = project_make(tmp_path)
    (tmp_path / "module.gbs.yaml").write_text(project)
    if partitions is not None:
        manifest = {"format": 1, "part": PART, "partitions": {
            name: {"instance": f"shell/{name}", "region": [], "entity": f"{name}_rm"}
            for name in partitions}}
        with zipfile.ZipFile(tmp_path / "platform.zip", "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
    return path.parent / "module.gbs.yaml"


def test_module_takes_part_partition_and_top_from_the_package(tmp_path):
    alpha, = load_project(module_project_make(tmp_path)).output_groups

    assert alpha.target == {"part": PART}
    assert alpha.dfx == DfxModule("slot")
    assert alpha.topcell == "slot_rm"


def test_module_target_and_top_may_be_given(tmp_path):
    project = MODULE_PROJECT.replace("  - name: alpha\n    outputs",
                                     "  - name: alpha\n    topcell: mine\n"
                                     "    target: {part: xczu3eg-sfvc784-1-i}\n    outputs")
    alpha, = load_project(module_project_make(tmp_path, project=project)).output_groups

    # The package check tells a part that does not match, when building
    assert alpha.target == {"part": "xczu3eg-sfvc784-1-i"}
    assert alpha.topcell == "mine"


def test_module_package_must_exist(tmp_path):
    with pytest.raises(LoadError, match="platform.zip does not exist yet, and no output group "
                                        "of the project builds it"):
        load_project(module_project_make(tmp_path, partitions=None))


def test_module_package_must_be_a_package(tmp_path):
    path = module_project_make(tmp_path, partitions=None)
    (tmp_path / "platform.zip").write_text("not a zip")

    with pytest.raises(LoadError, match="is no DFX platform package"):
        load_project(path)


# --- Planning ----------------------------------------------------------------

def test_backend_contributes_one_flow():
    backend = VivadoBackend()
    wanted = {"vivado-bitstream", "bitstream"}

    flat = backend.contribute_passes({}, wanted)
    dfx = backend.contribute_passes({"dfx": {"module": {"partition": "a"}}}, wanted)

    assert [p.name for p in flat] == ["vivado-synthesize"]
    assert [p.name for p in dfx] == ["vivado-dfx"]


@pytest.mark.asyncio
async def test_flat_flows_do_not_build_dfx(tmp_path, monkeypatch):
    """A flow ignoring the section would build a design with a hole"""
    def edit(s):
        s = s[:s.index("  - name: alpha\n    partition")]
        return "\n".join(l for l in s.splitlines()
                         if "partial-bitstream" not in l and "dfx-platform" not in l)

    monkeypatch.setattr(VivadoBackend, "contribute_passes",
                        lambda self, config, types, project=None, gbs=None:
                        [VivadoSynthesizePass(config, project, gbs)])

    with pytest.raises(PlanningError, match="Cannot find passes"):
        await dispatch(tmp_path, edit=edit)


@pytest.mark.asyncio
async def test_static_design_must_not_have_a_reference(tmp_path):
    with pytest.raises(PlanningError, match="depends on 'demo.rm_zeta'.*black box"):
        await dispatch(tmp_path, deps="demo.shell, demo.rm_zeta")


@pytest.mark.asyncio
@pytest.mark.parametrize("change, where", [
    (dict(deps="demo.shell, demo.rm_bad"), "the static design"),
    (dict(edit=lambda s: s.replace("reference: demo.rm_beta", "reference: demo.rm_bad")),
     "the reference module of partition 'other'"),
])
async def test_unsupported_sources(tmp_path, change, where):
    with pytest.raises(PlanningError, match=f"{where}:\n.*xilinx-xci at .*bad.xci"):
        await dispatch(tmp_path, **change)


@pytest.mark.asyncio
async def test_platform_sources_are_kept_apart(tmp_path):
    tasks = tasks_of(await dispatch(tmp_path))

    assert set(names(tasks["dfx_static_synth"].inputs)) == {
        "common.vhd", "shell.vhd", "top.vhd"}
    assert names(tasks["dfx_slot_synth"].inputs) == ["common.vhd", "zeta.vhd"]
    assert names(tasks["dfx_other_synth"].inputs) == ["beta.vhd"]
    assert names(tasks["dfx_static_synth"].inputs, "xilinx-xdc") == ["pins.xdc"]
    assert names(tasks["dfx_slot_synth"].inputs, "xilinx-xdc") == ["extra.xdc"]
    assert names(tasks["dfx_other_synth"].inputs, "xilinx-xdc") == []


@pytest.mark.asyncio
async def test_platform_implements_every_partition_at_once(tmp_path):
    tasks = tasks_of(await dispatch(tmp_path))
    impl = tasks["dfx_platform_impl"]

    assert impl.implements_static
    assert [c.name for c in impl.cells] == ["slot", "other"]
    assert len(impl.inputs_of_type(dfx_task.MODULE_SYNTH)) == 2
    assert "dfx_verify" not in tasks


@pytest.mark.asyncio
async def test_platform_outputs(tmp_path):
    realization = await dispatch(tmp_path)

    sources = {}
    for goal in realization.build_ctx.filter_pending():
        if goal.path.suffix in (".bit", ".zip") and "gbs-build" not in goal.path.parts:
            producer, = goal.depends_on
            source, = producer.inputs
            sources[goal.path.name] = f"{source.path.parent.name}/{source.path.name}"

    assert sources == {
        "platform.zip": "package/platform.zip",
        "full.bit": "bitstream/full.bit",
        "zeta_partial.bit": "bitstream/slot_partial.bit",
        "beta_partial.bit": "bitstream/other_partial.bit",
    }


@pytest.mark.asyncio
async def test_module_tasks(tmp_path):
    tasks = tasks_of(await dispatch(tmp_path, "alpha"))

    assert set(tasks) == {"dfx_platform_unpack", "dfx_module_synth", "dfx_module_impl",
                          "dfx_verify", "dfx_module_bitstream"}
    assert names(tasks["dfx_platform_unpack"].inputs, "dfx-platform") == ["platform.zip"]
    assert names(tasks["dfx_module_synth"].inputs) == ["common.vhd", "alpha.vhd"]
    assert names(tasks["dfx_module_synth"].inputs, "xilinx-xdc") == ["alpha.xdc"]
    assert not tasks["dfx_module_impl"].implements_static
    report, = tasks["dfx_verify"].outputs
    assert report in list(tasks["dfx_module_bitstream"].inputs)
    assert not tasks["dfx_module_bitstream"].outputs_of_type("bitstream")


@pytest.mark.asyncio
async def test_module_without_platform(tmp_path):
    def edit(s):
        return s.replace("      - {file_type: dfx-platform, files: [build/platform.zip]}\n", "")

    with pytest.raises(LoadError, match="'alpha' builds a DFX module: the root partition "
                                        "must have one platform package"):
        load_project(project_make(tmp_path, edit=edit))


@pytest.mark.asyncio
async def test_module_outputs(tmp_path):
    realization = await dispatch(tmp_path, "alpha")

    goals = {g.path.name: g for g in realization.build_ctx.filter_pending()
             if g.path.parent == tmp_path}
    producer, = goals["alpha_partial.bit"].depends_on
    source, = producer.inputs
    assert f"{source.path.parent.name}/{source.path.name}" == "bitstream/partial.bit"
    assert {"alpha.yaml", "alpha.html"} <= set(goals)


# --- Tasks -------------------------------------------------------------------

ENTITY_PORTS = "in clk\nin s_axis_tdata[7:0]\nout m_axis_tdata[7:0]\n"


def arg(text, index=-1):
    """Argument of a recorded command, braces removed"""
    return text.split("} {")[index].strip("{}").split("{")[-1]


def writer(content):
    """Effect writing a file named by the last argument of a command"""
    def effect(text):
        path = Path(arg(text))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return effect


async def run(tmp_path, name, failing=None, prepare=lambda task: None, effects=None,
              group="platform", **kwargs):
    task = tasks_of(await dispatch(tmp_path, group, **kwargs))[name]
    task.session = RecordingSession(failing, effects)
    instances_write(task)
    prepare(task)
    try:
        await task.work()
    finally:
        assert task.session.closed
    return task.session.commands


def file_put(path: Path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)


def instances_write(task, instances=None):
    """What static synthesis found: the instance given, shell/<partition>
    in the test project"""
    for resource in task.inputs_of_type(dfx_task.INTERFACE_INSTANCE):
        name = resource.metadata["dfx_partition"]
        file_put(resource.path, (instances or {}).get(name, f"shell/{name}") + "\n")


def interface_write(task, entity="slot_entity", ports=ENTITY_PORTS):
    file_put(task.input_path(dfx_task.INTERFACE_ENTITY), entity + "\n")
    file_put(task.input_path(dfx_task.INTERFACE_CLOCKS), "")
    file_put(task.input_path(dfx_task.INTERFACE_PORTS), ports)


def manifest(**changes):
    data = {"format": dfx_task.PLATFORM_FORMAT, "part": PART, "topcell": "top",
            "vivado": "2025.1.1", "userid": "0x12345678",
            "partitions": {
                "slot": {"instance": "shell/slot", "region": [], "entity": "slot_entity"},
                "other": {"instance": "shell/other", "region": [], "entity": "other_e"},
            }}
    data.update(changes)
    return data


@pytest.mark.asyncio
async def test_static_synthesis(tmp_path):
    commands = await run(tmp_path, "dfx_static_synth")

    assert "synth_design {-top} {top} {-part} {%s} {-assert}" % PART in commands
    assert (position(commands, "synth_design")
            < position(commands, "gbs_dfx_interface {slot} {shell/slot}")
            < position(commands, "gbs_dfx_interface {other} {shell/other}")
            < position(commands, "write_checkpoint"))
    slot = commands[position(commands, "gbs_dfx_interface {slot} {shell/slot}")]
    assert "/static/slot/instance.txt" in slot
    assert "/static/slot/entity.txt" in slot and "/static/slot/ports.txt" in slot


@pytest.mark.asyncio
async def test_static_synthesis_stops_without_black_box(tmp_path):
    with pytest.raises(BuildError, match="read the interface of DFX partition slot"):
        await run(tmp_path, "dfx_static_synth",
                  failing="gbs_dfx_interface {slot} {shell/slot}")


def without_slot_instance(s):
    return s.replace("          instance: shell/slot\n", "", 1)


@pytest.mark.asyncio
async def test_static_synthesis_finds_an_instance_left_out(tmp_path):
    commands = await run(tmp_path, "dfx_static_synth", edit=without_slot_instance)

    # Given empty, with no entity and the instances other partitions name
    slot = commands[position(commands, "gbs_dfx_interface {slot} {}")]
    assert slot.startswith("gbs_dfx_interface {slot} {} {} {shell/other} ")


def with_slot_file(tmp_path):
    (tmp_path / "slot.dfx.yaml").write_text("region: [SLICE_X0Y0:SLICE_X9Y59]\n")

    def edit(s):
        return without_slot_instance(s).replace(
            'region: ["SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11"]',
            "file: slot.dfx.yaml")
    return edit


@pytest.mark.asyncio
async def test_static_synthesis_finds_a_cell_by_its_entity(tmp_path):
    task = tasks_of(await dispatch(tmp_path, edit=with_slot_file(tmp_path)))
    dispatcher = task["dfx_static_synth"].dispatcher
    dispatcher.static = None
    dispatcher.context.dfx_cell_register(tmp_path / "slot.dfx.yaml", "slot_rm")
    await dispatcher.process()

    assert [c.entity for c in dispatcher.static.cells] == ["slot_rm", ""]


@pytest.mark.asyncio
async def test_implementation_uses_the_instance_found(tmp_path):
    commands = await run(tmp_path, "dfx_platform_impl", edit=without_slot_instance,
                         prepare=lambda task: instances_write(task, {"slot": "found/slot"}))

    assert any(c.startswith("read_checkpoint {-cell} {found/slot}") for c in commands)
    assert "set_property {HD.RECONFIGURABLE} {true} [get_cells {found/slot}]" in commands


@pytest.mark.asyncio
async def test_reference_synthesis(tmp_path):
    commands = await run(tmp_path, "dfx_slot_synth", prepare=interface_write,
                         effects={"gbs_dfx_ports": writer(ENTITY_PORTS)})

    assert ("synth_design {-top} {slot_entity} {-part} {%s} {-mode} {out_of_context}"
            % PART) in commands
    clocks = position(commands, "clocks.xdc")
    extra = position(commands, "extra.xdc")
    assert commands[clocks].startswith("read_xdc {-mode} {out_of_context}")
    assert clocks < extra < position(commands, "synth_design")
    # The top may be a wrapper a plugin generated in another library
    assert not any("top_lib" in c for c in commands)
    assert not any("gbs_dfx_version" in c for c in commands)


def reference_root(s):
    return s.replace("reference: demo.rm_zeta", "reference: zeta").replace(
        "root:\n", "root:\n  - name: zeta\n    deps: [demo.common]\n"
                    "    sources:\n      - {file_type: vhdl, files: [lib/zeta.vhd]}\n", 1)


@pytest.mark.asyncio
async def test_reference_may_be_a_root_partition(tmp_path):
    realization = await dispatch(tmp_path, edit=reference_root)
    task = tasks_of(realization)["dfx_slot_synth"]

    sources = [r.path.name for r in task.inputs_of_type("vhdl")]
    assert "zeta.vhd" in sources and "common.vhd" in sources


@pytest.mark.asyncio
async def test_reference_root_must_exist(tmp_path):
    with pytest.raises(PlanningError, match="'nope', is no root partition"):
        await dispatch(tmp_path, edit=lambda s: s.replace("reference: demo.rm_zeta",
                                                          "reference: nope"))


@pytest.mark.asyncio
async def test_module_ports_must_match_the_partition(tmp_path):
    ports = "in clk\nin s_axis_tdata[7:0]\nin m_axis_tdata[7:0]\nout extra\n"

    with pytest.raises(BuildError) as error:
        await run(tmp_path, "dfx_slot_synth", prepare=interface_write,
                  effects={"gbs_dfx_ports": writer(ports)})

    assert str(error.value).splitlines()[1:] == [
        "  - extra out port extra",
        "  - port m_axis_tdata[7:0] is in, the partition has it out",
    ]


def test_ports_compare():
    assert ports_compare({"a": "in", "b": "out"}, {"a": "in", "b": "out"}) == []
    assert ports_compare({"a": "in", "b": "out"}, {"a": "in"}) == ["missing out port b"]


async def module_synth(tmp_path, entity="slot_entity", version="2025.1.1", **kwargs):
    def prepare(task):
        interface_write(task, entity)
        file_put(task.input_path(dfx_task.MANIFEST), json.dumps(manifest()))

    return await run(tmp_path, "dfx_module_synth", group="alpha", prepare=prepare,
                     effects={"gbs_dfx_ports": writer(ENTITY_PORTS),
                              "gbs_dfx_version": writer(version + "\n")}, **kwargs)


@pytest.mark.asyncio
async def test_module_synthesis(tmp_path):
    commands = await module_synth(tmp_path)

    assert position(commands, "gbs_dfx_version") < position(commands, "create_project")
    assert position(commands, "alpha.xdc") < position(commands, "synth_design")
    assert commands[position(commands, "alpha.xdc")].startswith(
        "read_xdc {-mode} {out_of_context}")


@pytest.mark.asyncio
async def test_module_warns_of_another_vivado(tmp_path, monkeypatch):
    warnings = []
    monkeypatch.setattr(dfx_task.ModuleSynthesis, "warning",
                        lambda self, message: warnings.append(message), raising=False)

    commands = await module_synth(tmp_path, version="2024.2")

    assert any("built with Vivado 2025.1.1, this is Vivado 2024.2" in w for w in warnings)
    assert any(c.startswith("synth_design") for c in commands)


@pytest.mark.asyncio
async def test_platform_implementation(tmp_path):
    commands = await run(tmp_path, "dfx_platform_impl",
                         effects={"gbs_dfx_version": writer("2025.1.1\n")})

    steps = [position(commands, text) for text in (
        "static_synth.dcp", "HD.RECONFIGURABLE} {true} [get_cells {shell/slot}]",
        "read_checkpoint {-cell} {shell/slot}", "create_pblock {pblock_slot}",
        "SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11",
        "read_checkpoint {-cell} {shell/other}", "create_pblock {pblock_other}",
        "place_design", "route_design", "design.dcp", "gbs_dfx_version",
        "update_design {-cell} {shell/slot} {-black_box}",
        "update_design {-cell} {shell/other} {-black_box}",
        "lock_design", "static_routed.dcp")]
    assert steps == sorted(steps)


@pytest.mark.asyncio
async def test_module_implementation(tmp_path):
    def prepare(task):
        file_put(task.input_path(dfx_task.MANIFEST), json.dumps(manifest()))

    commands = await run(tmp_path, "dfx_module_impl", group="alpha", prepare=prepare)

    assert "static_routed.dcp" in commands[position(commands, "open_checkpoint")]
    assert (position(commands, "read_checkpoint {-cell} {shell/slot}")
            < position(commands, "update_design {-cell} {shell/other} {-buffer_ports}")
            < position(commands, "place_design"))
    for text in "HD.RECONFIGURABLE", "create_pblock", "lock_design", "-black_box":
        assert not any(text in c for c in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("command, step", [
    ("read_checkpoint {-cell} {shell/other}", "link the module of partition other"),
    ("resize_pblock", "floorplan"),
    ("place_design", "place the design"),
    ("lock_design", "lock the static design"),
])
async def test_implementation_errors(tmp_path, command, step):
    with pytest.raises(BuildError, match=step):
        await run(tmp_path, "dfx_platform_impl", failing=command,
                  effects={"gbs_dfx_version": writer("2025.1.1\n")})


@pytest.mark.asyncio
async def test_verification(tmp_path):
    commands = await run(tmp_path, "dfx_verify", group="alpha")

    verify = commands[position(commands, "pr_verify")]
    assert "{-initial}" in verify and "platform/reference.dcp" in verify
    assert "implementation/design.dcp" in verify

    with pytest.raises(BuildError, match="fits the static design"):
        await run(tmp_path, "dfx_verify", group="alpha", failing="pr_verify")


@pytest.mark.asyncio
async def test_platform_bitstreams(tmp_path):
    def static_write(task):
        file_put(task.input_path(dfx_task.STATIC_ROUTED), b"static")

    commands = await run(tmp_path, "dfx_platform_bitstream", prepare=static_write)

    assert "{-no_partial_bitfile}" in commands[position(commands, "full.bit")]
    assert "{-cell} {shell/slot}" in commands[position(commands, "slot_partial.bit")]
    assert "{-cell} {shell/other}" in commands[position(commands, "other_partial.bit")]
    userid = userid_of(tmp_path / "gbs-build" / "platform" / "implementation"
                       / "static_routed.dcp")
    assert position(commands, f"{{BITSTREAM.CONFIG.USERID}} {{{userid}}}") < position(
        commands, "full.bit")


@pytest.mark.asyncio
async def test_module_bitstream_has_the_platform_userid(tmp_path):
    def prepare(task):
        file_put(task.input_path(dfx_task.MANIFEST), json.dumps(manifest()))

    commands = await run(tmp_path, "dfx_module_bitstream", group="alpha", prepare=prepare)

    assert any("{BITSTREAM.CONFIG.USERID} {0x12345678}" in c for c in commands)
    assert any("{BITSTREAM.CONFIG.USR_ACCESS} {0x12345678}" in c for c in commands)
    assert "{-cell} {shell/slot}" in commands[position(commands, "partial.bit")]
    assert not any("-no_partial_bitfile" in c for c in commands)


def test_userid_tells_static_designs_apart(tmp_path):
    (tmp_path / "a").write_bytes(b"a")
    (tmp_path / "b").write_bytes(b"b")

    ids = [userid_of(tmp_path / n) for n in "aab"]

    assert ids[0] == ids[1] != ids[2]
    assert len(ids[0]) == 10 and int(ids[0], 16) >= 0


# --- Platform package -----------------------------------------------------------

async def package_build(tmp_path, **kwargs):
    task = tasks_of(await dispatch(tmp_path, **kwargs))["dfx_platform_package"]
    for resource in task.inputs:
        if resource.file_type == "build-definition":
            continue
        file_put(resource.path, b"version 2025.1.1\n" if resource.file_type
                 == dfx_task.VIVADO_VERSION else f"<{resource.path.name}>")
    for name in "slot", "other":
        resource, = [r for r in task.inputs_of_type(dfx_task.INTERFACE_ENTITY)
                     if r.metadata["dfx_partition"] == name]
        file_put(resource.path, f"{name}_entity\n")
    instances_write(task)
    await task.work()
    package, = task.outputs
    return package.path


@pytest.mark.asyncio
async def test_package_has_the_description_files(tmp_path):
    def edit(s):
        return s.replace(
            'region: ["SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11"]',
            "file: slot.dfx.yaml")
    description = "region: [SLICE_X0Y0:SLICE_X9Y59]\ninterface: {}\n"
    (tmp_path / "slot.dfx.yaml").write_text(description)

    path = await package_build(tmp_path, edit=edit)

    with zipfile.ZipFile(path) as zf:
        assert zf.read("slot/description.yaml").decode() == description
        assert "other/description.yaml" not in zf.namelist()


@pytest.mark.asyncio
async def test_package(tmp_path):
    path = await package_build(tmp_path)

    with zipfile.ZipFile(path) as zf:
        assert sorted(zf.namelist()) == [
            "manifest.json", "other/clocks.xdc", "other/entity.txt", "other/ports.txt",
            "reference.dcp", "slot/clocks.xdc", "slot/entity.txt", "slot/ports.txt",
            "static_routed.dcp"]
        data = json.loads(zf.read("manifest.json"))
        assert zf.read("reference.dcp") == b"<design.dcp>"
    assert data["part"] == PART and data["topcell"] == "top"
    assert data["userid"] == userid_of(path.parent.parent / "implementation"
                                       / "static_routed.dcp")
    assert data["partitions"]["slot"] == {
        "instance": "shell/slot", "entity": "slot_entity",
        "region": ["SLICE_X0Y0:SLICE_X9Y59", "RAMB36_X0Y0:RAMB36_X0Y11"]}
    assert list(data["partitions"]) == ["slot", "other"]


async def unpack(tmp_path, package_data=None, **kwargs):
    task = tasks_of(await dispatch(tmp_path, "alpha", **kwargs))["dfx_platform_unpack"]
    package, = task.inputs_of_type("dfx-platform")
    package.path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package.path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(package_data or manifest()))
        for member in ["static_routed.dcp", "reference.dcp",
                       *(f"{p}/{f}" for p in ("slot", "other")
                         for f in ("entity.txt", "clocks.xdc", "ports.txt"))]:
            zf.writestr(member, f"<{member}>")
    await task.work()
    return {r.file_type: r.path.read_text() for r in task.outputs}


@pytest.mark.asyncio
async def test_unpack_takes_the_files_of_the_partition(tmp_path):
    files = await unpack(tmp_path)

    assert files[dfx_task.INTERFACE_ENTITY] == "<slot/entity.txt>"
    assert files[dfx_task.INTERFACE_PORTS] == "<slot/ports.txt>"
    assert files[dfx_task.STATIC_ROUTED] == "<static_routed.dcp>"
    assert json.loads(files[dfx_task.MANIFEST])["userid"] == "0x12345678"


@pytest.mark.asyncio
@pytest.mark.parametrize("data, message", [
    (manifest(part="xc7a35tcsg324-1"), "platform is for part xc7a35tcsg324-1, this output "
                                       "group targets " + PART),
    (manifest(partitions={"else": {}}), "no partition 'slot', only else"),
    (manifest(format=99), "format 99"),
])
async def test_unpack_detects_mismatches(tmp_path, data, message):
    with pytest.raises(BuildError, match=message):
        await unpack(tmp_path, data)


@pytest.mark.asyncio
async def test_unpack_rejects_other_files(tmp_path):
    task = tasks_of(await dispatch(tmp_path, "alpha"))["dfx_platform_unpack"]
    package, = task.inputs_of_type("dfx-platform")
    file_put(package.path, "not a zip")

    with pytest.raises(BuildError, match="no valid DFX platform package"):
        await task.work()


# --- Generated sources -----------------------------------------------------------

@pytest.mark.asyncio
async def test_reference_takes_generated_sources(tmp_path, monkeypatch):
    """A partition built from a description is replaced by what a plugin
    generated from it"""
    from gbs.project import project as project_module
    generated = tmp_path / "gen" / "wrapper.vhd"
    original = project_module.PlanRealization.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        resource = self.build_ctx.get_resource(generated, file_type="vhdl", library="demo")
        self.build_ctx.generated_sources_register("demo.common", [resource])

    monkeypatch.setattr(project_module.PlanRealization, "__init__", init)

    tasks = tasks_of(await dispatch(tmp_path))

    assert names(tasks["dfx_slot_synth"].inputs) == ["wrapper.vhd", "zeta.vhd"]
    assert names(tasks["dfx_other_synth"].inputs) == ["beta.vhd"]


# --- Generated constraints -----------------------------------------------------

@pytest.mark.asyncio
async def test_generated_constraints_reach_the_modules(tmp_path):
    """A script generated for the whole design also runs on the module cells"""
    realization = await dispatch(tmp_path)
    ctx = realization.build_ctx
    script = ctx.get_resource(tmp_path / "cdc.tcl", file_type="xilinx-constraints-tcl")
    ctx.add_pending(script)

    await dispatcher_of(realization).process()

    task = tasks_of(realization)["dfx_platform_impl"]
    assert script in list(task.inputs)
    task.session = RecordingSession(effects={"gbs_dfx_version": writer("2025.1.1\n")})
    instances_write(task)
    await task.work()
    for cell in "shell/slot", "shell/other":
        assert any(c.startswith(f"read_xdc {{-unmanaged}} {{-cells}} {{{cell}}}")
                   and "cdc.tcl" in c for c in task.session.commands)


@pytest.mark.asyncio
async def test_generated_constraints_in_a_module_build(tmp_path):
    realization = await dispatch(tmp_path, "alpha")
    ctx = realization.build_ctx
    script = ctx.get_resource(tmp_path / "cdc.tcl", file_type="xilinx-constraints-tcl")
    ctx.add_pending(script)

    await dispatcher_of(realization).process()

    tasks = tasks_of(realization)
    assert script in list(tasks["dfx_module_impl"].inputs)
    assert script not in list(tasks["dfx_module_synth"].inputs)
