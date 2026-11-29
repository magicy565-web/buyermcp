"""
Supplier matching against the registry. Every reason and caveat comes from stored data:
categories, MOQ, verification checks, contacts and dispatch history. Nothing is invented.
"""
import re
from typing import Any, Optional

from . import settings

LEVEL_TEXT = {
    0: "No verification checks on file yet",
    1: "Business registration checked",
    2: "Contact verified by call-back",
    3: "Certificates on file",
    4: "Factory audit or approved sample",
}

_WORD = re.compile(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}")


def infer_categories(cur, text: str) -> list[str]:
    cur.execute(
        "SELECT slug FROM category WHERE EXISTS (SELECT 1 FROM unnest(keywords) k WHERE %s ILIKE '%%' || k || '%%') ORDER BY slug",
        (text,),
    )
    return [row["slug"] for row in cur.fetchall()]


def _tsquery(text: str) -> str:
    words = sorted({word for word in _WORD.findall(text.lower())})[:12]
    return " | ".join(words)


def find(cur, product: dict, fields: dict, limit: int = 3) -> tuple[list[str], list[dict[str, Any]]]:
    text = " ".join(filter(None, [product.get("name"), product.get("title"), fields.get("application")]))
    categories = infer_categories(cur, text)
    query = _tsquery(text)
    cur.execute(
        """
        WITH levels AS (
          SELECT supplier_id, max(level_granted) AS level FROM supplier_verification
          WHERE result = 'pass' AND (expires_at IS NULL OR expires_at > now()) GROUP BY supplier_id),
        history AS (
          SELECT supplier_id,
                 count(*) FILTER (WHERE status IN ('sent','opened','responded','declined','expired')) AS sent,
                 count(*) FILTER (WHERE status = 'responded') AS responded
          FROM rfq_dispatch GROUP BY supplier_id),
        docs AS (
          SELECT s.*, to_tsvector('simple', coalesce(s.name_en,'') || ' ' || s.legal_name_zh || ' ' ||
                 coalesce(s.business_scope,'') || ' ' || array_to_string(s.categories, ' ')) AS doc
          FROM supplier s WHERE s.status = 'active' AND (%(fixtures)s OR NOT s.is_fixture))
        SELECT d.id, d.public_id, coalesce(d.name_en, d.legal_name_zh) AS name, d.categories, d.moq_min, d.moq_unit,
               coalesce(l.level, 0) AS level, coalesce(h.sent, 0) AS sent, coalesce(h.responded, 0) AS responded,
               CASE WHEN %(q)s = '' THEN 0 ELSE ts_rank(d.doc, to_tsquery('simple', %(q)s)) END AS rank,
               EXISTS (SELECT 1 FROM supplier_contact c WHERE c.supplier_id = d.id AND c.email IS NOT NULL) AS has_email
        FROM docs d LEFT JOIN levels l ON l.supplier_id = d.id LEFT JOIN history h ON h.supplier_id = d.id
        WHERE d.public_id = %(public_id)s OR d.categories && %(cats)s::text[]
           OR (%(q)s <> '' AND d.doc @@ to_tsquery('simple', %(q)s))
        """,
        {"fixtures": settings.fixtures_allowed(), "q": query, "public_id": product.get("supplier_id") or "", "cats": categories},
    )
    scored = []
    for row in cur.fetchall():
        score, reasons, caveats = 0.0, [], []
        if product.get("supplier_id") and row["public_id"] == product["supplier_id"]:
            score += 0.5
            reasons.append("The supplier named in the article you read")
        shared = [c for c in row["categories"] if c in categories]
        if shared:
            score += 0.3
            reasons.append("Covers " + ", ".join(shared).replace("_", " "))
        score += min(float(row["rank"]), 0.2)
        moq: Optional[float] = float(row["moq_min"]) if row["moq_min"] is not None else None
        if moq is not None and row["moq_unit"] == fields.get("unit"):
            if moq <= float(fields["quantity"]):
                score += 0.1
                reasons.append(f"Minimum order from {moq:g} {row['moq_unit']}")
            else:
                caveats.append(f"Minimum order is {moq:g} {row['moq_unit']}, above your {fields['quantity']:g}")
        else:
            caveats.append("Minimum order not on file for this unit")
        score += 0.05 * row["level"]
        reasons.append(LEVEL_TEXT[row["level"]]) if row["level"] else caveats.append(LEVEL_TEXT[0])
        if row["sent"]:
            score += 0.1 * row["responded"] / row["sent"]
        else:
            caveats.append("No response history with us yet")
        if not row["has_email"]:
            caveats.append("No email contact on file; the desk must add one before sending")
        scored.append({"supplier_id": str(row["id"]), "name": row["name"], "score": round(score, 3),
                       "level": row["level"], "reasons": reasons, "caveats": caveats})
    scored.sort(key=lambda item: -item["score"])
    return categories, scored[:limit]
