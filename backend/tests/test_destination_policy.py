from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest
from infrapulse.egress.dns import Resolver
from infrapulse.egress.installation import Installation
from infrapulse.egress.policy import DestinationPolicy
from infrapulse.egress.rules import host_rules, worker_rules
from infrapulse.egress.transport import HTTPProbe
from infrapulse.monitors.targets import normalize_target


@pytest.mark.parametrize(
    "host",
    [
        "0.0.0.0",
        "127.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "100.100.100.200",
        "198.18.0.1",
        "224.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fe80::1",
        "ff02::1",
        "fec0::1",
        "2001:db8::1",
        "2002::1",
        "64:ff9b::a00:1",
        "fd00:ec2::254",
        "fd20:ce::254",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_always_denied_before_dial(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = DestinationPolicy(
        extra_ports=frozenset({8443}),
        internal=(ip_network("fc00::/7"), ip_network("10.0.0.0/8")),
    )
    address = ip_address(host)
    authority = f"[{address}]" if address.version == 6 else host

    def unexpected(*args: object) -> None:
        pytest.fail("Forbidden literal reached a network path")

    monkeypatch.setattr(Resolver, "resolve", unexpected)
    monkeypatch.setattr(HTTPProbe, "_request", unexpected)
    probe = HTTPProbe(policy, Resolver(ip_address("192.168.1.1")))
    assert probe.observe(f"https://{authority}:8443", "GET", 1).code == "destination_denied"


def test_port_and_mapped_policy_match_local_configuration() -> None:
    literal = "https://[::ffff:10.245.1.2]:8443"
    policy = DestinationPolicy(
        extra_ports=frozenset({8443}), internal=(ip_network("::ffff:10.245.1.0/120"),)
    )
    with pytest.raises(ValueError):
        normalize_target(literal)
    assert normalize_target(literal, policy) == literal + "/"
    assert policy.permits(ip_address("10.245.1.2"), 8443)
    assert not policy.permits(ip_address("::ffff:10.245.2.2"), 8443)
    assert not policy.permits(ip_address("10.245.1.255"), 8443)


def test_linux_policy_uses_exact_service_ports_and_both_source_addresses() -> None:
    installation = Installation.read(Path("infra/egress-policy.example.json"))
    for rules in (worker_rules(installation), host_rules(installation)):
        assert "ip daddr 10.213.70.2 tcp dport 5432" in rules
        assert "ip6 daddr fd42:213:70::3 tcp dport 5672" in rules
        assert "ip daddr 10.213.72.2 meta l4proto { tcp, udp } th dport 53" in rules
        assert "ct status dnat" in rules
    assert "ip saddr { 10.213.70.4, 10.213.71.4 } jump check_worker" in host_rules(installation)
    assert "ip6 saddr { fd42:213:70::4, fd42:213:71::4 } jump check_worker" in host_rules(
        installation
    )
