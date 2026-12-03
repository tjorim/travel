"""Visitor limits: public trips and unlisted links have separate shared buckets."""

from limits import parse_many
from starlette.requests import Request

from app.core import request_limits
from app.core.config import settings
from app.core.request_limits import RateLimitExceeded, RequestRateLimiter

limiter = RequestRateLimiter(
    settings.rate_limit_default,
    enabled=settings.rate_limit_enabled,
    trusted_proxy=settings.rate_limit_trusted_proxy_ip,
)


def get_client_ip(request: Request) -> str:
    """The client key under the configured trusted proxy, shared with the failed-authentication limit."""
    return request_limits.get_client_ip(request, limiter.trusted_proxy)


def retry_after_seconds(request: Request, error: RateLimitExceeded) -> int:
    return int(error.rate_headers["Retry-After"])


async def public_delivery_limit(request: Request) -> None:
    limiter.limits = parse_many(settings.rate_limit_default)
    limiter.check(request, scope="public-trip")


async def shared_delivery_limit(request: Request) -> None:
    limiter.limits = parse_many(settings.rate_limit_shared)
    limiter.check(request, scope="shared-link")
