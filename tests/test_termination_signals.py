"""Tests for termination signals unwinding gbs like an interrupt"""

import signal
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX signal delivery"
)

# Stands for the gbs entry point: the cleanup in the finally block must
# run when the process receives the signal.
SCRIPT = """
import asyncio, sys
from gbs.cli import forward_termination_signals

async def main():
    try:
        print("ready", flush=True)
        await asyncio.sleep(60)
    finally:
        print("cleanup", flush=True)

forward_termination_signals()
try:
    asyncio.run(main())
except KeyboardInterrupt:
    sys.exit(130)
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_signal_runs_cleanup(signum):
    proc = subprocess.Popen(
        [sys.executable, "-c", SCRIPT],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline() == "ready\n"
        proc.send_signal(signum)
        out, _ = proc.communicate(timeout=10)
    finally:
        proc.kill()

    assert out == "cleanup\n"
    assert proc.returncode == 130
