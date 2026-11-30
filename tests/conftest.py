"""Shared fixtures."""

import re
from pathlib import Path

import pytest

import config

# Every variable config.py reads, taken from its source so new settings are covered automatically.
_CONFIG_SOURCE = Path(config.__file__).read_text(encoding="utf-8")
CONFIG_VARS = sorted(set(re.findall(r'_(?:env|int|float|model)\(\s*"([A-Z0-9_]+)"', _CONFIG_SOURCE)))


@pytest.fixture
def clean_env(monkeypatch):
    """No config variables in the environment, and .env is never loaded.

    Settings.from_env() then sees only what the test sets with monkeypatch.setenv.
    """
    for name in CONFIG_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **kw: False)
    return monkeypatch
