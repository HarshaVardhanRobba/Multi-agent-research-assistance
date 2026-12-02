"""Shared fixtures."""

import asyncio
import ipaddress
import re
import socket
from pathlib import Path

import pytest

import config

# ── No network in tests ──────────────────────────────────────────────────
# Loopback stays allowed: asyncio on Windows talks to itself over 127.0.0.1,
# and the optional REAL_REDIS_URL store tests use a local Redis.

_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}


def _is_loopback(host) -> bool:
    if host is None:
        return False
    host = host.decode() if isinstance(host, bytes) else str(host)
    if host in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail any test that tries to reach a non-local host. Tests patch DNS themselves when they need it."""
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_create_connection = asyncio.BaseEventLoop.create_connection

    def guarded_getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            raise NetworkBlocked(f"DNS lookup of {host!r} blocked in tests")
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if not _is_loopback(host):
            raise NetworkBlocked(f"connection to {address!r} blocked in tests")
        return real_connect(self, address)

    async def guarded_create_connection(self, protocol_factory, host=None, *args, **kwargs):
        if host is not None and not _is_loopback(host):
            raise NetworkBlocked(f"connection to {host!r} blocked in tests")
        return await real_create_connection(self, protocol_factory, host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", guarded_create_connection)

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


@pytest.fixture(autouse=True)
def _stop_fake_gateways():
    """Stop any fake gateway (respx router) a test started, so mocks never leak into the next test."""
    yield
    import fakes

    for gateway in list(fakes.ACTIVE):
        gateway.stop()
    fakes.SLEEPS.clear()
