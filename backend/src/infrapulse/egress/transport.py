"""One synchronous HTTP/1.1 observation over a single validated socket."""

import logging
import socket
import ssl
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from ipaddress import ip_address, ip_network
from pathlib import Path
from time import monotonic
from typing import Literal

import certifi
import httpcore
import httpx
from httpcore._backends.sync import SyncStream

from infrapulse.egress.dns import ResolutionError, Resolver
from infrapulse.egress.installation import Installation
from infrapulse.egress.policy import Address, DestinationPolicy, effective_address, literal_address
from infrapulse.monitors.targets import Target, parse_target

HEADER_BUDGET = 64 * 1024
DNS_BUDGET_SECONDS = 2.0
_probe_active = ContextVar("probe_active", default=False)


class _ProbeLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _probe_active.get()


# These are the trace emitters on the locked synchronous direct HTTP/1.1 path.
# In particular, httpcore logs raw response headers at DEBUG.
for _logger_name in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_logger_name).addFilter(_ProbeLogFilter())


@dataclass(frozen=True)
class Observation:
    outcome: Literal["SUCCESS", "FAILURE", "TIMEOUT", "ERROR"]
    code: str
    finished_at: datetime
    latency_seconds: float | None = None
    status_code: int | None = None
    dial_started_monotonic: float | None = None


@dataclass(frozen=True)
class PreparedProbe:
    target: Target
    address: Address
    method: str
    timeout: int


class _TransportFault(Exception):
    pass


class _DeadlineStream(SyncStream):
    def __init__(self, sock: socket.socket, deadline: float) -> None:
        super().__init__(sock)
        self.deadline = deadline
        self.header_bytes_left = HEADER_BUDGET

    def _remaining(self) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise httpcore.ReadTimeout
        return remaining

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self.header_bytes_left <= 0:
            raise _TransportFault("header_limit")
        data = super().read(min(max_bytes, self.header_bytes_left), self._remaining())
        self.header_bytes_left -= len(data)
        return data

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        super().write(buffer, self._remaining())

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> "_DeadlineStream":
        try:
            if server_hostname is None:
                raise _TransportFault("tls_identity_missing")
            self._sock.settimeout(self._remaining())
            self._sock = ssl_context.wrap_socket(
                self._sock, server_hostname=server_hostname, do_handshake_on_connect=False
            )
            self._sock.do_handshake()
        except BaseException:
            self.close()
            raise
        return self


class _PinnedDial(httpcore.NetworkBackend):
    def __init__(self, target: Target, address: Address, timeout: float) -> None:
        self.target = target
        self.address = address
        self.timeout = timeout
        self.started: float | None = None
        self.stream: _DeadlineStream | None = None

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> _DeadlineStream:
        if self.started is not None or (host, port) != (self.target.host, self.target.port):
            raise _TransportFault("dial_refused")
        self.started = monotonic()
        family = socket.AF_INET if self.address.version == 4 else socket.AF_INET6
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect((str(self.address), port))
            peer = sock.getpeername()
            if effective_address(ip_address(peer[0])) != self.address or peer[1] != port:
                raise _TransportFault("peer_mismatch")
            self.stream = _DeadlineStream(sock, self.started + self.timeout)
            return self.stream
        except BaseException:
            sock.close()
            raise

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> _DeadlineStream:
        raise _TransportFault("dial_refused")


