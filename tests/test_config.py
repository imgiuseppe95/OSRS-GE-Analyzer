"""Configuration and local .env loading tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src import config
from src.config import load_local_dotenv

PLACEHOLDER_CONTACT_UA = (
    "OSRS-GE-Capstone-Analyzer/1.0 (contact: <your-email-or-profile-url>)"
)


def test_default_user_agent_uses_placeholder_not_personal_contact() -> None:
    assert config.DEFAULT_USER_AGENT == PLACEHOLDER_CONTACT_UA
    assert "local-dev" not in config.DEFAULT_USER_AGENT
    assert "contact: " in config.DEFAULT_USER_AGENT
    assert "<your-email-or-profile-url>" in config.DEFAULT_USER_AGENT


def test_load_local_dotenv_loads_values_and_preserves_exported_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OSRS_GE_TEST_NEW", raising=False)
    monkeypatch.delenv("OSRS_GE_TEST_SINGLE", raising=False)
    monkeypatch.setenv("OSRS_GE_TEST_EXPORTED", "from-shell")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# local overrides\n"
        'OSRS_GE_TEST_NEW="OSRS-GE-Analyzer/1.0 (contact: test@example.com)"\n'
        "export OSRS_GE_TEST_EXPORTED=from-file\n"
        "OSRS_GE_TEST_SINGLE='single quoted value'\n"
        "NOT A VALID LINE\n"
        "1INVALID_KEY=ignored\n",
        encoding="utf-8",
    )

    load_local_dotenv(env_file)

    assert (
        os.environ["OSRS_GE_TEST_NEW"]
        == "OSRS-GE-Analyzer/1.0 (contact: test@example.com)"
    )
    # An explicitly exported variable must win over the .env file.
    assert os.environ["OSRS_GE_TEST_EXPORTED"] == "from-shell"
    assert os.environ["OSRS_GE_TEST_SINGLE"] == "single quoted value"
    assert "1INVALID_KEY" not in os.environ


def test_load_local_dotenv_ignores_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OSRS_GE_TEST_MISSING", raising=False)
    load_local_dotenv(tmp_path / "does-not-exist.env")
    assert "OSRS_GE_TEST_MISSING" not in os.environ
