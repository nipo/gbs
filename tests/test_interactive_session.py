"""Tests for interactive session startup failures"""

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
