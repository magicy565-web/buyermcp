"""Server-managed bearer credentials for a trusted Buyer Site backend."""

import hashlib
import json
import os
import re
from collections.abc import Mapping

from ..merchant_agents import text_field


class BuyerPrincipals:
    def __init__(self, token_to_buyer: Mapping[str, str]):
        if not token_to_buyer or len(token_to_buyer) > 1000:
            raise ValueError("Configure between 1 and 1000 Buyer Site credentials")
        self._principals = {}
        for token, buyer_id in token_to_buyer.items():
            if (not isinstance(token, str) or len(token) < 32 or len(token) > 4096
                    or not token.isascii() or any(char.isspace() for char in token)):
                raise ValueError("Buyer Site credentials must be 32-4096 ASCII characters without whitespace")
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            self._principals[digest] = text_field(buyer_id, "configured buyer_id", 128)

    def authenticate(self, authorization: str | None) -> str | None:
        if not authorization or len(authorization) > 4103:
            return None
        scheme, separator, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator or not token or any(c.isspace() for c in token):
            return None
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        return self._principals.get(digest)


def load_principals() -> BuyerPrincipals:
    raw = os.environ.get("BUYER_SITE_TOKENS_JSON")
    if not raw:
        raise ValueError("BUYER_SITE_TOKENS_JSON is required for the HTTP bridge")
    try:
        entries = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid BUYER_SITE_TOKENS_JSON") from exc
    if not isinstance(entries, list) or not 1 <= len(entries) <= 1000:
        raise ValueError("BUYER_SITE_TOKENS_JSON must contain 1-1000 buyer credentials")
    credentials = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"buyer_id", "token_env"}:
            raise ValueError("Each Buyer Site credential requires exactly buyer_id and token_env")
        token_env = text_field(entry["token_env"], "token_env", 128)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            raise ValueError("Invalid Buyer Site token_env")
        token = os.environ.get(token_env)
        if not token:
            raise ValueError("A configured Buyer Site credential is missing")
        if token in credentials:
            raise ValueError("Duplicate Buyer Site credentials are not allowed")
        credentials[token] = entry["buyer_id"]
    return BuyerPrincipals(credentials)
