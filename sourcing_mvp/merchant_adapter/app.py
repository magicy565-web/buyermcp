"""FastAPI transport and explicit operator configuration for a merchant Agent."""

import hmac
import importlib
import json
import os
import re
from collections.abc import Mapping

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from .service import BackendUnavailable, MerchantService, PayloadConflict, RpcRequest

MAX_REQUEST_BYTES = 64 * 1024


def validate_callers(callers):
    if not isinstance(callers, Mapping) or not callers or len(callers) > 100:
        raise ValueError("Configure 1 to 100 authenticated buyer callers")
    checked = {}
    for caller_id, token in callers.items():
        if not isinstance(caller_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", caller_id):
            raise ValueError("Invalid configured caller_id")
        if (not isinstance(token, str) or len(token) < 32 or len(token) > 4096
                or not token.isascii() or any(char.isspace() for char in token)):
            raise ValueError("Caller credentials must be ASCII tokens of at least 32 characters without whitespace")
        if token in checked.values():
            raise ValueError("Each caller must have a distinct bearer credential")
        checked[caller_id] = token
    return checked


def create_app(*, agent_id, db_path, callers, backend):
    """Create an adapter for one merchant; callers are server-managed identities."""
    callers = validate_callers(callers)
    service = MerchantService(agent_id=agent_id, db_path=db_path, backend=backend)
    app = FastAPI(title="Merchant Agent procurement", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.merchant = service

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/procurement")
    async def procurement(request: Request):
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        caller_id = None
        if scheme.lower() == "bearer" and token.isascii():
            for candidate, credential in callers.items():
                if hmac.compare_digest(token, credential):
                    caller_id = candidate
        if caller_id is None:
            raise HTTPException(status_code=401, detail="Invalid buyer credential", headers={"WWW-Authenticate": "Bearer"})
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(status_code=415, detail="Content-Type must be application/json")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_REQUEST_BYTES:
                raise HTTPException(status_code=413, detail="Request exceeds size limit")
        try:
            body = RpcRequest.model_validate_json(bytes(raw))
            if request.headers.get("idempotency-key") != f"{body.request_id}:{body.operation}":
                raise HTTPException(status_code=400, detail="Idempotency-Key must match request_id:operation")
            return await run_in_threadpool(service.handle, caller_id, body)
        except PayloadConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except BackendUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (ValidationError, ValueError, UnicodeError) as exc:
            # Validation details can contain confidential RFQ text. Return only
            # the category; never echo buyer fields or provider exceptions.
            raise HTTPException(status_code=400, detail="Invalid procurement request") from exc

    return app


def configured_app():
    """Uvicorn factory; missing credentials or provider configuration is fatal."""
    caller_config = json.loads(os.environ.get("MERCHANT_CALLERS_JSON", "[]"))
    if not isinstance(caller_config, list) or not caller_config:
        raise ValueError("MERCHANT_CALLERS_JSON must list authenticated callers")
    callers = {}
    for item in caller_config:
        if not isinstance(item, dict) or set(item) != {"caller_id", "token_env"}:
            raise ValueError("Each merchant caller needs caller_id and token_env")
        caller_id, token_env = item["caller_id"], item["token_env"]
        if (not isinstance(caller_id, str) or caller_id in callers
                or not isinstance(token_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env)):
            raise ValueError("Invalid or duplicate merchant caller configuration")
        callers[caller_id] = os.environ.get(token_env, "")
    # Validate credentials before loading any provider code or creating a DB.
    callers = validate_callers(callers)
    provider = os.environ.get("MERCHANT_BACKEND_FACTORY", "")
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", provider, flags=re.ASCII):
        raise ValueError("MERCHANT_BACKEND_FACTORY must be a trusted module:factory")
    module_name, factory_name = provider.split(":")
    factory = getattr(importlib.import_module(module_name), factory_name)
    if not callable(factory):
        raise ValueError("Merchant backend factory is not callable")
    return create_app(
        agent_id=os.environ.get("MERCHANT_AGENT_ID", ""),
        db_path=os.environ.get("MERCHANT_DATABASE_PATH", "merchant_adapter.db"),
        callers=callers, backend=factory(),
    )
