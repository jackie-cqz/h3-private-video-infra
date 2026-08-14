"""Stable API errors that never echo request data or exception details."""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class ErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    FORBIDDEN = "FORBIDDEN"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    UNSUPPORTED_MEDIA = "UNSUPPORTED_MEDIA"
    ASSET_TOO_LARGE = "ASSET_TOO_LARGE"
    ASSET_HASH_MISMATCH = "ASSET_HASH_MISMATCH"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    QUEUE_FULL = "QUEUE_FULL"
    RATE_LIMITED = "RATE_LIMITED"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    JOB_NOT_READY = "JOB_NOT_READY"
    JOB_EXPIRED = "JOB_EXPIRED"
    ACK_MISMATCH = "ACK_MISMATCH"
    INVALID_STATE = "INVALID_STATE"
    ASSET_INCOMPLETE = "ASSET_INCOMPLETE"
    ASSET_ALREADY_VERIFIED = "ASSET_ALREADY_VERIFIED"
    CONTENT_LENGTH_REQUIRED = "CONTENT_LENGTH_REQUIRED"
    SERVICE_DRAINING = "SERVICE_DRAINING"
    GPU_OOM = "GPU_OOM"
    WORKER_UNAVAILABLE = "WORKER_UNAVAILABLE"
    GENERATION_FAILED = "GENERATION_FAILED"
    ENCODING_FAILED = "ENCODING_FAILED"
    RESULT_TOO_LARGE = "RESULT_TOO_LARGE"
    RESULT_STORAGE_FAILED = "RESULT_STORAGE_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    ROUTE_NOT_FOUND = "ROUTE_NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"


ERROR_STATUS: Final[Mapping[ErrorCode, int]] = MappingProxyType(
    {
        ErrorCode.AUTH_REQUIRED: 401,
        ErrorCode.FORBIDDEN: 403,
        ErrorCode.INVALID_ARGUMENT: 422,
        ErrorCode.UNSUPPORTED_MEDIA: 415,
        ErrorCode.ASSET_TOO_LARGE: 413,
        ErrorCode.ASSET_HASH_MISMATCH: 400,
        ErrorCode.IDEMPOTENCY_CONFLICT: 409,
        ErrorCode.QUEUE_FULL: 429,
        ErrorCode.RATE_LIMITED: 429,
        ErrorCode.JOB_NOT_FOUND: 404,
        ErrorCode.JOB_NOT_READY: 409,
        ErrorCode.JOB_EXPIRED: 410,
        ErrorCode.ACK_MISMATCH: 409,
        ErrorCode.INVALID_STATE: 409,
        ErrorCode.ASSET_INCOMPLETE: 409,
        ErrorCode.ASSET_ALREADY_VERIFIED: 409,
        ErrorCode.CONTENT_LENGTH_REQUIRED: 411,
        ErrorCode.SERVICE_DRAINING: 503,
        ErrorCode.GPU_OOM: 503,
        ErrorCode.WORKER_UNAVAILABLE: 503,
        ErrorCode.GENERATION_FAILED: 500,
        ErrorCode.ENCODING_FAILED: 500,
        ErrorCode.RESULT_TOO_LARGE: 500,
        ErrorCode.RESULT_STORAGE_FAILED: 507,
        ErrorCode.INTERNAL_ERROR: 500,
        ErrorCode.ROUTE_NOT_FOUND: 404,
        ErrorCode.METHOD_NOT_ALLOWED: 405,
    }
)

PUBLIC_ERROR_MESSAGE: Final[str] = "request rejected"
_TRACE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}$")
_ALLOWED_RESPONSE_HEADERS: Final[frozenset[str]] = frozenset(
    {"retry-after", "www-authenticate"}
)


