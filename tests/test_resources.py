"""Tests for build resource limits"""

import os
import subprocess
import sys
import textwrap

import pytest

from gbs.build.resources import MemorySize, ResourceLimits, ResourceLimitsError
from gbs.config.model import ConfigError, GBSConfig


class TestMemorySize:
    @pytest.mark.parametrize("text, physical, expected", [
        (1024, 0, 1024),
        ("512M", 0, 512 << 20),
        ("1.5g", 0, 3 << 29),
        ("80%", 1000, 800),
        (" 25 % ", 1000, 250),
    ])
    def test_parse(self, text, physical, expected):
        assert MemorySize.parse(text).resolve(physical) == expected

    @pytest.mark.parametrize("text", ["lots", "12Q", "0%", "150%", True, "-1G"])
    def test_invalid(self, text):
        with pytest.raises(ResourceLimitsError):
            MemorySize.parse(text)


class TestResourceLimits:
    def test_defaults_kept_for_absent_keys(self):
        limits = ResourceLimits.from_config({"nice": 5, "memory_max": None})
        assert limits.nice == 5
        assert limits.memory_max is None
        assert limits.memory_high == ResourceLimits().memory_high
        assert limits.cpu_weight == ResourceLimits().cpu_weight

    @pytest.mark.parametrize("data", [
        {"nice": 20},
        {"cpu_weight": 0},
        {"io_weight": "high"},
        {"swap": "1G"},
    ])
    def test_invalid(self, data):
        with pytest.raises(ResourceLimitsError):
            ResourceLimits.from_config(data)


class TestConfig:
    def write(self, path, text):
        path.write_text(textwrap.dedent(text))
        return path

    def test_merge_per_limit(self, tmp_path):
        user = GBSConfig._parse_config_file(self.write(tmp_path / "user.yaml", """
            resources:
              nice: 5
              memory_max: 16G
        """))
        tree = GBSConfig._parse_config_file(self.write(tmp_path / "tree.yaml", """
            resources:
              memory_max: null
        """))
        limits = GBSConfig._merge_configs(user, tree).resource_limits
        assert limits.nice == 5
        assert limits.memory_max is None

    def test_invalid_rejected(self, tmp_path):
        path = self.write(tmp_path / "bad.yaml", """
            resources:
              memory_high: plenty
        """)
        with pytest.raises(ConfigError, match="memory_high"):
            GBSConfig._parse_config_file(path)


@pytest.mark.skipif(sys.platform == "win32", reason="Unix confinement")
class TestUnixConfinement:
    def confinement(self):
        from gbs.build.platform._resources_unix import ResourceConfinement
        from gbs import logging
        return ResourceConfinement(logging.get_logger("test"))

    def test_scope_request(self, monkeypatch):
        from gbs.build.platform import _resources_unix as mod

        calls = []
        cgroups = iter(["/user.slice/app.slice/term.scope",
                        "/user.slice/app.slice/term.scope",
                        f"/user.slice/app.slice/gbs-{os.getpid()}.scope"])

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(mod, "own_cgroup", lambda: next(cgroups))
        monkeypatch.setattr(mod, "physical_memory", lambda: 1000)
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/busctl")
        monkeypatch.setattr(mod.subprocess, "run", run)
        monkeypatch.setattr(mod.sys, "platform", "linux")
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")

        c = self.confinement()
        c.apply(ResourceLimits(nice=None, cpu_weight=None, io_weight=7))

        argv, = calls
        unit = f"gbs-{os.getpid()}.scope"
        assert argv[argv.index("StartTransientUnit") + 2:] == [
            unit, "fail", "7",
            "Description", "s", "gbs build",
            "PIDs", "au", "1", str(os.getpid()),
            "OOMPolicy", "s", "continue",
            "CollectMode", "s", "inactive-or-failed",
            "MemoryHigh", "t", "800",
            "MemoryMax", "t", "900",
            "IOWeight", "t", "7",
            "0",
        ]
        assert c.cgroup.name == unit

    def test_nested_gbs_keeps_parent_scope(self, monkeypatch):
        from gbs.build.platform import _resources_unix as mod

        monkeypatch.setattr(mod, "own_cgroup", lambda: "/app.slice/gbs-12.scope")
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: pytest.fail("called"))
        monkeypatch.setattr(mod.sys, "platform", "linux")

        c = self.confinement()
        c.apply(ResourceLimits(nice=None))
        assert c.cgroup is None

    def test_release_kills_stragglers(self, tmp_path):
        straggler = subprocess.Popen(
            [sys.executable, "-c",
             "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             "time.sleep(60)"])
        try:
            (tmp_path / "cgroup.procs").write_text(f"{os.getpid()}\n{straggler.pid}\n")
            c = self.confinement()
            c.cgroup = tmp_path
            c.release()
            assert straggler.wait(timeout=5) < 0
        finally:
            straggler.kill()
