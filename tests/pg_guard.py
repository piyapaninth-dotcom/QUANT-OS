"""Fail-closed check of TEST_POSTGRES_URL, run BEFORE any fixture downgrades (drops) the database.

Loopback alone proves nothing (a production database can listen on localhost), so the target must also be named by an
explicit marker: TEST_POSTGRES_DISPOSABLE must equal "wipe-<database name>". CI=true is NOT accepted instead of it.
Messages never contain the URL, so no credentials leak. Pure string checks: no connection is ever made.
"""
import re
from collections.abc import Mapping

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
NAME = re.compile(r"^(ci|test_[a-z0-9_]{1,40})$")  # a name alone is never proof; it only narrows the marker
DRIVERS = {"postgresql+psycopg", "postgresql"}


class UnsafeTestDatabase(Exception):
    """The test database target was refused (reason only, never the URL)."""


def validate_test_postgres_url(url: str | None, env: Mapping[str, str]) -> str:
    """Return `url` when it is a loopback, explicitly authorised, disposable test database; else raise."""
    if not url or not url.strip():
        raise UnsafeTestDatabase("TEST_POSTGRES_URL is missing")
    if "," in url or "%2C" in url.lower():
        raise UnsafeTestDatabase("several hosts are not allowed")
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):
        raise UnsafeTestDatabase("TEST_POSTGRES_URL is malformed") from None
    if parsed.drivername not in DRIVERS:
        raise UnsafeTestDatabase("only postgresql / postgresql+psycopg URLs are accepted")
    host = parsed.host
    if not host or host.startswith("/") or "@" in host:
        raise UnsafeTestDatabase("an explicit TCP host is required (no unix socket, no default host)")
    if host not in LOOPBACK:
        raise UnsafeTestDatabase("the database host must be loopback")
    if parsed.query:
        raise UnsafeTestDatabase("connection parameters (host overrides, service, options...) are not allowed")
    name = parsed.database or ""
    if not NAME.fullmatch(name):
        raise UnsafeTestDatabase("the database name is not an accepted test name (ci or test_*)")
    if env.get("TEST_POSTGRES_DISPOSABLE") != f"wipe-{name}":
        raise UnsafeTestDatabase("missing disposable-database authorisation (TEST_POSTGRES_DISPOSABLE=wipe-<name>)")
    return url
