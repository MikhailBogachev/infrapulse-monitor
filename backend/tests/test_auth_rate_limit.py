import asyncio
from ipaddress import ip_address
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from infrapulse.api import create_app
from infrapulse.auth.rate_limit import TAKE_TOKENS
from infrapulse.config import Settings
from pydantic import SecretStr
from redis.asyncio import Redis
from testcontainers.core.container import DockerContainer

pytestmark = pytest.mark.integration
EDGE = "192.0.2.1"


def cache_config(api_settings: Settings, redis_server: DockerContainer) -> Settings:
    return api_settings.model_copy(
        update={
            "redis_host": f"127.0.0.1:{redis_server.get_exposed_port(6379)}",
            "redis_password": SecretStr("synthetic-redis"),
            "trusted_proxy": ip_address(EDGE),
            "readiness_timeout": 0.3,
        }
    )


def test_redis_bucket_atomicity_and_expiration(
    api_settings: Settings, redis_server: DockerContainer
) -> None:
    config = cache_config(api_settings, redis_server)

    async def verify() -> None:
        async with (
            Redis.from_url(config.redis_url) as cache1,
            Redis.from_url(config.redis_url) as cache2,
        ):
            key = f"fixture:bucket:{uuid4()}"
            results = await asyncio.gather(
                *(cache.eval(TAKE_TOKENS, 1, key, 60, 7) for cache in [cache1, cache2] * 15)
            )
            assert results.count(0) == 7 and all(value in (0, 1) for value in results)
            assert 0 < await cache1.pttl(key) <= 7000
            short = f"fixture:short:{uuid4()}"
            assert await cache1.eval(TAKE_TOKENS, 1, short, 6000, 10) == 0
            assert 0 < await cache2.pttl(short) <= 100
            async with asyncio.timeout(2):
                while await cache2.exists(short):
                    await asyncio.sleep(0.01)
            assert await cache2.eval(TAKE_TOKENS, 1, short, 6000, 10) == 0

    asyncio.run(verify())


def test_auth_rates_share_redis_across_apps_and_only_trusted_forwarding(
    api_settings: Settings, redis_server: DockerContainer
) -> None:
    config = cache_config(api_settings, redis_server)
    first, second = create_app(config), create_app(config)
    path = "/api/v1/auth/registration"

    async def exercise() -> None:
        async with (
            first.router.lifespan_context(first),
            second.router.lifespan_context(second),
            AsyncClient(
                transport=ASGITransport(app=first, client=(EDGE, 12345)),
                base_url=config.browser_origin(),
            ) as proxied,
            AsyncClient(
                transport=ASGITransport(app=second, client=("198.51.100.70", 12345)),
                base_url=config.browser_origin(),
            ) as direct,
        ):
            await first.state.cache.flushdb()
            attempts = await asyncio.gather(
                *(
                    direct.get(path, headers={"X-Forwarded-For": f"192.0.2.{index}"})
                    for index in range(24)
                )
            )
            assert sum(response.status_code == 200 for response in attempts) == 20
            for response in attempts:
                if response.status_code == 429:
                    assert int(response.headers["retry-after"]) >= 1
                    assert response.json()["code"] == "rate_limit_exceeded"
            same_source = await proxied.get(
                path, headers={"X-Forwarded-For": "::ffff:198.51.100.70"}
            )
            assert same_source.status_code == 429
            independent = await proxied.get(path, headers={"X-Forwarded-For": "2001:db8:0:1::1"})
            assert independent.status_code == 200
            assert await first.state.cache.exists(
                "infrapulse:auth:registration:source:2001:db8:0:1::/64"
            )
            limit = await second.state.cache.hgetall("infrapulse:auth:public:all")
            assert 8 <= float(limit[b"tokens"]) < 11

    asyncio.run(exercise())


def test_redis_failure_is_bounded_and_recovers_after_unpause(
    api_settings: Settings, redis_server: DockerContainer
) -> None:
    config = cache_config(api_settings, redis_server)
    container = redis_server.get_wrapped_container()
    app = create_app(config)

    async def exercise() -> None:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url=config.browser_origin()
            ) as client,
        ):
            path = "/api/v1/auth/registration"
            assert (await client.get(path)).status_code == 200
            await asyncio.to_thread(container.pause)
            try:
                async with asyncio.timeout(2):
                    unavailable = await client.get(path)
                    for endpoint in ("register", "login", "refresh", "logout"):
                        data = (
                            {"email": "fixture@example.com", "password": "synthetic-password"}
                            if endpoint in ("register", "login")
                            else {}
                        )
                        response = await client.post(
                            f"/api/v1/auth/{endpoint}",
                            json=data,
                            headers={
                                "Origin": config.browser_origin(),
                                "X-CSRF-Protection": "1",
                                "X-Forwarded-For": "192.0.2.42",
                                "X-InfraPulse-Logout-Fallback": "1",
                            },
                        )
                        assert response.status_code == 503
                        assert response.json()["code"] == "dependency_unavailable"
                assert unavailable.status_code == 503
                assert unavailable.json()["code"] == "dependency_unavailable"
            finally:
                await asyncio.to_thread(container.unpause)
            async with asyncio.timeout(5):
                while (await client.get(path)).status_code == 503:
                    await asyncio.sleep(0.05)
            assert (await client.get(path)).status_code == 200

    asyncio.run(exercise())


def test_redis_shares_login_principal_but_keeps_renewal_in_a_separate_lane(
    api_settings: Settings, redis_server: DockerContainer
) -> None:
    from infrapulse.api.problems import ApplicationError
    from infrapulse.auth.rate_limit import enforce_rate

    config = cache_config(api_settings, redis_server)

    async def verify() -> None:
        async with Redis.from_url(config.redis_url) as cache:
            await cache.flushdb()
            principal = "shared@example.com"
            for number in range(1, 4):
                await enforce_rate(cache, "login", f"192.0.2.{number}", 1, principal=principal)
            with pytest.raises(ApplicationError) as rejected:
                await enforce_rate(cache, "login", "203.0.113.1", 1, principal=principal)
            assert rejected.value.status == 429
            assert rejected.value.headers and int(rejected.value.headers["Retry-After"]) >= 1
            await enforce_rate(cache, "refresh", "203.0.113.1", 1)
            await enforce_rate(cache, "logout", "203.0.113.1", 1)
            matches = await cache.keys("infrapulse:auth:login:principal:*")
            assert len(matches) == 1 and principal.encode() not in matches[0]
            assert await cache.exists("infrapulse:auth:renew:all")

    asyncio.run(verify())
