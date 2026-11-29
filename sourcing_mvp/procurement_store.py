"""Transactional schema upgrades for the agent procurement service.

The legacy quote portal and the new agent path share sourcing_case. This module
does not import database.py, whose legacy singleton opens a default database.
"""
import json
import sqlite3


CASE_SQL = """
CREATE TABLE IF NOT EXISTS sourcing_case (
    id TEXT PRIMARY KEY, buyer_id TEXT NOT NULL, initial_query TEXT NOT NULL,
    product_description TEXT, requirements TEXT, status TEXT NOT NULL,
    discovered_suppliers TEXT, message_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    agent_matches TEXT NOT NULL DEFAULT '[]', discovery_id TEXT
)
"""

INQUIRY_SQL = """
CREATE TABLE {table} (
    id TEXT PRIMARY KEY, case_id TEXT NOT NULL,
    case_version INTEGER NOT NULL CHECK(case_version >= 1),
    agent_id TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity > 0),
    request_payload TEXT NOT NULL, agent_binding TEXT,
    status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT -1,
    remote_result TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(case_id, agent_id, case_version),
    FOREIGN KEY(case_id) REFERENCES sourcing_case(id)
)
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":"))


def _exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def initialize(conn):
    """Upgrade atomically. A conflicting case aborts without changing old data."""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(CASE_SQL)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sourcing_case)")}
    for name, definition in (
        ("version", "INTEGER NOT NULL DEFAULT 1"),
        ("agent_matches", "TEXT NOT NULL DEFAULT '[]'"),
        ("discovery_id", "TEXT"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE sourcing_case ADD COLUMN {name} {definition}")

    old_cases = []
    if _exists(conn, "merchant_agent_case"):
        old_cases = conn.execute("SELECT * FROM merchant_agent_case").fetchall()
        for old in old_cases:
            existing = conn.execute("SELECT * FROM sourcing_case WHERE id=?", (old["id"],)).fetchone()
            if existing:
                intent = existing["product_description"] or existing["initial_query"]
                if (existing["buyer_id"] != old["buyer_id"] or intent != old["intent"]
                        or json.loads(existing["requirements"] or "{}") != json.loads(old["requirements"])):
                    raise ValueError("Conflicting sourcing_case during migration; old records preserved")
                conn.execute("UPDATE sourcing_case SET agent_matches=? WHERE id=?",
                             (old["matches"], old["id"]))
            else:
                conn.execute("""INSERT INTO sourcing_case
                    (id,buyer_id,initial_query,product_description,requirements,status,
                     discovered_suppliers,created_at,updated_at,agent_matches)
                    VALUES (?,?,?,?,?,'discovering','[]',?,?,?)""",
                    (old["id"], old["buyer_id"], old["intent"], old["intent"],
                     old["requirements"], old["created_at"], old["created_at"], old["matches"]))

    if _exists(conn, "merchant_agent_inquiry"):
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(merchant_agent_inquiry)")}
        if "request_payload" not in columns:
            conn.execute(INQUIRY_SQL.format(table="merchant_agent_inquiry_next"))
            for row in conn.execute("SELECT * FROM merchant_agent_inquiry").fetchall():
                case = conn.execute("SELECT * FROM sourcing_case WHERE id=?", (row["case_id"],)).fetchone()
                if case is None:
                    raise ValueError("Orphaned merchant inquiry; migration aborted")
                payload = {"case_id": case["id"], "product_description": case["product_description"],
                           "requirements": json.loads(case["requirements"] or "{}"),
                           "quantity": row["quantity"]}
                conn.execute("""INSERT INTO merchant_agent_inquiry_next
                    (id,case_id,case_version,agent_id,quantity,request_payload,status,revision,
                     remote_result,created_at,updated_at) VALUES (?,?,1,?,?,?,?,?,?,?,?)""",
                    (row["id"], row["case_id"], row["agent_id"], row["quantity"], encode(payload),
                     row["status"], row["revision"], row["remote_result"], row["created_at"], row["updated_at"]))
            conn.execute("DROP TABLE merchant_agent_inquiry")
            conn.execute("ALTER TABLE merchant_agent_inquiry_next RENAME TO merchant_agent_inquiry")
    else:
        conn.execute(INQUIRY_SQL.format(table="merchant_agent_inquiry"))

    conn.execute("""CREATE TABLE IF NOT EXISTS merchant_agent_snapshot (
        inquiry_id TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
        remote_result TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(inquiry_id,revision),
        FOREIGN KEY(inquiry_id) REFERENCES merchant_agent_inquiry(id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS procurement_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, inquiry_id TEXT,
        event_type TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL,
        FOREIGN KEY(case_id) REFERENCES sourcing_case(id),
        FOREIGN KEY(inquiry_id) REFERENCES merchant_agent_inquiry(id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS merchant_agent_discovery (
        id TEXT PRIMARY KEY, case_id TEXT NOT NULL, case_version INTEGER NOT NULL,
        status TEXT NOT NULL, results TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, completed_at TEXT,
        FOREIGN KEY(case_id) REFERENCES sourcing_case(id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS sourcing_case_idempotency (
        buyer_id TEXT NOT NULL, key TEXT NOT NULL, case_id TEXT NOT NULL,
        payload TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(buyer_id,key), FOREIGN KEY(case_id) REFERENCES sourcing_case(id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sourcing_case_buyer ON sourcing_case(buyer_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_inquiry_case ON merchant_agent_inquiry(case_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_procurement_event_case ON procurement_event(case_id,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_discovery_case ON merchant_agent_discovery(case_id)")
    # The former service retained only its latest snapshot; preserve precisely
    # that evidence without pretending earlier revisions can be recovered.
    if old_cases:
        conn.execute("""INSERT OR IGNORE INTO merchant_agent_snapshot
            SELECT id,revision,status,remote_result,updated_at FROM merchant_agent_inquiry
            WHERE revision>=0 AND remote_result IS NOT NULL""")
        for old in old_cases:
            conn.execute("""INSERT INTO procurement_event
                (case_id,event_type,data,created_at) VALUES (?,'case_migrated',?,?)""",
                (old["id"], encode({"source": "merchant_agent_case", "historical_consent": "not_recorded"}),
                 old["created_at"]))
    if _exists(conn, "merchant_agent_case"):
        conn.execute("DROP TABLE merchant_agent_case")
    violations = conn.execute("PRAGMA foreign_key_check(merchant_agent_inquiry)").fetchall()
    if violations:
        raise sqlite3.IntegrityError("Merchant inquiry foreign key migration failed")
