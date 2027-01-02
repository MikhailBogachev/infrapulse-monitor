"""Controlled IPv4/IPv6 HTTP and DNS evidence for the production transport."""

import ipaddress
import logging
import socket
from collections.abc import Callable
from pathlib import Path
from time import monotonic

import httpx
import pytest
from infrapulse.egress.dns import Resolver
from infrapulse.egress.policy import DestinationPolicy
from infrapulse.egress.transport import HTTPProbe, PreparedProbe
from test_transport import Address, dns_fixture, endpoint, fixture_addresses, tls_contexts


def literal(address: Address) -> str:
    return f"[{address}]" if address.version == 6 else str(address)


@pytest.mark.parametrize("version", [4, 6])
def test_supported_connection_paths(
    version: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    address = next(address for address in fixture_addresses() if address.version == version)
    denied = ipaddress.ip_address("127.0.0.1" if version == 4 else "::1")
    mapped = ipaddress.ip_address("::ffff:" + str(address)) if version == 4 else None
    contexts = tls_contexts(tmp_path, (address,) if mapped is None else (address, mapped))
    answers = [str(address)]
    connects: list[tuple[tuple[str, int], tuple[str, int]]] = []
    change_answers: Callable[[], None] | None = None
    original = socket.socket.connect

    def trace(sock: socket.socket, requested: tuple[str, int]) -> None:
        if sock.type != socket.SOCK_STREAM:
            original(sock, requested)
            return
        if change_answers is not None:
            change_answers()
        original(sock, requested)
        peer = sock.getpeername()
        connects.append((requested, (peer[0], peer[1])))

    monkeypatch.setattr(socket.socket, "connect", trace)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: pytest.fail("Unexpected lookup"))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "disallowed-key-log"))
    caplog.set_level(logging.DEBUG)

    methods: list[str] = []
    with (
        dns_fixture(answers) as (dns_port, queries),
        endpoint(address, None, methods=methods) as (plain_port, plain_hosts, _),
        endpoint(address, contexts[0], f"http://{literal(denied)}/unexpected", methods=methods) as (
            tls_port,
            tls_hosts,
            sni,
        ),
    ):
        resolver = Resolver(ipaddress.IPv4Address("127.0.0.1"), dns_port)
        ports = frozenset({plain_port, tls_port})
        allowed = (ipaddress.ip_network(address),)
        probe = HTTPProbe(
            DestinationPolicy(extra_ports=ports, internal=allowed),
            resolver,
            ca_file=tmp_path / "certificate.pem",
        )
        default = HTTPProbe(DestinationPolicy(extra_ports=ports), resolver)
        protected = HTTPProbe(
            DestinationPolicy(extra_ports=ports, internal=allowed, protected=allowed), resolver
        )
        plain = f"http://probe.test:{plain_port}"
        tls = f"https://probe.test:{tls_port}"
        dns_pair = [("probe.test.", "A"), ("probe.test.", "AAAA")]

        assert (
            HTTPProbe(DestinationPolicy(), resolver).observe(plain, "GET", 2).code == "port_denied"
        )
        for scheme, port in (("http", plain_port), ("https", tls_port)):
            for object_probe in (default, protected):
                for host in (literal(address), "probe.test"):
                    result = object_probe.observe(f"{scheme}://{host}:{port}", "GET", 2)
                    assert (result.outcome, result.code) == ("ERROR", "destination_denied")
        assert not connects and not plain_hosts and not tls_hosts
        assert queries == dns_pair * 4
        queries.clear()

        for suffix, code in (("/first", 200), ("/last", 299), ("/failure", 300)):
            observation = probe.observe(plain + suffix, "GET", 2)
            assert observation.status_code == code
            assert observation.outcome == ("SUCCESS" if code < 300 else "FAILURE")
        assert (
            probe.observe(f"http://{literal(address)}:{plain_port}", "HEAD", 2).outcome == "SUCCESS"
        )
        assert plain_hosts == [f"probe.test:{plain_port}"] * 3 + [
            f"{literal(address)}:{plain_port}"
        ]
        assert methods == ["GET", "GET", "GET", "HEAD"]
        assert probe.observe(plain + "/informational", "GET", 2).outcome != "SUCCESS"

        result = probe.observe(tls + "/redirect", "GET", 2)
        assert (result.outcome, result.status_code) == ("FAILURE", 302)
        assert len(connects) == 6 and len(tls_hosts) == 1
        assert tls_hosts == [f"probe.test:{tls_port}"] and sni == ["probe.test"]

        assert (
            probe.observe(f"https://{literal(address)}:{tls_port}", "HEAD", 2).outcome == "SUCCESS"
        )
        assert sni[-1] is None and tls_hosts[-1] == f"{literal(address)}:{tls_port}"
        if mapped is not None:
            assert (
                probe.observe(f"https://{literal(mapped)}:{tls_port}", "GET", 2).outcome
                == "SUCCESS"
            )
            assert sni[-1] is None and tls_hosts[-1] == f"{literal(mapped)}:{tls_port}"

        before = len(tls_hosts)
        invalid = HTTPProbe(DestinationPolicy(extra_ports=ports, internal=allowed), resolver)
        assert invalid.observe(tls, "GET", 2).code == "certificate_invalid"
        assert (
            probe.observe(f"https://wrong.test:{tls_port}", "GET", 2).code == "certificate_invalid"
        )
        assert sni[-1] == "wrong.test" and len(tls_hosts) == before

        assert probe.observe(plain + "/oversized", "GET", 2).code == "header_limit"
        started = monotonic()
        result = probe.observe(plain + "/wait", "GET", 1)
        assert (result.outcome, result.code) == ("TIMEOUT", "target_deadline")
        assert monotonic() - started < 1.8
        assert "synthetic-secret-header" not in caplog.text
        assert not (tmp_path / "disallowed-key-log").exists()

        answers[:] = [str(address)]
        queries.clear()

        def rebind() -> None:
            answers.append(str(denied))

        change_answers = rebind
        assert (
            probe.observe(tls + "/first?synthetic-secret-query=yes", "GET", 2).outcome == "SUCCESS"
        )
        change_answers = None
        before_connects = len(connects)
        assert queries == dns_pair
        assert probe.observe(tls, "GET", 2).code == "destination_denied"
        assert len(connects) == before_connects and queries == dns_pair * 2
        answers[:] = [str(address), "::1" if version == 4 else "127.0.0.1"]
        assert probe.observe(tls, "GET", 2).code == "destination_denied"
        assert len(connects) == before_connects
        assert "synthetic-secret-query" not in caplog.text
        for requested, peer in connects:
            assert peer == requested and ipaddress.ip_address(peer[0]) == address
        print(
            f"IPv{version}: peer={address} TCP connections={len(connects)} "
            "GET/HEAD Host/SNI/SAN verified"
        )

    with dns_fixture([str(address)], truncated=True) as (dns_port, _):
        probe = HTTPProbe(
            DestinationPolicy(extra_ports=ports, internal=allowed),
            Resolver(ipaddress.IPv4Address("127.0.0.1"), dns_port),
        )
        assert probe.observe(plain, "GET", 2).code == "dns_failed"
        assert len(connects) == before_connects


