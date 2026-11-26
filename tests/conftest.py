"""Shared test fixtures"""

import pytest


@pytest.fixture(autouse=True)
def no_resource_confinement(monkeypatch):
    """Keep the CLI from renicing the test runner or moving it into a
    systemd scope, which would outlive the test that triggered it."""
    monkeypatch.setattr("gbs.build.resources.confine", lambda limits: None)
