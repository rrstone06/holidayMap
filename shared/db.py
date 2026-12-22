"""Postgres connections. Autocommit everywhere; units of work use `with conn.transaction()`."""
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from shared import config

_pool: ConnectionPool | None = None


def _kwargs() -> dict:
    return {"autocommit": True, "row_factory": dict_row, "options": f"-c timezone={config.timezone()}"}


def connect() -> psycopg.Connection:
    return psycopg.connect(config.require("DATABASE_URL"), **_kwargs())


def open_pool() -> None:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(config.require("DATABASE_URL"), kwargs=_kwargs(), min_size=1, max_size=10,
                               check=ConnectionPool.check_connection, open=True)


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def connection():
    open_pool()
    with _pool.connection() as conn:
        yield conn


@contextmanager
def public_connection():
    """Read-only transaction as hm_public, which can select only the public views."""
    with connection() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL ROLE hm_public")
        yield conn


def setting(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    if row is None:
        raise RuntimeError(f"settings.{key} is missing")
    return row["value"]


@contextmanager
def advisory_lock(conn, name: str):
    """Yields False when another process holds the lock."""
    got = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS ok", (name,)).fetchone()["ok"]
    try:
        yield got
    finally:
        if got:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (name,))
