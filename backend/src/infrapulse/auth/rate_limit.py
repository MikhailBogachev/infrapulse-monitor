import asyncio
from hashlib import sha256
from http import HTTPStatus
from ipaddress import IPv6Address, IPv6Network, ip_address
from typing import Literal, cast

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from infrapulse.api.problems import ApplicationError

log = structlog.get_logger()

Lane = Literal[
    "registration", "register", "login", "refresh", "logout", "protected", "monitor_write"
]
Bucket = tuple[str, int, int]  # key suffix, tokens per minute, burst

# One Redis operation uses the Redis clock and reserves all buckets together. A key can
# disappear once its bucket would have filled again, without changing its next decision.
TAKE_TOKENS = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + tonumber(time[2]) / 1000
local remaining = {}
local expiry = {}
local wait = 0
for i, key in ipairs(KEYS) do
    local per_ms = tonumber(ARGV[2*i-1]) / 60000
    local burst = tonumber(ARGV[2*i])
    local state = redis.call('HMGET', key, 'tokens', 'at')
    local previous = tonumber(state[2]) or now
    local tokens = math.min(burst, (tonumber(state[1]) or burst)
                                      + math.max(0, now - previous) * per_ms)
    if tokens < 1 then
        wait = math.max(wait, (1 - tokens) / per_ms)
    end
    remaining[i] = {tokens - 1, math.max(previous, now)}
    expiry[i] = math.ceil(burst / per_ms)
end
if wait > 0 then
    return math.ceil(wait / 1000)
end
for i, key in ipairs(KEYS) do
    redis.call('HSET', key, 'tokens', remaining[i][1], 'at', remaining[i][2])
    redis.call('PEXPIRE', key, expiry[i])
end
return 0
"""


def source_identity(host: str | None) -> str:
    try:
        address = ip_address(host or "")
    except ValueError:
        return "unknown"
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(IPv6Network((int(address), 64), strict=False))
    return str(address)


def buckets(lane: Lane, host: str | None, principal: str | None) -> list[Bucket]:
    source = source_identity(host)
    if lane == "monitor_write":
        return [(f"monitor:workspace:{principal}", 60, 15)]
    if lane == "protected":
        return [
            ("protected:all", 6000, 300),
            (f"protected:source:{source}", 1200, 120),
            (f"protected:user:{principal}", 120, 60),
        ]
    if lane in ("refresh", "logout"):
        return [("renew:all", 600, 60), (f"renew:source:{source}", 120, 30)]
    result: list[Bucket] = [("public:all", 120, 30)]
    if lane == "registration":
        result.append((f"registration:source:{source}", 60, 20))
    else:
        result.append((f"public:write:{source}", 12, 6))
    if lane == "login" and principal is not None:
        digest = sha256(principal.encode("utf-8")).hexdigest()
        result.append((f"login:principal:{digest}", 6, 3))
    return result


async def enforce_rate(
    cache: Redis,
    lane: Lane,
    host: str | None,
    timeout: float,
    *,
    principal: str | None = None,
) -> None:
    limits = buckets(lane, host, principal)
    keys = [f"infrapulse:auth:{key}" for key, _, _ in limits]
    parameters = [value for _, rate, burst in limits for value in (rate, burst)]
    try:
        async with asyncio.timeout(min(timeout, 1)):
            wait = cast(
                int,
                await cache.eval(TAKE_TOKENS, len(keys), *keys, *parameters),  # type: ignore[misc]
            )
    except (RedisError, OSError, TimeoutError):
        log.warning("auth_rate_dependency_unavailable")
        raise ApplicationError(
            HTTPStatus.SERVICE_UNAVAILABLE, "dependency_unavailable", "Try again later."
        ) from None
    if wait:
        log.info("auth_rate_rejected")
        raise ApplicationError(
            HTTPStatus.TOO_MANY_REQUESTS,
            "rate_limit_exceeded",
            "Too many requests. Wait before retrying.",
            headers={"Retry-After": str(wait)},
        )