class APIError(Exception):
    """An expected API failure containing only catalogued public metadata."""

    __slots__ = ("code", "headers")

    def __init__(
        self,
        code: ErrorCode,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.code = ErrorCode(code)
        sanitized_headers: dict[str, str] = {}
        for name, value in (headers or {}).items():
            normalized_name = name.strip().lower()
            if normalized_name not in _ALLOWED_RESPONSE_HEADERS:
                raise ValueError("unsupported API error header")
            if "\r" in value or "\n" in value or len(value) > 128:
                raise ValueError("invalid API error header")
            sanitized_headers[name] = value
        if self.code is ErrorCode.AUTH_REQUIRED:
            sanitized_headers.setdefault("WWW-Authenticate", "Bearer")
        self.headers = MappingProxyType(sanitized_headers)
        super().__init__(self.code.value)

    @property
    def status_code(self) -> int:
        return ERROR_STATUS[self.code]


SafeErrorReporter = Callable[[str, ErrorCode], None]


def _trace_id_for(request: Request) -> str:
    existing = getattr(request.state, "trace_id", None)
    if isinstance(existing, str) and _TRACE_ID_PATTERN.fullmatch(existing):
        return existing
    trace_id = secrets.token_hex(8)
    request.state.trace_id = trace_id
    return trace_id


def error_response(
    request: Request,
    code: ErrorCode,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Create the one public error envelope used by every endpoint."""

    trace_id = _trace_id_for(request)
    response_headers = {
        "Cache-Control": "no-store",
        "X-Trace-ID": trace_id,
        **dict(headers or {}),
    }
    return JSONResponse(
        status_code=ERROR_STATUS[code],
        content={
            "error": {
                "code": code.value,
                "message": PUBLIC_ERROR_MESSAGE,
                "trace_id": trace_id,
            }
        },
        headers=response_headers,
    )


def _safe_report(request: Request, trace_id: str, code: ErrorCode) -> None:
    reporter = getattr(request.app.state, "safe_error_reporter", None)
    if not callable(reporter):
        return
    try:
        reporter(trace_id, code)
    except Exception:
        # Observability must never change API behaviour or cause raw exception
        # handling to fall through to the ASGI server logger.
        return


async def api_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, APIError)
    response = error_response(request, exc.code, headers=exc.headers)
    _safe_report(request, response.headers["X-Trace-ID"], exc.code)
    return response


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # Deliberately do not call ``exc.errors()``: Pydantic includes the rejected
    # input in those structures.
    del exc
    code = ErrorCode.INVALID_ARGUMENT
    response = error_response(request, code)
    _safe_report(request, response.headers["X-Trace-ID"], code)
    return response


def _http_error_code(status_code: int) -> ErrorCode:
    if status_code == 401:
        return ErrorCode.AUTH_REQUIRED
    if status_code == 403:
        return ErrorCode.FORBIDDEN
    if status_code == 404:
        return ErrorCode.ROUTE_NOT_FOUND
    if status_code == 405:
        return ErrorCode.METHOD_NOT_ALLOWED
    if status_code == 413:
        return ErrorCode.ASSET_TOO_LARGE
    if status_code == 415:
        return ErrorCode.UNSUPPORTED_MEDIA
    if status_code == 422:
        return ErrorCode.INVALID_ARGUMENT
    if status_code == 429:
        return ErrorCode.RATE_LIMITED
    return ErrorCode.INTERNAL_ERROR


async def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = _http_error_code(exc.status_code)
    # Starlette's ``detail`` may contain a reflected path or rejected value and
    # is therefore intentionally ignored.
    headers: dict[str, str] = {}
    if code is ErrorCode.AUTH_REQUIRED:
        headers["WWW-Authenticate"] = "Bearer"
    response = error_response(request, code, headers=headers)
    _safe_report(request, response.headers["X-Trace-ID"], code)
    return response


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # Do not stringify, log, chain, or serialize the exception.  It may contain
    # Prompt text, paths, request bytes, a workflow, or a media digest.
    del exc
    code = ErrorCode.INTERNAL_ERROR
    response = error_response(request, code)
    _safe_report(request, response.headers["X-Trace-ID"], code)
    return response


class ContentSafeExceptionMiddleware:
    """Catch uncatalogued failures before an ASGI server can log traceback.

    Starlette's outer ``ServerErrorMiddleware`` deliberately re-raises an
    exception after generating a 500 response.  This pure ASGI middleware sits
    inside that layer and consumes the failure, preventing request-bearing
    exception text from reaching Uvicorn's error logger.
    """

    __slots__ = ("app",)

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def observe_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, observe_send)
        except Exception as exc:
            request = Request(scope)
            if isinstance(exc, APIError):
                code = exc.code
                headers = exc.headers
            else:
                code = ErrorCode.INTERNAL_ERROR
                headers = None
            trace_id = _trace_id_for(request)
            _safe_report(request, trace_id, code)
            if response_started:
                # The status and headers can no longer be replaced.  End the
                # stream without serializing or re-raising the original error.
                try:
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"",
                            "more_body": False,
                        }
                    )
                except Exception:
                    pass
                return
            response = error_response(request, code, headers=headers)
            await response(scope, receive, send)


def install_error_handlers(
    app: FastAPI,
    *,
    reporter: SafeErrorReporter | None = None,
) -> None:
    """Install content-safe handlers on a FastAPI application."""

    app.state.safe_error_reporter = reporter
    if not getattr(app.state, "content_safe_exception_middleware_installed", False):
        app.add_middleware(ContentSafeExceptionMiddleware)
        app.state.content_safe_exception_middleware_installed = True
    app.add_exception_handler(APIError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)


__all__ = [
    "APIError",
    "ContentSafeExceptionMiddleware",
    "ERROR_STATUS",
    "ErrorCode",
    "PUBLIC_ERROR_MESSAGE",
    "error_response",
    "install_error_handlers",
]
