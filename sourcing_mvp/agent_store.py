"""
Storage for the public-site agent: visitor sessions, transcript, case drafts and
the manual-forwarding outbox. Shares the SQLite file with the sourcing tables.
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4

from .database import db

SESSION_TTL = timedelta(hours=1)
DRAFT_TTL = timedelta(hours=1)
CONFIRM_LOCK = timedelta(seconds=60)

SCHEMA = """
CREATE TABLE IF NOT EXISTS visitor_session (
    id TEXT PRIMARY KEY,
    site_slug TEXT NOT NULL,
    buyer_id TEXT NOT NULL UNIQUE,
    page_url TEXT,
    locale TEXT,
    pending_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_message (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    draft_id TEXT,
    case_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_message_session ON agent_message(session_id, seq);
CREATE TABLE IF NOT EXISTS case_draft (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    page_path TEXT NOT NULL,
    product_json TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    open_questions_json TEXT NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL,
    case_id TEXT UNIQUE,
    idempotency_key_hash TEXT,
    confirm_started_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_case_draft_session ON case_draft(session_id, created_at);
CREATE TABLE IF NOT EXISTS case_quote_link (
    quote_request_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    supplier_id TEXT NOT NULL,
    link TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def init() -> None:
    with db.get_connection() as conn:
        conn.executescript(SCHEMA)
        conn.commit()


def _draft(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    return {
        "id": row["id"], "session_id": row["session_id"], "page_path": row["page_path"],
        "product": json.loads(row["product_json"]), "fields": json.loads(row["fields_json"]),
        "open_questions": json.loads(row["open_questions_json"]), "revision": row["revision"],
        "status": row["status"], "case_id": row["case_id"], "expires_at": row["expires_at"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def create_session(site_slug: str, page_url: str, locale: str) -> dict:
    session_id = str(uuid4())
    created = now()
    record = {
        "id": session_id, "site_slug": site_slug, "buyer_id": f"site:{site_slug}:{uuid4()}",
        "page_url": page_url, "locale": locale, "created_at": iso(created), "expires_at": iso(created + SESSION_TTL),
    }
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO visitor_session (id, site_slug, buyer_id, page_url, locale, created_at, expires_at) VALUES (?,?,?,?,?,?,?)",
            (record["id"], site_slug, record["buyer_id"], page_url, locale, record["created_at"], record["expires_at"]))
        conn.execute("DELETE FROM visitor_session WHERE expires_at < ?", (iso(created - timedelta(days=1)),))
        conn.commit()
    return record


def get_session(site_slug: str, session_id: str) -> Optional[dict]:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM visitor_session WHERE id = ? AND site_slug = ? AND expires_at > ?",
            (session_id, site_slug, iso(now()))).fetchone()
    if row is None:
        return None
    return {**dict(row), "pending": json.loads(row["pending_json"])}


def set_pending(session_id: str, pending: dict) -> None:
    with db.get_connection() as conn:
        conn.execute("UPDATE visitor_session SET pending_json = ? WHERE id = ?", (json.dumps(pending), session_id))
        conn.commit()


def add_message(session_id: str, role: str, kind: str, text: str, draft_id: Optional[str] = None, case_id: Optional[str] = None) -> None:
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO agent_message (session_id, role, kind, text, draft_id, case_id, created_at) VALUES (?,?,?,?,?,?,?)",
            (session_id, role, kind, text, draft_id, case_id, iso(now())))
        conn.commit()


def list_messages(session_id: str) -> list[dict]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT seq, role, kind, text, draft_id, case_id, created_at FROM agent_message WHERE session_id = ? ORDER BY seq LIMIT 200",
            (session_id,)).fetchall()
    return [dict(row) for row in rows]


def get_draft(draft_id: str, session_id: str) -> Optional[dict]:
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM case_draft WHERE id = ? AND session_id = ?", (draft_id, session_id)).fetchone()
    return _draft(row)


def get_draft_by_case(case_id: str, session_id: str) -> Optional[dict]:
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM case_draft WHERE case_id = ? AND session_id = ?", (case_id, session_id)).fetchone()
    return _draft(row)


def list_drafts(session_id: str) -> list[dict]:
    with db.get_connection() as conn:
        rows = conn.execute("SELECT * FROM case_draft WHERE session_id = ? ORDER BY created_at", (session_id,)).fetchall()
    return [_draft(row) for row in rows]


def open_draft(session_id: str) -> Optional[dict]:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM case_draft WHERE session_id = ? AND status = 'open' AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
            (session_id, iso(now()))).fetchone()
    return _draft(row)


def create_draft(session_id: str, page_path: str, product: dict, fields: dict, open_questions: list[dict]) -> dict:
    """A new draft replaces whatever draft was still open for this session."""
    stamp = now()
    draft_id = str(uuid4())
    with db.get_connection() as conn:
        conn.execute("UPDATE case_draft SET status = 'superseded', updated_at = ? WHERE session_id = ? AND status = 'open'",
                     (iso(stamp), session_id))
        conn.execute(
            """INSERT INTO case_draft (id, session_id, page_path, product_json, fields_json, open_questions_json,
               revision, status, created_at, updated_at, expires_at) VALUES (?,?,?,?,?,?,1,'open',?,?,?)""",
            (draft_id, session_id, page_path, json.dumps(product), json.dumps(fields), json.dumps(open_questions),
             iso(stamp), iso(stamp), iso(stamp + DRAFT_TTL)))
        conn.commit()
    return get_draft(draft_id, session_id)


def edit_draft(draft_id: str, session_id: str, revision: int, fields: dict) -> str:
    """Returns 'ok', or the reason the edit was refused."""
    stamp = now()
    with db.get_connection() as conn:
        cursor = conn.execute(
            """UPDATE case_draft SET fields_json = ?, revision = revision + 1, updated_at = ?, expires_at = ?
               WHERE id = ? AND session_id = ? AND status = 'open' AND revision = ? AND expires_at > ?""",
            (json.dumps(fields), iso(stamp), iso(stamp + DRAFT_TTL), draft_id, session_id, revision, iso(stamp)))
        conn.commit()
        return "ok" if cursor.rowcount == 1 else "refused"


def claim_confirmation(draft_id: str, session_id: str, revision: int, key_hash: str) -> bool:
    """Atomically move an open draft to 'confirming'. Only one caller can win."""
    stamp = now()
    with db.get_connection() as conn:
        cursor = conn.execute(
            """UPDATE case_draft SET status = 'confirming', confirm_started_at = ?, idempotency_key_hash = ?
               WHERE id = ? AND session_id = ? AND revision = ? AND expires_at > ?
                 AND (status = 'open' OR (status = 'confirming' AND confirm_started_at < ?))""",
            (iso(stamp), key_hash, draft_id, session_id, revision, iso(stamp), iso(stamp - CONFIRM_LOCK)))
        conn.commit()
        return cursor.rowcount == 1


def finish_confirmation(draft_id: str, case_id: str) -> None:
    with db.get_connection() as conn:
        conn.execute("UPDATE case_draft SET status = 'confirmed', case_id = ?, updated_at = ? WHERE id = ?",
                     (case_id, iso(now()), draft_id))
        conn.commit()


def release_confirmation(draft_id: str) -> None:
    with db.get_connection() as conn:
        conn.execute("UPDATE case_draft SET status = 'open' WHERE id = ? AND status = 'confirming'", (draft_id,))
        conn.commit()


def save_quote_link(quote_request_id: str, case_id: str, supplier_id: str, link: str) -> None:
    with db.get_connection() as conn:
        conn.execute("INSERT OR REPLACE INTO case_quote_link VALUES (?,?,?,?,?)",
                     (quote_request_id, case_id, supplier_id, link, iso(now())))
        conn.commit()


def quote_links(case_id: str) -> list[dict]:
    with db.get_connection() as conn:
        rows = conn.execute("SELECT quote_request_id, supplier_id, link FROM case_quote_link WHERE case_id = ?", (case_id,)).fetchall()
    return [dict(row) for row in rows]
