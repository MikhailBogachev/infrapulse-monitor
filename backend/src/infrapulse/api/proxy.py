from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import cast

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn._types import ASGI3Application
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware


class TrustedProxy:
    def __init__(self, app: ASGIApp, address: IPv4Address | IPv6Address) -> None:
        self.address = address
        self.direct = app
        self.forwarded = cast(
            ASGIApp, ProxyHeadersMiddleware(cast(ASGI3Application, app), trusted_hosts=str(address))
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        peer = scope.get("client")
        if scope["type"] == "http" and peer and peer[0] == str(self.address):
            addresses = Headers(scope=scope).getlist("x-forwarded-for")
            if len(addresses) == 1 and valid_ip(addresses[0]):
                scope.setdefault("state", {})["trusted_edge"] = True
                await self.forwarded(scope, receive, send)
                return
        await self.direct(scope, receive, send)


def valid_ip(value: str) -> bool:
    try:
        ip_address(value)
    except ValueError:
        return False
    return "%" not in value
