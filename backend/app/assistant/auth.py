"""Per-session bearer-token protection for the local backend.

When the VS Code extension starts the backend it generates a random token
and passes it through the `KEYSTONE_API_TOKEN` environment variable (never
the command line, which other local users could read). Every API request
must then carry `Authorization: Bearer <token>`; only the liveness probe
(`GET /api/v1/health`, which reveals nothing) and `GET /` stay open so the
extension can tell "KeyStone is up" from "something else owns this port".

This is internal process-to-process access control, not a user login: the
user never sees or types the token. With no token configured (tests, the
CLI's in-process use) the middleware is not installed.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

TOKEN_ENV = "KEYSTONE_API_TOKEN"
_OPEN_PATHS = frozenset({"/", "/api/v1/health"})


def install_token_auth(app: FastAPI, token: str | None = None) -> bool:
    expected = token if token is not None else os.environ.get(TOKEN_ENV, "")
    if not expected:
        return False
    expected_bytes = expected.encode("utf-8")

    @app.middleware("http")
    async def _require_token(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method == "OPTIONS" or request.url.path in _OPEN_PATHS:
            return await call_next(request)
        header = request.headers.get("authorization", "")
        supplied = header[7:].encode("utf-8") if header.lower().startswith("bearer ") else b""
        if not supplied or not hmac.compare_digest(supplied, expected_bytes):
            return JSONResponse(
                status_code=401,
                content={"error": {"code": "UNAUTHORIZED", "message": "missing or invalid token"}},
            )
        return await call_next(request)

    return True


__all__ = ["TOKEN_ENV", "install_token_auth"]
