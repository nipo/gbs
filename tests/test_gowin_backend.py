from types import SimpleNamespace

import pytest

from gbs.build.context import BuildContext
from gbs.builtin.gowin.task import PnR, ProjectInit


class RecordingSession:
    def __init__(self):
        self.commands = []

    async def interact(self, command):
        self.commands.append(str(command))
        if False:
            yield None


class MockDispatcher:
    def __init__(self, context):
        self.context = context
        self.name = "gowin"
        self.device_info = SimpleNamespace(family="GW5AT-60", part="GW5AT-LV60PG484AC1/I0")


@pytest.mark.asyncio
async def test_pnr_restores_project_when_init_stamp_is_up_to_date(tmp_path):
    context = BuildContext(base_output_path=tmp_path)
    context.output_path = tmp_path
    context.get_target = lambda: {}
    context.get_topcell = lambda: "boundary"
    dispatcher = MockDispatcher(context)
    session = RecordingSession()

    source_path = tmp_path / "boundary.vhd"
    source_path.write_text("")
    source = context.get_resource(source_path, file_type="vhdl", library="work")
    stamp = context.get_stamp(".gowin_project_init.stamp")
    stamp.touch()

    project_init = ProjectInit(
        dispatcher=dispatcher,
        session=session,
        output_base_name="project",
        output_dir=tmp_path,
        inputs=[source],
        outputs=[stamp],
    )
    await project_init._work()
    assert session.commands == []

    netlist_path = tmp_path / "impl" / "gwsynthesis" / "project.vg"
    netlist_path.parent.mkdir(parents=True)
    netlist_path.write_text("")
    netlist = context.get_resource(netlist_path, file_type="gowin-netlist", library="work")
    bitstream = context.get_resource(tmp_path / "impl" / "pnr" / "project.fs", file_type="bitstream")
    pnr = PnR(
        dispatcher=dispatcher,
        session=session,
        project_init=project_init,
        inputs=[stamp, netlist],
        outputs=[bitstream],
    )
    await pnr.work()

    assert any(
        command.startswith("add_file")
        and "{-type} {netlist}" in command
        and str(netlist_path) in command
        for command in session.commands
    )
    assert not any(str(source_path) in command for command in session.commands)
    assert session.commands[-1] == "run {pnr}"
    assert project_init.initialized


@pytest.mark.asyncio
async def test_pnr_report_is_read_from_the_declared_report_directory(tmp_path):
    from gbs.builtin.gowin.task import AggregatePnrReport

    context = BuildContext(base_output_path=tmp_path)
    pnr_dir = tmp_path / "impl" / "pnr"
    pnr_dir.mkdir(parents=True)
    (pnr_dir / "design.rpt.html").write_text("<html><body>resource usage</body></html>")
    report_dir = context.get_resource(pnr_dir, file_type="gowin-pnr-report-dir",
                                      directory=True)
    dest = context.get_resource(tmp_path / "pnr-report.html", file_type="gowin-pnr-report")

    aggregate = AggregatePnrReport(
        dispatcher=MockDispatcher(context),
        output_base_name="design",
        inputs=[report_dir],
        outputs=[dest],
    )
    await aggregate.work()

    assert "resource usage" in dest.path.read_text()


class TestGowinPassDevice:
    PART = "GW5AT-LV60PG484AC1/I0"

    @classmethod
    def gowin_pass(cls, tmp_path, part):
        from gbs.builtin.gowin.passes import GowinSynthesizePass
        from gbs.config.model import GBSConfig, ToolConfig
        device_dir = tmp_path / "IDE" / "data" / "device"
        device_dir.mkdir(parents=True)
        (device_dir / "device_info.csv").write_text(
            f"GW5AT-LV60PG484A,{cls.PART},x,GW5AT-60,x,B,PBGA484A,LV,C1/I0\n")
        gbs_config = GBSConfig(tools=[ToolConfig(name="gowin", config={"path": str(tmp_path)})])
        return GowinSynthesizePass({"target": {"part": part}}, gbs_config=gbs_config)

    def test_device_resolved_without_probe(self, tmp_path):
        pass_obj = self.gowin_pass(tmp_path, self.PART + "#B")
        dispatcher, = pass_obj.dispatchers(SimpleNamespace())
        assert dispatcher.device_info.family == "GW5AT-60"
        assert pass_obj.probe() is None

    def test_rejected_part_reported_by_probe(self, tmp_path):
        pass_obj = self.gowin_pass(tmp_path, "GW1N-LV1QN48C6/I5")
        assert pass_obj.device_info is None
        assert "rejected part" in pass_obj.probe()

    def test_missing_install_root_reported_by_probe(self, tmp_path):
        from gbs.builtin.gowin.passes import GowinSynthesizePass
        from gbs.config.model import GBSConfig, ToolConfig
        missing = tmp_path / "V1.9.10"
        gbs_config = GBSConfig(tools=[ToolConfig(name="gowin", config={"path": str(missing)})])
        pass_obj = GowinSynthesizePass({"target": {"part": self.PART}}, gbs_config=gbs_config)
        assert "does not exist" in pass_obj.probe()


