"""
Requirement extraction for the public-site agent.

Rules always run. When BUYERMCP_MODEL_BASE_URL, BUYERMCP_MODEL_API_KEY and
BUYERMCP_MODEL_NAME are set, an OpenAI-compatible model refines the result.
The model can only fill the fields below; it never touches prices, lead times or
supplier status.
"""
import json
import os
import re
from typing import Any, Optional

UNITS = {
    "m": "m", "meter": "m", "meters": "m", "metre": "m", "metres": "m", "米": "m",
    "yd": "yd", "yds": "yd", "yard": "yd", "yards": "yd",
    "kg": "kg", "公斤": "kg",
    "pcs": "pcs", "piece": "pcs", "pieces": "pcs", "件": "pcs",
    "unit": "units", "units": "units",
    "set": "sets", "sets": "sets", "套": "sets",
    "roll": "rolls", "rolls": "rolls", "卷": "rolls",
    "sqm": "sqm", "m2": "sqm", "㎡": "sqm",
}
ALLOWED_UNITS = tuple(sorted(set(UNITS.values())))

_QUANTITY = re.compile(
    r"(?P<value>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>meters?|metres?|yards?|yds?|yd|kg|sqm|m2|pieces?|pcs|units?|sets?|rolls?|m|米|公斤|件|套|卷|㎡)(?![a-z])",
    re.I,
)
_DESTINATION = [
    re.compile(r"(?:deliver(?:ed|y)?|ship(?:ped|ping)?|send)\s+to\s+(?P<v>[^,.;!?\n]{2,60})", re.I),
    re.compile(r"(?:送到|送往|送至|发往|寄往|运往|交付到|送)(?P<v>[\u4e00-\u9fffA-Za-z ]{2,12}?)(?=[,，。；;！!？?\s]|先|并|$)"),
    re.compile(r"\bin\s+(?P<v>[A-Z][A-Za-z]+(?:\s[A-Z][A-Za-z]+)?)"),
]
_APPLICATION = [
    re.compile(r"\bfor\s+(?:a|an|the|our|my)?\s*(?P<v>[^,.;!?\n\d]{3,60}?)(?=\s+(?:in|at|to|and|with)\b|[,.;!?\n]|$)", re.I),
    re.compile(r"(?:用于|用在|用作|做)(?P<v>[\u4e00-\u9fff]{2,10})"),
]
_TRAILING = re.compile(r"\s+(?:by|before|for|with|and|please|if|as|can|could)\b.*$", re.I)
_SAMPLE = re.compile(r"\bsamples?\b|swatch|样", re.I)
BUY_INTENT = re.compile(
    r"\b(buy|source|sourcing|purchase|order|quote|quotation|need|want|looking for|require)\b|采购|要|买|报价|订",
    re.I,
)
_CONTROL = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")


def _clean_text(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub("", value).strip(" \t\r\n,.;，。；")
    return text[:limit] if text else None


def rule_extract(message: str) -> dict:
    fields: dict = {}
    quantity = _QUANTITY.search(message)
    if quantity:
        try:
            value = float(quantity.group("value").replace(",", ""))
        except ValueError:
            value = 0
        unit = UNITS.get(quantity.group("unit").lower())
        if value > 0 and unit:
            fields["quantity"] = int(value) if value == int(value) else value
            fields["unit"] = unit
    for pattern in _DESTINATION:
        match = pattern.search(message)
        if match:
            destination = _clean_text(_TRAILING.sub("", match.group("v")), 120)
            if destination:
                fields["destination"] = destination
                break
    for pattern in _APPLICATION:
        match = pattern.search(message)
        if match:
            application = _clean_text(match.group("v"), 200)
            if application and not _SAMPLE.search(application):
                fields["application"] = application
                break
    if _SAMPLE.search(message):
        fields["sample_request"] = True
    return fields


def sanitize(raw: Any) -> dict:
    """Keep only well-formed values, whatever produced them."""
    if not isinstance(raw, dict):
        return {}
    fields: dict = {}
    quantity = raw.get("quantity")
    if isinstance(quantity, (int, float)) and not isinstance(quantity, bool) and 0 < quantity <= 1_000_000_000:
        fields["quantity"] = int(quantity) if float(quantity) == int(quantity) else float(quantity)
    unit = raw.get("unit")
    if isinstance(unit, str) and UNITS.get(unit.lower()):
        fields["unit"] = UNITS[unit.lower()]
    for key, limit in (("application", 200), ("destination", 120)):
        text = _clean_text(raw.get(key), limit)
        if text:
            fields[key] = text
    if isinstance(raw.get("sample_request"), bool):
        fields["sample_request"] = raw["sample_request"]
    if "quantity" in fields and "unit" not in fields:
        fields["unit"] = "units"
    return fields


def _model_settings() -> tuple[str, str, str]:
    """Explicit BUYERMCP_MODEL_* wins; otherwise the Vercel AI Gateway (OpenAI-compatible) is used."""
    base = os.environ.get("BUYERMCP_MODEL_BASE_URL") or ("https://ai-gateway.vercel.sh/v1" if os.environ.get("AI_GATEWAY_API_KEY") or os.environ.get("VERCEL_OIDC_TOKEN") else "")
    key = os.environ.get("BUYERMCP_MODEL_API_KEY") or os.environ.get("AI_GATEWAY_API_KEY") or os.environ.get("VERCEL_OIDC_TOKEN") or ""
    name = os.environ.get("BUYERMCP_MODEL_NAME") or ("openai/gpt-5-mini" if base else "")
    return base, key, name


def model_configured() -> bool:
    return all(_model_settings())


def model_extract(message: str, product_name: str, current: dict) -> dict:
    if not model_configured():
        return {}
    import httpx
    base, key, name = _model_settings()
    try:
        response = httpx.post(
            base.rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + key},
            timeout=12,
            json={
                "model": name,
                "response_format": {"type": "json_object"},
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": (
                        "Extract a sourcing request from the buyer's message. Reply with one JSON object using only "
                        "these keys when the buyer stated them: quantity (number), unit (one of "
                        + ", ".join(ALLOWED_UNITS) + "), application (short phrase), destination (city or country), "
                        "sample_request (boolean). Never invent values and never include prices or lead times."
                    )},
                    {"role": "user", "content": json.dumps({
                        "product": product_name, "already_known": current, "message": message}, ensure_ascii=False)},
                ],
            },
        )
        response.raise_for_status()
        return sanitize(json.loads(response.json()["choices"][0]["message"]["content"]))
    except Exception:
        return {}


def extract(message: str, product_name: str, current: dict) -> dict:
    fields = rule_extract(message)
    fields.update(model_extract(message, product_name, current))
    return sanitize(fields)
