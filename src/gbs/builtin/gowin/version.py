"""Gowin EDA suite version detection

gw_sh has no command reporting its version, but the GowinSynthesis
binary shipped alongside it prints it with ``-v``, without needing a
license or a project:

- up to 1.9.8: ``Production version "GowinSynthesis V1.9.8.03"``
- from 1.9.12: ``Tool Version "V1.9.12.04"``

The version is that of the install, not of the user-chosen tool variant
name, so it stays correct whatever the configuration calls it.
"""

from __future__ import annotations

import functools
import platform
import re
import subprocess
from pathlib import Path

__all__ = ["GowinVersion", "gowin_env", "detect_gowin_version"]

_VERSION_RE = re.compile(r'\bV(?P<version>[0-9]+(?:\.[0-9]+)+)\b')


class GowinVersion(tuple):
    """A Gowin suite version, comparable as a tuple of integers.

    ``GowinVersion.parse("V1.9.8.03") == (1, 9, 8, 3)``, so
    ``version < (1, 9, 12)`` works as expected. Gowin drops a trailing
    service-pack number on initial releases (``V1.9.12``), which then
    sorts before its service packs (``V1.9.12.04``).
    """

    @classmethod
    def parse(cls, text: str) -> "GowinVersion":
        text = text.strip()
        if text[:1] in "vV":
            text = text[1:]
        return cls(int(part) for part in text.split("."))

    def __str__(self) -> str:
        head = ".".join(str(part) for part in self[:3])
        tail = "".join(f".{part:02d}" for part in self[3:])
        return f"V{head}{tail}"


def gowin_env(gowin_path: Path) -> dict[str, str]:
    """Environment running Gowin IDE binaries headless.

    Callers merge the tool's configured `env` over it.
    """
    gw_lib = str(Path(gowin_path) / "IDE" / "lib")
    system = platform.system()
    if system == "Darwin":
        return {"DYLD_LIBRARY_PATH": gw_lib, "QT_QPA_PLATFORM": "offscreen"}
    if system == "Linux":
        return {"LD_LIBRARY_PATH": gw_lib, "QT_QPA_PLATFORM": "minimal",
                "DISPLAY": ""}
    return {}


def detect_gowin_version(gowin_path: Path,
                         tool_env: dict[str, str] | None = None
                         ) -> GowinVersion | None:
    """Version of the Gowin install rooted at `gowin_path`.

    Returns None when GowinSynthesis is missing, fails to start, or
    prints nothing that looks like a version.
    """
    return _detect(str(gowin_path), tuple(sorted((tool_env or {}).items())))


@functools.lru_cache(maxsize=None)
def _detect(gowin_path: str, tool_env: tuple) -> GowinVersion | None:
    import os
    from ...utils import resolve_tool_exe

    try:
        exe = resolve_tool_exe(Path(gowin_path) / "IDE" / "bin" / "GowinSynthesis")
    except FileNotFoundError:
        return None

    env = dict(os.environ)
    env.update(gowin_env(Path(gowin_path)))
    env.update({k: str(v) for k, v in tool_env})

    try:
        result = subprocess.run(
            [str(exe), "-v"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    # The exit status is not meaningful: some releases abort while
    # tearing down Qt after printing their version.
    for line in result.stdout.splitlines():
        if "version" not in line.lower():
            continue
        match = _VERSION_RE.search(line)
        if match:
            return GowinVersion.parse(match.group("version"))
    return None
