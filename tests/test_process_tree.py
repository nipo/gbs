"""Tests for termination of tool process trees"""

import asyncio
import os
import sys

import pytest

from gbs.build.platform import ProcessControl
from gbs.build.subprocess import MessageSubprocess

pytestmark = pytest.mark.skipif(
    not ProcessControl.can_list_processes,
    reason="needs /proc to check for survivors",
)

# Spawns a child that leaves the process group of the tool, then prints
# both pids and hangs. Both ignore SIGTERM, so only the forced kill
# gets rid of them.
SCRIPT = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen(
    [sys.executable, "-c",
     "import os, signal, time; os.setpgid(0, 0); "
     "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
)
print(os.getpid(), child.pid, flush=True)
time.sleep(60)
"""


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state not in ("Z", "X")


@pytest.mark.asyncio
async def test_cancel_kills_whole_tree(tmp_path, monkeypatch):
    monkeypatch.setattr("gbs.build.process_tree.TERMINATE_GRACE_SECONDS", 0.2)
    proc = MessageSubprocess([sys.executable, "-c", SCRIPT], cwd=tmp_path)
    pids = asyncio.get_running_loop().create_future()

    async def consume():
        async for msg in proc:
            if not pids.done():
                pids.set_result([int(p) for p in msg.message.split()])

    task = asyncio.create_task(consume())
    tool_pid, child_pid = await asyncio.wait_for(pids, timeout=10)
    assert alive(child_pid)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The child is reparented and reaped by init, give it a moment
    for _ in range(50):
        if not alive(tool_pid) and not alive(child_pid):
            break
        await asyncio.sleep(0.1)

    assert not alive(tool_pid)
    assert not alive(child_pid)
