"""Tests for interactive session failures"""

import asyncio
import sys

import pytest

from gbs.build.interactive import Session
from gbs.build.platform import PtyProvider
from gbs.build.task import ToolFailure


class ShellSession(Session[list[str]]):
    """Session over a plain argv, enough to exercise startup"""

    def _cmd_serialize(self, cmd: list[str]) -> str:
        return " ".join(cmd)

    def _exit_command(self) -> list[str]:
        return ["exit"]


class TestSessionStartupFailure:
    """A tool dying before its first prompt reports what it printed"""

    SCRIPT = (
        "import os, sys\n"
        "print('banner line')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('fatal: cannot start')\n"
        "sys.stderr.flush()\n"
        "os.abort()\n"
    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_pty", [False, True])
    async def test_output_tail_attached(self, tmp_path, use_pty):
        if use_pty and (not PtyProvider.available or PtyProvider.use_conpty):
            pytest.skip("Unix PTY not available")

        session = ShellSession(
            argv=[sys.executable, "-c", self.SCRIPT],
            cwd=tmp_path,
            env={"GBS_TEST": "1"},
            use_pty=use_pty,
        )

        with pytest.raises(ToolFailure) as info:
            await session._launch()

        failure = info.value
        assert failure.returncode != 0
        assert failure.env_extra == {"GBS_TEST": "1"}
        assert "out: banner line" in failure.log_tail
        assert "err: fatal: cannot start" in failure.log_tail


class TestSessionStartupRetry:
    """A transient startup failure is retried once"""

    # Fails until `fails` launches have happened, then serves a prompt
    SCRIPT = (
        "import pathlib, sys\n"
        "count = pathlib.Path(sys.argv[1])\n"
        "n = int(count.read_text()) if count.exists() else 0\n"
        "count.write_text(str(n + 1))\n"
        "if n < int(sys.argv[2]):\n"
        "    print('transient failure', flush=True)\n"
        "    sys.exit(1)\n"
        "sys.stdout.write('% '); sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    if line.strip() == 'exit':\n"
        "        break\n"
        "    sys.stdout.write('ok\\n% '); sys.stdout.flush()\n"
    )

    class RetryingSession(ShellSession):
        startup_retry_delay = 0

        def startup_retryable(self, failure):
            return "out: transient failure" in failure.log_tail

    def session(self, tmp_path, fails, use_pty):
        if use_pty and (not PtyProvider.available or PtyProvider.use_conpty):
            pytest.skip("Unix PTY not available")
        self.count = tmp_path / "count"
        return self.RetryingSession(
            argv=[sys.executable, "-c", self.SCRIPT, str(self.count), str(fails)],
            cwd=tmp_path,
            use_pty=use_pty,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_pty", [False, True])
    async def test_retried_once(self, tmp_path, use_pty):
        session = self.session(tmp_path, 1, use_pty)
        try:
            messages = [m.message async for m in session.interact(["hello"])]
        finally:
            await session.close()
        assert messages[-1] == "ok"
        assert self.count.read_text() == "2"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_pty", [False, True])
    async def test_second_failure_raises(self, tmp_path, use_pty):
        session = self.session(tmp_path, 2, use_pty)
        with pytest.raises(ToolFailure) as info:
            await session._launch()
        assert "out: transient failure" in info.value.log_tail
        assert self.count.read_text() == "2"


class TestSessionCommandFailure:
    """A tool dying after its first prompt fails the command it runs"""

    SCRIPT = (
        "import os, subprocess, sys, time\n"
        "def say(text):\n"
        "    sys.stdout.write(text); sys.stdout.flush()\n"
        "say('% ')\n"
        "for line in sys.stdin:\n"
        "    cmd = line.strip()\n"
        "    if cmd == 'exit':\n"
        "        break\n"
        "    if cmd == 'crash':\n"
        "        say('crash banner\\n')\n"
        "        os.kill(os.getpid(), 9)\n"
        "    if cmd == 'quit':\n"
        "        sys.exit(3)\n"
        "    if cmd == 'orphan':\n"
        "        subprocess.Popen(['sleep', '30'])\n"
        "        os._exit(4)\n"
        "    if cmd == 'mute':\n"
        "        os.close(2)\n"
        "        time.sleep(0.3)\n"
        "    say('ok\\n% ')\n"
        "    if cmd == 'last':\n"
        "        os._exit(5)\n"
    )

    @pytest.fixture(params=[False, True], ids=["pipe", "pty"])
    def session(self, tmp_path, request):
        if sys.platform == "win32":
            pytest.skip("Unix process semantics")
        return ShellSession(
            argv=[sys.executable, "-c", self.SCRIPT],
            cwd=tmp_path,
            use_pty=request.param,
        )

    async def failure(self, session, cmd):
        with pytest.raises(ToolFailure) as info:
            await asyncio.wait_for(session.execute([cmd]), timeout=20)
        return info.value

    @pytest.mark.asyncio
    async def test_killed(self, session):
        try:
            await session.execute(["hello"])
            failure = await self.failure(session, "crash")
        finally:
            await session.close()
        assert failure.returncode == -9
        assert str(failure) == "Process killed by SIGKILL while running `crash`"
        assert "out: crash banner" in failure.log_tail

    @pytest.mark.asyncio
    async def test_exit_code(self, session):
        try:
            failure = await self.failure(session, "quit")
            # The session stays dead for the commands that follow
            following = await self.failure(session, "hello")
        finally:
            await session.close()
        assert failure.returncode == 3
        assert str(failure) == "Process exited with code 3 while running `quit`"
        assert following.returncode == 3

    @pytest.mark.asyncio
    async def test_descendant_holding_output(self, session):
        try:
            failure = await self.failure(session, "orphan")
        finally:
            await session.close()
        assert failure.returncode == 4

    @pytest.mark.asyncio
    async def test_death_between_commands(self, session):
        try:
            await session.execute(["last"])
            await session._process.wait()
            await asyncio.sleep(0.2)
            failure = await self.failure(session, "hello")
        finally:
            await session.close()
        assert failure.returncode == 5

    @pytest.mark.asyncio
    async def test_closed_stderr_does_not_end_command(self, session):
        try:
            messages = [m.message async for m in session.interact(["mute"])
                        if m.message.startswith("ok")]
        finally:
            await session.close()
        assert messages == ["ok"]

    @pytest.mark.asyncio
    async def test_exit_command_closes(self, session):
        await session.execute(["hello"])
        await session.session_close()
        assert await asyncio.wait_for(session._process.wait(), 5) == 0
        await session.close()
