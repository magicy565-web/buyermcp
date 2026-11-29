"""
Postgres access for the product core. Sync psycopg: FastAPI runs sync routes in a thread pool,
and on Vercel each invocation opens one short connection through Neon's pooler.
"""
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def database_url() -> str:
    url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return url


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    """One transaction per block: commits on success, rolls back on error."""
    with psycopg.connect(database_url(), row_factory=dict_row, autocommit=False) as conn:
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def migrate(url: str | None = None) -> list[str]:
    """Apply pending migrations in name order. Never called from a request handler."""
    applied: list[str] = []
    with psycopg.connect(url or database_url(), autocommit=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migration (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {row[0] for row in conn.execute("SELECT name FROM schema_migration").fetchall()}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migration (name) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied
