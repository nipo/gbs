"""Platform abstraction layer for OS-specific build operations.

Provides unified APIs for:
- Pseudo-terminal (PTY) creation and async I/O
- Process tree management (kill process groups/trees)
- Advisory inter-process file locks
- Resource limits of the build
"""

import sys

from ._process_info import ProcessInfo

if sys.platform == "win32":
    from ._windows import PtyProvider, ProcessControl, FileLockPrimitive, wrap_bat_argv
    from ._resources_windows import ResourceConfinement
else:
    from ._unix import PtyProvider, ProcessControl, FileLockPrimitive, wrap_bat_argv
    from ._resources_unix import ResourceConfinement

__all__ = [
    "PtyProvider", "ProcessControl", "FileLockPrimitive", "ProcessInfo",
    "ResourceConfinement", "wrap_bat_argv",
]