class HTTPProbe:
    def __init__(
        self, policy: DestinationPolicy, resolver: Resolver, *, ca_file: Path | None = None
    ) -> None:
        self._policy = replace(policy, protected=(*policy.protected, ip_network(resolver.address)))
        self._resolver = resolver
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._tls.load_verify_locations(cafile=str(ca_file) if ca_file else certifi.where())

    @classmethod
    def from_installation(
        cls, installation: Installation, *, ca_file: Path | None = None
    ) -> "HTTPProbe":
        return cls(installation.policy, Resolver(installation.resolver), ca_file=ca_file)

    def observe(self, url: str, method: str, timeout_seconds: int) -> Observation:
        prepared = self.prepare(url, method, timeout_seconds)
        if isinstance(prepared, Observation):
            return prepared
        return self.send(prepared)

    def prepare(self, url: str, method: str, timeout_seconds: int) -> PreparedProbe | Observation:
        if (
            method not in {"GET", "HEAD"}
            or type(timeout_seconds) is not int
            or not 1 <= timeout_seconds <= 30
        ):
            return Observation("ERROR", "invalid_configuration", datetime.now(UTC))
        try:
            target = parse_target(url)
        except ValueError:
            return Observation("ERROR", "invalid_target", datetime.now(UTC))
        if target.port not in self._policy.ports:
            return Observation("ERROR", "port_denied", datetime.now(UTC))
        literal = literal_address(target.host)
        try:
            addresses = (
                (literal,) if literal else self._resolver.resolve(target.host, DNS_BUDGET_SECONDS)
            )
        except ResolutionError:
            return Observation("ERROR", "dns_failed", datetime.now(UTC))
        if not addresses or any(
            not self._policy.permits(address, target.port) for address in addresses
        ):
            return Observation("ERROR", "destination_denied", datetime.now(UTC))
        return PreparedProbe(target, effective_address(addresses[0]), method, timeout_seconds)

    def send(
        self, prepared: PreparedProbe, *, request_written: Callable[[], None] | None = None
    ) -> Observation:
        target, timeout = prepared.target, prepared.timeout
        dial = _PinnedDial(target, prepared.address, timeout)

        def trace(event: str, info: dict[str, object]) -> None:
            # GET/HEAD have no body. Completion of this locked HTTP/1.1 phase
            # confirms that the initial request, including its headers, was written.
            if event == "http11.send_request_body.complete" and request_written is not None:
                request_written()

        token = _probe_active.set(True)
        try:
            with httpx.HTTPTransport(
                verify=self._tls,
                trust_env=False,
                http2=False,
                retries=0,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as transport:
                # The locked HTTPX adapter accepts a custom backend at this boundary.
                transport._pool._network_backend = dial
                # Use the transport directly. No client redirects, proxies, or response body reads.
                request = httpx.Request(
                    prepared.method,
                    target.url,
                    headers={"Host": target.authority, "Connection": "close"},
                    extensions={"trace": trace} if request_written is not None else None,
                )
                response = transport.handle_request(request)
                try:
                    if dial.started is None:
                        raise _TransportFault("dial_missing")
                    elapsed = monotonic() - dial.started
                    finished = datetime.now(UTC)
                    if elapsed >= timeout:
                        return Observation(
                            "TIMEOUT",
                            "target_deadline",
                            finished,
                            elapsed,
                            dial_started_monotonic=dial.started,
                        )
                    status = response.status_code
                    if 200 <= status <= 299:
                        return Observation(
                            "SUCCESS", "http_success", finished, elapsed, status, dial.started
                        )
                    return Observation(
                        "FAILURE", "unexpected_status", finished, elapsed, status, dial.started
                    )
                finally:
                    response.close()
        except httpx.PoolTimeout:
            return self._fault("ERROR", "transport_pool_unavailable", dial)
        except (TimeoutError, httpx.TimeoutException):
            if dial.started is None:
                return self._fault("ERROR", "transport_timeout_before_dial", dial)
            return self._fault("TIMEOUT", "target_deadline", dial)
        except ConnectionRefusedError:
            return self._fault("FAILURE", "connection_refused", dial)
        except ssl.SSLCertVerificationError:
            return self._fault("FAILURE", "certificate_invalid", dial)
        except _TransportFault as exc:
            return self._fault("ERROR", str(exc), dial)
        except httpx.InvalidURL:
            return self._fault("ERROR", "invalid_target", dial)
        except (OSError, httpx.HTTPError):
            return self._fault("ERROR", "transport_failed", dial)
        finally:
            try:
                dial.close()
            finally:
                _probe_active.reset(token)

    @staticmethod
    def _fault(
        outcome: Literal["TIMEOUT", "ERROR", "FAILURE"], code: str, dial: _PinnedDial
    ) -> Observation:
        elapsed = monotonic() - dial.started if dial.started is not None else None
        return Observation(
            outcome, code, datetime.now(UTC), elapsed, dial_started_monotonic=dial.started
        )