class TestGowinDeviceCsvLayouts:
    OLD_ROW = ("gw1n9c-055,GW1N-UV9UG256C6/I5,GW1N,GW1N-9C,UBGA256,UV,C6/I5,"
               "6,207,8640,6480,17280bit,468Kb,608Kb,20,2,\n")
    NEW_ROW = ("gw1n9c-055,GW1N-UV9UG256C6/I5,GW1N,GW1N-9C,GW1N-9,C,UBGA256,UV,"
               "C6/I5,6,208,8640,6480,,16Kb,468Kb,608Kb,5,2,\n")

    @staticmethod
    def install(tmp_path, row):
        device_dir = tmp_path / "IDE" / "data" / "device"
        device_dir.mkdir(parents=True)
        (device_dir / "device_info.csv").write_text(row)
        return tmp_path

    @pytest.mark.parametrize("row, revision", [(OLD_ROW, ""), (NEW_ROW, "C")])
    def test_layout(self, tmp_path, row, revision):
        from gbs.builtin.gowin.device_info import get_device_info
        info = get_device_info(self.install(tmp_path, row),
                               "GW1N-UV9UG256C6/I5##gw1n9c-055")
        assert (info.family, info.revision, info.package, info.voltage, info.speed) \
            == ("GW1N-9C", revision, "UBGA256", "UV", "C6/I5")


class TestGowinVersion:
    def test_parse_and_order(self):
        from gbs.builtin.gowin.version import GowinVersion
        old = GowinVersion.parse("V1.9.8.03")
        assert old == (1, 9, 8, 3)
        assert str(old) == "V1.9.8.03"
        assert old < (1, 9, 12) < GowinVersion.parse("1.9.12.04")

    @pytest.mark.parametrize("output, expected", [
        ('Production version "GowinSynthesis V1.9.8.03"\n'
         '      compiled (56783) Jan 24 2022, 14:30:53\n', (1, 9, 8, 3)),
        ('This plugin does not support createPlatformOpenGLContext!\n'
         'Tool Version "V1.9.12.04"\n', (1, 9, 12, 4)),
        ('License verification failed  File can not be opened.\n', None),
    ])
    def test_detect(self, tmp_path, output, expected):
        from gbs.builtin.gowin.version import detect_gowin_version
        exe = tmp_path / "IDE" / "bin" / "GowinSynthesis"
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\ncat <<'EOF'\n" + output + "EOF\n")
        exe.chmod(0o755)
        assert detect_gowin_version(tmp_path) == expected

    def test_detect_missing_binary(self, tmp_path):
        from gbs.builtin.gowin.version import detect_gowin_version
        assert detect_gowin_version(tmp_path) is None


class ScriptedSession:
    """A gw_sh session replaying one scripted output per command"""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.commands = []

    async def interact(self, command):
        from gbs.builtin.gowin.gw_sh import Session
        self.commands.append(str(command))
        for line in self.outputs.pop(0):
            yield Session.log_line_parse(line)


class TestGowinLicenseRetry:
    LICENSE_ERROR = ("ERROR  (EX0001) : Check out license failed, please check "
                     "the gwlicense.ini file and ensure the license is available")
    FOLLOW_UP = "ERROR  (EX0002) : Synthesis process cannot run due to error."
    DESIGN_ERROR = "ERROR  (EX3000) : Undefined symbol 'foo'"
    OK = "GowinSynthesis finish"

    @staticmethod
    async def run(tmp_path, session, monkeypatch):
        from gbs.build import tcl
        from gbs.builtin.gowin.gw_sh import LongRunningCommand
        monkeypatch.setattr(LongRunningCommand, "license_retry_delay", 0)
        context = BuildContext(base_output_path=tmp_path)
        dispatcher = MockDispatcher(context)
        dispatcher.tool_config = {}
        task = LongRunningCommand(dispatcher, "syn", session,
                                  tcl.Command(["run", "syn"]), [], [])
        await task.work()

    @pytest.mark.asyncio
    async def test_retries_once_after_license_failure(self, tmp_path, monkeypatch):
        session = ScriptedSession([self.LICENSE_ERROR, self.FOLLOW_UP], [self.OK])
        await self.run(tmp_path, session, monkeypatch)
        assert session.commands == ["run {syn}"] * 2

    @pytest.mark.asyncio
    async def test_fails_after_second_license_failure(self, tmp_path, monkeypatch):
        from gbs.build.task import BuildError
        session = ScriptedSession([self.LICENSE_ERROR], [self.LICENSE_ERROR])
        with pytest.raises(BuildError, match="License"):
            await self.run(tmp_path, session, monkeypatch)
        assert len(session.commands) == 2

    @pytest.mark.asyncio
    async def test_design_error_is_not_retried(self, tmp_path, monkeypatch):
        from gbs.build.task import BuildError
        session = ScriptedSession([self.DESIGN_ERROR, self.LICENSE_ERROR], [self.OK])
        with pytest.raises(BuildError):
            await self.run(tmp_path, session, monkeypatch)
        assert len(session.commands) == 1


def test_gw_sh_startup_license_failure_is_retryable():
    from gbs.build.task import ToolFailure
    from gbs.builtin.gowin.gw_sh import Session

    def failure(*tail):
        return ToolFailure(message="exited", tool="gw_sh", argv=["gw_sh"],
                           returncode=1, log_tail=list(tail))

    session = Session(argv=["gw_sh"])
    assert session.startup_retryable(failure(
        "out: *** GOWIN Tcl Command Line Console  *** ",
        "out: License verification failed  Server not responding."))
    assert not session.startup_retryable(failure("out: Segmentation fault"))
