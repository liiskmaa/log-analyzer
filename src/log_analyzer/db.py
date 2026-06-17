"""PostgreSQL access helpers and the migration runner.

We keep the data layer deliberately thin: short-lived connections, explicit
transactions, and plain SQL. There is no ORM -- the schema is small and the
upserts are easier to reason about as hand-written statements.
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager
from typing import Iterator

import psycopg2
import psycopg2.extensions
from psycopg2.extras import RealDictCursor

log = logging.getLogger(__name__)

# Locate migrations. In a source checkout this is <repo>/migrations; when the
# package is pip-installed (e.g. in a container) set LA_MIGRATIONS_DIR instead.
MIGRATIONS_DIR = os.environ.get("LA_MIGRATIONS_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "migrations"
)


def connect(dsn: str, statement_timeout_ms: int = 30000) -> psycopg2.extensions.connection:
    """Open a new connection with a sane statement timeout."""
    conn = psycopg2.connect(dsn)
    conn.autocommit = False
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = %s", (statement_timeout_ms,))
    conn.commit()
    return conn


@contextmanager
def transaction(conn: psycopg2.extensions.connection) -> Iterator[RealDictCursor]:
    """Run a block in a transaction, committing on success, rolling back on error."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

_MIGRATION_RE = re.compile(r"^(\d+)_.*\.sql$")


def _ensure_migrations_table(conn: psycopg2.extensions.connection) -> None:
    with transaction(conn) as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )


def _applied_versions(conn: psycopg2.extensions.connection) -> set[str]:
    with transaction(conn) as cur:
        cur.execute("SELECT version FROM schema_migrations")
        return {row["version"] for row in cur.fetchall()}


def run_migrations(conn: psycopg2.extensions.connection, migrations_dir: str | None = None) -> list[str]:
    """Apply pending migrations in version order. Returns the versions applied.

    Each migration file runs inside its own transaction together with the
    bookkeeping insert, so applying is atomic and re-running is a no-op.
    """
    migrations_dir = migrations_dir or MIGRATIONS_DIR
    _ensure_migrations_table(conn)
    applied = _applied_versions(conn)

    files = []
    for name in sorted(os.listdir(migrations_dir)):
        m = _MIGRATION_RE.match(name)
        if m:
            files.append((m.group(1), name))

    newly_applied: list[str] = []
    for version, name in files:
        if version in applied:
            continue
        path = os.path.join(migrations_dir, name)
        with open(path, "r", encoding="utf-8") as fh:
            sql = fh.read()
        log.info("Applying migration %s", name)
        with transaction(conn) as cur:
            cur.execute(sql)
            cur.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
            )
        newly_applied.append(version)

    if not newly_applied:
        log.info("No pending migrations")
    return newly_applied
