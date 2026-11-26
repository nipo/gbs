"""Unix resource confinement: niceness, and a systemd scope on Linux

Niceness is inherited by every child process. Memory, CPU and I/O limits
need a control group holding gbs and all its descendants: gbs asks the
systemd user manager to move it into a transient scope unit configured
with the limits. Children inherit the control group, and the kernel
accounts their memory together. When the build exceeds its memory
budget, the out-of-memory killer acts inside the scope instead of
anywhere on the machine.

The scope also tracks processes that left the session of gbs, which
are terminated when gbs exits.
"""

from __future__ import annotations
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")
SCOPE_PATTERN = re.compile(r"^gbs-\d+\.scope$")

SYSTEMD_TIMEOUT_SECONDS = 5.0
SCOPE_JOIN_TIMEOUT_SECONDS = 2.0
SWEEP_GRACE_SECONDS = 1.0


def physical_memory() -> int | None:
    """Physical memory size in bytes, None when unknown"""
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError):
        return None


def own_cgroup() -> str | None:
    """Path of the cgroup v2 of this process, relative to the hierarchy root"""
    try:
        with open("/proc/self/cgroup") as f:
            for line in f:
                if line.startswith("0::"):
                    return line[3:].strip()
    except OSError:
        pass
    return None


class ResourceConfinement:
    """Applies resource limits to gbs and its descendants"""

    def __init__(self, logger):
        self.logger = logger
        self.cgroup: Path | None = None
        """Control group gbs created for itself, swept on release"""

    def apply(self, limits) -> None:
        if limits.nice is not None:
            self._renice(limits.nice)

        properties = self._scope_properties(limits)
        if properties and sys.platform.startswith("linux"):
            self._enter_scope(properties)

    def release(self) -> None:
        """Terminate the processes the build left behind in its scope"""
        if self.cgroup is None:
            return
        procs = self.cgroup / "cgroup.procs"
        me = os.getpid()

        def stragglers() -> list[int]:
            try:
                return [int(p) for p in procs.read_text().split() if int(p) != me]
            except (OSError, ValueError):
                return []

        pids = stragglers()
        if not pids:
            return
        self.logger.debug(f"Terminating processes left in the build scope: {pids}")

        for pid in pids:
            self._signal(pid, signal.SIGTERM)
        deadline = time.monotonic() + SWEEP_GRACE_SECONDS
        while pids and time.monotonic() < deadline:
            time.sleep(0.05)
            pids = stragglers()
        for pid in pids:
            self._signal(pid, signal.SIGKILL)

    @staticmethod
    def _signal(pid: int, sig: int) -> None:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _renice(self, nice: int) -> None:
        current = os.getpriority(os.PRIO_PROCESS, 0)
        if nice <= current:
            return
        try:
            os.setpriority(os.PRIO_PROCESS, 0, nice)
        except OSError as e:
            self.logger.debug(f"Cannot set niceness to {nice}: {e}")
            return
        self.logger.debug(f"Niceness set to {nice}")

    def _scope_properties(self, limits) -> list[tuple[str, str, str]]:
        """systemd unit properties, as (name, D-Bus signature, value)"""
        result = []
        memory = physical_memory()
        for name, size in (("MemoryHigh", limits.memory_high),
                           ("MemoryMax", limits.memory_max)):
            if size is None:
                continue
            if size.relative and memory is None:
                self.logger.debug(f"Physical memory unknown, {name} not applied")
                continue
            result.append((name, "t", str(size.resolve(memory or 0))))
        if limits.cpu_weight is not None:
            result.append(("CPUWeight", "t", str(limits.cpu_weight)))
        if limits.io_weight is not None:
            result.append(("IOWeight", "t", str(limits.io_weight)))
        return result

    def _enter_scope(self, limits: list[tuple[str, str, str]]) -> None:
        current = own_cgroup()
        if current is None:
            self.logger.debug("No cgroup v2 hierarchy, resource limits not applied")
            return
        if SCOPE_PATTERN.match(current.rsplit("/", 1)[-1]):
            self.logger.debug(f"Already confined in {current}")
            return

        busctl = shutil.which("busctl")
        has_bus = "DBUS_SESSION_BUS_ADDRESS" in os.environ \
            or "XDG_RUNTIME_DIR" in os.environ
        if busctl is None or not has_bus:
            self.logger.debug("No systemd user manager, resource limits not applied")
            return

        pid = os.getpid()
        unit = f"gbs-{pid}.scope"
        properties = [
            ("Description", "s", "gbs build"),
            ("PIDs", "au", ["1", str(pid)]),
            # The out-of-memory killer picks a tool, gbs reports the failure
            ("OOMPolicy", "s", "continue"),
            ("CollectMode", "s", "inactive-or-failed"),
        ] + limits

        argv = [
            busctl, "--user", "call",
            "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "StartTransientUnit",
            "ssa(sv)a(sa(sv))", unit, "fail", str(len(properties)),
        ]
        for name, signature, value in properties:
            argv += [name, signature]
            argv += value if isinstance(value, list) else [value]
        argv.append("0")

        try:
            result = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=SYSTEMD_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            self.logger.warning(f"Cannot create build scope, resource limits not applied: {e}")
            return
        if result.returncode != 0:
            self.logger.warning(
                f"Cannot create build scope, resource limits not applied: "
                f"{result.stderr.strip()}"
            )
            return

        # The unit starts asynchronously, wait for gbs to be moved in it
        deadline = time.monotonic() + SCOPE_JOIN_TIMEOUT_SECONDS
        while True:
            current = own_cgroup() or ""
            if current.endswith("/" + unit):
                break
            if time.monotonic() > deadline:
                self.logger.warning(f"Build scope {unit} did not start, resource limits not applied")
                return
            time.sleep(0.02)

        self.cgroup = CGROUP_ROOT / current.lstrip("/")
        applied = ", ".join(f"{n}={v}" for n, _, v in limits)
        self.logger.debug(f"Confined in {unit}: {applied}")

        if not (self.cgroup / "memory.max").exists():
            self.logger.debug("Memory controller not delegated, memory limits not enforced")
