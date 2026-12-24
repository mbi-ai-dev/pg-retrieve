"""Error responses as `{"error", "message", "detail"}` (docs/spec.md 11.1)."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        error: str,
        message: str,
        detail: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.detail = detail or {}
        self.headers = headers


def unauthenticated(invalid: bool = False) -> ApiError:
    """401; `invalid` when a bearer token was sent but rejected (RFC 6750)."""
    return ApiError(
        401,
        "unauthenticated",
        "a valid bearer token is required",
        headers={"WWW-Authenticate": BEARER_INVALID if invalid else "Bearer"},
    )


def invalid_agent_token() -> ApiError:
    """401 for the second header (1.13); it names the header and does not call the bearer
    token invalid, so a client does not sign its user out."""
    return ApiError(
        401,
        "unauthenticated",
        "the token in X-PGR-Agent-Token is not a valid full_text token",
        {"header": "X-PGR-Agent-Token"},
        headers={"WWW-Authenticate": "Bearer"},
    )


BEARER_INVALID = 'Bearer error="invalid_token"'


def not_found(what: str) -> ApiError:
    return ApiError(404, "not_found", f"{what} not found")


def forbidden(message: str) -> ApiError:
    return ApiError(403, "forbidden", message)


def service_error(exc: Any) -> ApiError:
    """An error of the search and reading library (status, error, message, detail)."""
    return ApiError(exc.status, exc.error, exc.message, exc.detail)


def _body(error: str, message: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"error": error, "message": message, "detail": detail or {}}


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            _body(exc.error, exc.message, exc.detail), exc.status, headers=exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": [str(p) for p in e["loc"]], "message": e["msg"]} for e in exc.errors()]
        return JSONResponse(_body("invalid", "the request is not valid", {"errors": errors}), 422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
        return JSONResponse(_body(code, str(exc.detail)), exc.status_code, headers=exc.headers)
