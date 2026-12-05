"""API-key authentication for the REST API."""
import hmac
import logging
from typing import Optional
from fastapi import Header, HTTPException, Request, status
from app.config import API_KEY, AUTH_FAILURES_PER_MINUTE, RATE_LIMIT_PER_MINUTE
from app.core.rate_limit import SlidingWindowLimiter

logger = logging.getLogger("docuintel.core.security")

request_limiter = SlidingWindowLimiter()
failure_limiter = SlidingWindowLimiter()


def _too_many():
    return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                         detail="Too many requests. Please wait a minute and try again.", headers={"Retry-After": "60"})


def rate_limit(request: Request):
    """Caps requests per client address. (Behind a proxy all users share the proxy's address, so keep it generous.)"""
    client = request.client.host if request.client else "unknown"
    if not request_limiter.allow(client, RATE_LIMIT_PER_MINUTE):
        raise _too_many()


def require_api_key(
    request: Request,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    """Rejects requests without the configured API key. No-op (dev mode) when API_KEY is unset."""
    if not API_KEY:
        return
    supplied = x_api_key
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied or not hmac.compare_digest(supplied.encode(), API_KEY.encode()):
        # Slows down key guessing. Only wrong keys are counted, so a valid caller is never locked out by someone else.
        if not failure_limiter.allow(request.client.host if request.client else "unknown", AUTH_FAILURES_PER_MINUTE):
            raise _too_many()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key.")
