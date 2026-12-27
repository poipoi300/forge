"""Fixtures every test runs under."""

import os

import pytest


@pytest.fixture(autouse=True)
def _own_git_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Git hooks export GIT_DIR, which would point the tests' git commands at the repository being pushed."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
