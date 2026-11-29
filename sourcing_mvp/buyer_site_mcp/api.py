"""Authenticated JSON bridge for an existing Buyer Site backend.

This is a REST tool bridge, not the MCP Streamable HTTP transport. Stdio MCP
and this bridge share the exact six schemas and the procurement service.
"""

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..merchant_agents import AgentProcurement
from .auth import BuyerPrincipals, load_principals
from .tools import TOOL_NAMES, invoke_tool, list_tools

logger = logging.getLogger(__name__)
MAX_HTTP_BODY_BYTES = 32 * 1024


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    arguments: dict[str, Any] = Field(default_factory=dict)


class BodyLimitMiddleware:
    """Bound buffered JSON even when the caller omits Content-Length."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        messages = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > self.max_bytes:
                response = JSONResponse({"error": {"code": "request_too_large", "message": "Request body exceeds the size limit"}}, status_code=413)
                return await response(scope, receive, send)
            if not message.get("more_body", False):
                break

        async def replay():
            if messages:
                return messages.pop(0)
            return await receive()

        await self.app(scope, replay, send)


def create_app(
    procurement_factory: Callable[[str], AgentProcurement] | None = None,
    principals: BuyerPrincipals | None = None,
) -> FastAPI:
    identities = principals if principals is not None else load_principals()
    database_path = os.environ.get("DATABASE_PATH", "sourcing_mvp.db")
    factory = procurement_factory or (lambda buyer_id: AgentProcurement(database_path, buyer_id))
    app = FastAPI(title="Buyer Site procurement bridge", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_HTTP_BODY_BYTES)

    def authenticate(authorization: str | None = Header(default=None)) -> str:
        buyer_id = identities.authenticate(authorization)
        if buyer_id is None:
            raise HTTPException(status_code=401, detail="Valid Buyer Site credentials required", headers={"WWW-Authenticate": "Bearer"})
        return buyer_id

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/v1/tools")
    async def tools(buyer_id: str = Depends(authenticate)):
        return {"tools": [tool.model_dump(exclude_none=True) for tool in list_tools()]}

    @app.post("/v1/tools/{name}")
    async def call_tool(name: str, call: ToolCall, buyer_id: str = Depends(authenticate)):
        if name not in TOOL_NAMES:
            return JSONResponse({"error": {"code": "unknown_tool", "message": "Unknown Buyer Site tool"}}, status_code=404)
        try:
            # Construct the service after authentication, inside a worker thread;
            # neither identity nor database path is taken from the HTTP body.
            def dispatch():
                return invoke_tool(factory(buyer_id), name, call.arguments)
            return await asyncio.to_thread(dispatch)
        except ValueError as exc:
            return JSONResponse({"error": {"code": "invalid_request", "message": str(exc)}}, status_code=400)
        except Exception:
            logger.error("Buyer Site HTTP operation failed: %s", name)
            return JSONResponse({"error": {"code": "operation_failed", "message": "Buyer Site operation failed; check the server configuration and retry safely."}}, status_code=500)

    return app