def test_public_default_ports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every address used here belongs to the test container on an internal bridge."""
    address4 = ipaddress.IPv4Address("93.184.216.34")
    address6 = ipaddress.IPv6Address("2606:2800:220:1::2")
    original = socket.socket.connect
    peers: list[tuple[str, int]] = []

    def trace(sock: socket.socket, requested: tuple[str, int]) -> None:
        if sock.type == socket.SOCK_STREAM:
            assert ipaddress.ip_address(requested[0]) in (address4, address6)
        original(sock, requested)
        if sock.type == socket.SOCK_STREAM:
            peer = sock.getpeername()
            peers.append((peer[0], peer[1]))

    monkeypatch.setattr(socket.socket, "connect", trace)
    server, _ = tls_contexts(tmp_path, (address4, address6))
    for address in (address4, address6):
        with (
            dns_fixture([str(address)]) as (dns_port, _),
            endpoint(address, None, port=80) as (_, plain_hosts, _),
            endpoint(address, server, port=443) as (_, tls_hosts, sni),
        ):
            probe = HTTPProbe(
                DestinationPolicy(),
                Resolver(ipaddress.IPv4Address("127.0.0.1"), dns_port),
                ca_file=tmp_path / "certificate.pem",
            )
            assert probe.observe("http://probe.test/", "GET", 2).outcome == "SUCCESS"
            assert probe.observe(f"http://{literal(address)}/", "HEAD", 2).outcome == "SUCCESS"
            assert probe.observe("https://probe.test/", "GET", 2).outcome == "SUCCESS"
            assert probe.observe(f"https://{literal(address)}/", "HEAD", 2).outcome == "SUCCESS"
            expected = [str(address), str(address)]
            assert peers[-4:] == [(host, 80) for host in expected] + [
                (host, 443) for host in expected
            ]
            assert plain_hosts == tls_hosts == ["probe.test", literal(address)]
            assert sni == ["probe.test", None]
            print(f"IPv{address.version}: default ports and fixture-local public peer {address}")


def test_refusal_has_no_alternate_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address4, address6 = fixture_addresses()
    original = socket.socket.connect
    attempts: list[str] = []

    def trace(sock: socket.socket, requested: tuple[str, int]) -> None:
        if sock.type == socket.SOCK_STREAM:
            attempts.append(requested[0])
        original(sock, requested)

    monkeypatch.setattr(socket.socket, "connect", trace)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed:
        closed.bind((str(address4), 0))
        port = closed.getsockname()[1]
        with (
            dns_fixture([str(address4), str(address6)]) as (dns_port, queries),
            endpoint(address6, None, port=port) as (_, hosts, _),
        ):
            probe = HTTPProbe(
                DestinationPolicy(
                    extra_ports=frozenset({port}),
                    internal=tuple(map(ipaddress.ip_network, (address4, address6))),
                ),
                Resolver(ipaddress.IPv4Address("127.0.0.1"), dns_port),
            )
            result = probe.observe(f"http://probe.test:{port}/", "GET", 2)
            assert result.outcome == "FAILURE" and result.code == "connection_refused"
            assert attempts == [str(address4)] and hosts == []
            assert queries == [("probe.test.", "A"), ("probe.test.", "AAAA")]
            print("Two eligible DNS answers: one refused IPv4 dial, IPv6 listener untouched")


def test_peer_mismatch_aborts_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    address, _ = fixture_addresses()
    with endpoint(address, None) as (port, hosts, _):
        original = socket.socket.getpeername

        def wrong_peer(sock: socket.socket) -> tuple[str, int]:
            actual = original(sock)
            assert actual == (str(address), port)
            return actual[0], port + 1

        monkeypatch.setattr(socket.socket, "getpeername", wrong_peer)
        probe = HTTPProbe(
            DestinationPolicy(
                extra_ports=frozenset({port}), internal=(ipaddress.ip_network(address),)
            ),
            Resolver(ipaddress.IPv4Address("127.0.0.1"), 1),
        )
        result = probe.observe(f"http://{address}:{port}/", "GET", 2)
        assert result.outcome == "ERROR" and result.code == "peer_mismatch"
        assert not hosts


def test_missing_ip_san_aborts_tls(tmp_path: Path) -> None:
    address, _ = fixture_addresses()
    dns_certificate, _ = tls_contexts(tmp_path, ())
    with (
        dns_fixture([str(address)]) as (dns_port, _),
        endpoint(address, dns_certificate) as (port, hosts, sni),
    ):
        probe = HTTPProbe(
            DestinationPolicy(
                extra_ports=frozenset({port}),
                internal=(ipaddress.ip_network(address),),
            ),
            Resolver(ipaddress.IPv4Address("127.0.0.1"), dns_port),
            ca_file=tmp_path / "certificate.pem",
        )
        assert probe.observe(f"https://probe.test:{port}/", "GET", 2).outcome == "SUCCESS"
        assert probe.observe(f"https://{address}:{port}/", "GET", 2).code == "certificate_invalid"
        assert hosts == [f"probe.test:{port}"] and sni == ["probe.test", None]


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (httpx.PoolTimeout, "transport_pool_unavailable"),
        (httpx.ReadTimeout, "transport_timeout_before_dial"),
    ],
)
def test_timeout_before_numeric_dial_is_platform_error(
    monkeypatch: pytest.MonkeyPatch, exception: type[httpx.TimeoutException], code: str
) -> None:
    def fail_before_dial(*_args: object) -> httpx.Response:
        raise exception("fixture transport failure")

    address, _ = fixture_addresses()
    probe = HTTPProbe(
        DestinationPolicy(internal=(ipaddress.ip_network(address),)),
        Resolver(ipaddress.IPv4Address("127.0.0.1"), 1),
    )
    prepared = probe.prepare(f"http://{address}/", "GET", 2)
    assert isinstance(prepared, PreparedProbe)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail_before_dial)
    observed = probe.send(prepared)
    assert (observed.outcome, observed.code) == ("ERROR", code)
    assert observed.dial_started_monotonic is observed.latency_seconds is None
