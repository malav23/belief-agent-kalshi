"""Shared test fixtures, and enforcement of the no-network rule.

CLAUDE.md claims tests never touch the network. This makes that claim real rather
than aspirational: a test that tries to open a socket fails loudly instead of quietly
hitting Kalshi or a news feed.
"""

from __future__ import annotations

import socket

import pytest

from belief_agent import db


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Fail any real socket connection attempt.

    respx and the fixture files intercept above this layer, so a trip here means
    something is genuinely reaching for the network.
    """

    def guard(*args, **kwargs):
        raise RuntimeError(
            "Network access is not allowed in tests. Use a fixture in "
            "tests/fixtures/ or a respx mock."
        )

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)


@pytest.fixture
def conn():
    """An in-memory database with the schema applied."""
    connection = db.connect(":memory:")
    try:
        yield connection
    finally:
        connection.close()
