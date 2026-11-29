"""Append-only event log (hash-chained by the database) and the shared error type."""
from typing import Any, Optional

from psycopg.types.json import Jsonb


class AgentError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def record(cur, stream_type: str, stream_id, event_type: str, actor_type: str, actor_id: Optional[str] = None,
           payload: Optional[dict[str, Any]] = None, project_id=None) -> None:
    cur.execute(
        """INSERT INTO event (stream_type, stream_id, project_id, type, actor_type, actor_id, payload, hash)
           VALUES (%s, %s, %s, %s, %s, %s, %s, ''::bytea)""",
        (stream_type, stream_id, project_id, event_type, actor_type, actor_id, Jsonb(payload or {})),
    )
