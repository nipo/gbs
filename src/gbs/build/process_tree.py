"""Termination of a tool process together with its descendants"""

from __future__ import annotations
import asyncio

from .platform import ProcessControl

__all__ = ["terminate_process_tree"]

TERMINATE_GRACE_SECONDS = 3.0


async def terminate_process_tree(
        process,
        grace: float | None = None,
) -> None:
    """Terminate a process and all its descendants

    The whole tree is asked to terminate, given `grace` seconds to
    comply, then killed. The forced kill always happens, even when the
    process itself exited in time: a descendant ignoring the polite
    request would otherwise survive.

    Args:
        process: asyncio-style process started with
                 ProcessControl.subprocess_extra_kwargs(), exposing
                 `pid` and an awaitable `wait()`
        grace: Seconds to wait between the polite request and the kill,
               TERMINATE_GRACE_SECONDS by default
    """
    if grace is None:
        grace = TERMINATE_GRACE_SECONDS

    ProcessControl.kill_process_tree(process.pid)
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
    except TimeoutError:
        pass

    ProcessControl.kill_process_tree(process.pid, force=True)
    await process.wait()
