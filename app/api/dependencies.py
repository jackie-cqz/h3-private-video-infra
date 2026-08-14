"""Shared, header-only authentication dependencies for the v1 API."""

from __future__ import annotations

from fastapi import Request

from app.core.auth import AuthContext


async def authenticated(request: Request) -> AuthContext:
    """Authenticate and apply the bounded per-credential request limiter."""

    context = await request.app.state.authenticator(request)
    request.app.state.rate_limiter.require(context.kid)
    return context


__all__ = ["authenticated"]
