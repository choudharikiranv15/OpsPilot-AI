"""Shared fixtures for OpsPilot tests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.test_llm import PROVIDER_KEY_VARS, FakeSession

FIXTURES = Path(__file__).parent / "fixtures"
CANARY = "canary-7f3a9c-not-a-real-secret"
APP_MAIN = (
    "import os\n"
    "\n"
    "import redis\n"
    "\n"
    'cache = redis.Redis.from_url(os.environ["REDIS_URL"])\n'
    'DATABASE_URL = os.getenv("DATABASE_URL")\n'
    "\n"
    "\n"
    "def handler(key):\n"
    "    order = cache.get(key)\n"
    "    return order\n"
)


@pytest.fixture
def sample_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the sample project as the working directory, with an isolated home."""
    project = tmp_path / "project"
    shutil.copytree(FIXTURES / "sample_project", project)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(
        "opspilot.memory.MEMORY_FILE", home / ".opspilot_memory.json", raising=False
    )
    monkeypatch.chdir(project)
    return project


def assert_no_canary(*texts: str) -> None:
    for text in texts:
        assert CANARY not in text, "secret canary value leaked into output"


@pytest.fixture
def project(sample_project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Normalise line endings so patch checks behave the same on every OS.
    (sample_project / "app" / "main.py").write_bytes(APP_MAIN.encode())
    for var in PROVIDER_KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPSPILOT_CONFIG_FILE", str(sample_project / "no-config.env"))
    return sample_project


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
    session = FakeSession()
    monkeypatch.setattr("opspilot.llm.make_session", lambda: session)
    return session
