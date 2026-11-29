"""
Signed pushes to the host site's Worker so the plugin can show an unread badge.
Payload carries the upstream session id and case id only; the Worker maps them to its own visitor.
"""
import json
from typing import Callable, Optional

import httpx

from . import security

MAX_ATTEMPTS = 8


def enqueue_for_project(cur, project_id, kind: str) -> None:
    cur.execute(
        """INSERT INTO site_notification (site_id, session_id, project_id, type)
           SELECT site_id, session_id, id, %s FROM project WHERE id = %s AND site_id IS NOT NULL AND session_id IS NOT NULL""",
        (kind, project_id))


def _post(url: str, body: bytes, signature: str) -> int:
    return httpx.post(url, content=body, timeout=10, headers={"Content-Type": "application/json", "X-Buyermcp-Signature": signature}).status_code


def deliver(conn, post: Optional[Callable[[str, bytes, str], int]] = None, limit: int = 50) -> dict:
    post = post or _post
    delivered = failed = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT n.*, s.webhook_url, s.webhook_secret FROM site_notification n JOIN site s ON s.id = n.site_id
               WHERE n.status = 'pending' AND n.next_attempt_at <= now() ORDER BY n.created_at LIMIT %s
               FOR UPDATE OF n SKIP LOCKED""", (limit,))
        batch = cur.fetchall()
        for item in batch:
            if not item["webhook_url"] or not item["webhook_secret"]:
                cur.execute("UPDATE site_notification SET status = 'delivered', last_error = 'no webhook configured', delivered_at = now() WHERE id = %s", (item["id"],))
                continue
            from .cases import case_view
            status = case_view(cur, item["project_id"])["status"]
            body = json.dumps({"type": item["type"], "session_id": str(item["session_id"]), "case_id": str(item["project_id"]),
                               "status": status, "id": str(item["id"])}, separators=(",", ":")).encode()
            try:
                code = post(item["webhook_url"], body, security.sign_payload(item["webhook_secret"], body))
                ok = 200 <= code < 300
                error = None if ok else f"http_{code}"
            except Exception as exc:
                ok, error = False, type(exc).__name__
            if ok:
                cur.execute("UPDATE site_notification SET status = 'delivered', delivered_at = now(), attempts = attempts + 1 WHERE id = %s", (item["id"],))
                delivered += 1
            else:
                attempts = item["attempts"] + 1
                cur.execute("""UPDATE site_notification SET attempts = %s, last_error = %s, status = %s,
                               next_attempt_at = now() + make_interval(mins => %s) WHERE id = %s""",
                            (attempts, error, "failed" if attempts >= MAX_ATTEMPTS else "pending", min(2 ** attempts, 360), item["id"]))
                failed += 1
    conn.commit()
    return {"delivered": delivered, "failed": failed}
