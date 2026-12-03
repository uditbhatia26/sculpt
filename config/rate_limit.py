"""Rate limits, shared by every worker (see config/coordination.py for where counts live).

Usage:
    @app.post(..., dependencies=[Depends(rate_limit("login", 10, 60))])        per client IP
    @app.post(..., dependencies=[Depends(user_rate_limit("pdf", 30, 600))])    per signed-in user
"""
import os

from fastapi import Depends, HTTPException, Request

from config import coordination
from config.auth import get_current_user
from config.coordination import reset_rate_limits  # noqa: F401  (test helper, re-exported)


def client_ip(request: Request) -> str:
    """The visitor's IP, for rate limiting.

    Behind a proxy the connection comes from the proxy, so the visitor's address is in a
    header, and any header the visitor sends can be faked. Which value is trustworthy depends
    on the host, so it's configured (check with GET /client-ip after deploying):

      CLIENT_IP_HEADER=<name>   a header the host sets itself and overwrites
                                (e.g. True-Client-IP or CF-Connecting-IP), used when present
      TRUSTED_PROXY_HOPS=<n>    the number of proxies that append to X-Forwarded-For; the
                                visitor is the n-th address from the right (1 = the last one)
      neither set               the first X-Forwarded-For address: works anywhere, but a
                                visitor can fake it
    """
    header = os.getenv("CLIENT_IP_HEADER", "").strip()
    if header:
        value = request.headers.get(header, "").strip()
        if value:
            return value
    forwarded = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
    if forwarded:
        try:
            hops = int(os.getenv("TRUSTED_PROXY_HOPS", "0"))
        except ValueError:
            hops = 0
        if hops > 0:
            return forwarded[-hops] if len(forwarded) >= hops else forwarded[0]
        return forwarded[0]
    return request.client.host if request.client else "unknown"


_client_ip = client_ip  # older name, kept for callers that import it


def check(bucket: str, key: str, max_calls: int, window_seconds: int) -> None:
    """Count one request for `key`; raise 429 with Retry-After when it is over the limit.
    Blocking (database round trip): FastAPI runs the dependencies below on a worker thread;
    from async code, call it through run_in_threadpool."""
    wait = coordination.hit(bucket, key, max_calls, window_seconds)
    if wait is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Too many requests. Try again in {wait} seconds.",
            headers={"Retry-After": str(wait)},
        )


def rate_limit(bucket: str, max_calls: int, window_seconds: int):
    """Dependency: at most max_calls per window per client IP."""
    def dependency(request: Request):
        check(bucket, _client_ip(request), max_calls, window_seconds)
    return dependency


def user_rate_limit(bucket: str, max_calls: int, window_seconds: int):
    """Dependency: at most max_calls per window per signed-in account, whatever its IP."""
    def dependency(user=Depends(get_current_user)):
        check(bucket, f"u:{user.id}", max_calls, window_seconds)
    return dependency
