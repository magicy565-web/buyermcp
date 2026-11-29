"""Supplier registry: CSV/JSON import keyed by the public id Buyersite publishes, and verification checks."""
import csv
import io
from decimal import Decimal, InvalidOperation
from typing import Iterable

from psycopg.types.json import Jsonb

from .events import AgentError, record

CHECKS = {"business_registry": 1, "phone_callback": 2, "wecom_contact": 2, "certificate": 3, "factory_audit": 4, "sample_confirmed": 4, "sanctions_screening": 1}
COLUMNS = ("public_id", "legal_name_zh", "name_en", "categories", "moq_min", "moq_unit", "province", "city",
           "export_regions", "business_scope", "contact_name", "contact_email", "contact_phone", "is_fixture")


def _split(value: str) -> list[str]:
    return [part.strip().lower() for part in (value or "").replace(",", ";").split(";") if part.strip()]


def parse_csv(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


def import_rows(cur, rows: Iterable[dict], operator: str) -> dict:
    created = updated = 0
    for index, raw in enumerate(rows, start=1):
        row = {key: (raw.get(key) or "").strip() for key in COLUMNS}
        if not row["public_id"] or not row["legal_name_zh"]:
            raise AgentError(422, "INVALID_ROW", f"Row {index}: public_id and legal_name_zh are required.")
        try:
            moq = Decimal(row["moq_min"]) if row["moq_min"] else None
        except InvalidOperation:
            raise AgentError(422, "INVALID_ROW", f"Row {index}: moq_min must be a number.")
        values = (row["legal_name_zh"], row["name_en"] or None, _split(row["categories"]), moq, row["moq_unit"] or None,
                  row["province"] or None, row["city"] or None, _split(row["export_regions"]), row["business_scope"] or None,
                  row["is_fixture"].lower() in ("1", "true", "yes"))
        cur.execute(
            """INSERT INTO supplier (public_id, legal_name_zh, name_en, categories, moq_min, moq_unit, province, city, export_regions,
                                     business_scope, is_fixture)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (public_id) DO UPDATE SET legal_name_zh = EXCLUDED.legal_name_zh, name_en = EXCLUDED.name_en,
                 categories = EXCLUDED.categories, moq_min = EXCLUDED.moq_min, moq_unit = EXCLUDED.moq_unit,
                 province = EXCLUDED.province, city = EXCLUDED.city, export_regions = EXCLUDED.export_regions,
                 business_scope = EXCLUDED.business_scope, is_fixture = EXCLUDED.is_fixture
               RETURNING id, (xmax = 0) AS inserted""",
            (row["public_id"], *values))
        result = cur.fetchone()
        created += 1 if result["inserted"] else 0
        updated += 0 if result["inserted"] else 1
        if row["contact_email"]:
            cur.execute("SELECT id FROM supplier_contact WHERE supplier_id = %s AND lower(email) = lower(%s)", (result["id"], row["contact_email"]))
            if cur.fetchone() is None:
                cur.execute("""INSERT INTO supplier_contact (supplier_id, name, email, phone, preferred_channel)
                               VALUES (%s, %s, %s, %s, 'email')""",
                            (result["id"], row["contact_name"] or row["name_en"] or row["legal_name_zh"], row["contact_email"], row["contact_phone"] or None))
        record(cur, "supplier", result["id"], "supplier.created" if result["inserted"] else "supplier.updated", "operator", operator,
               {"public_id": row["public_id"]})
    return {"created": created, "updated": updated}


def add_check(cur, supplier_id: str, check_type: str, result: str, note: str, operator: str) -> None:
    if check_type not in CHECKS or result not in ("pass", "fail", "inconclusive"):
        raise AgentError(422, "INVALID_CHECK", "Choose a check and a result.")
    cur.execute(
        """INSERT INTO supplier_verification (supplier_id, check_type, result, level_granted, detail, verified_by)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (supplier_id, check_type, result, CHECKS[check_type] if result == "pass" else 0, Jsonb({"note": note[:1000]}), operator))
    record(cur, "supplier", supplier_id, "supplier.verified" if result == "pass" else "supplier.check_failed", "operator", operator,
           {"check": check_type, "result": result})
