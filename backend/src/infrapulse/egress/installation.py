"""Read the host-managed policy without using network or environment discovery."""

import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv6Interface, ip_address, ip_interface, ip_network
from pathlib import Path

from infrapulse.egress.policy import (
    DENIED,
    INTERNAL,
    PUBLIC,
    Address,
    DestinationPolicy,
    effective_address,
    in_ranges,
)

POLICY_FILE = Path("/run/infrapulse-policy.json")
ADMISSION = Path("/run/egress-admission/ready")


@dataclass(frozen=True)
class Link:
    bridge: str
    ipv4: IPv4Interface
    ipv6: IPv6Interface

    @classmethod
    def parse(cls, raw: dict[str, str]) -> "Link":
        bridge = raw["bridge"]
        ipv4, ipv6 = ip_interface(raw["ipv4"]), ip_interface(raw["ipv6"])
        if not (
            re.fullmatch(r"[a-zA-Z0-9_-]{1,15}", bridge)
            and isinstance(ipv4, IPv4Interface)
            and isinstance(ipv6, IPv6Interface)
            and ipv6.scope_id is None
            and ipv6.ip.ipv4_mapped is None
        ):
            raise ValueError("Invalid worker bridge configuration")
        return cls(bridge, ipv4, ipv6)


def _on_link(address: Address, interface: IPv4Interface | IPv6Interface) -> bool:
    return (
        address in interface.network
        and address != interface.ip
        and address not in (interface.network.network_address, interface.network.broadcast_address)
    )


@dataclass(frozen=True)
class Installation:
    version: str
    control: Link
    edge: Link
    gateways: tuple[Address, ...]
    database: tuple[Address, ...]
    broker: tuple[Address, ...]
    resolver: Address
    policy: DestinationPolicy

    @classmethod
    def read(cls, path: Path) -> "Installation":
        return cls.from_bytes(path.read_bytes())

    @classmethod
    def from_bytes(cls, source: bytes) -> "Installation":
        raw = json.loads(source)
        version = raw["version"]
        if not isinstance(version, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", version):
            raise ValueError("Invalid egress policy version")
        control, edge = Link.parse(raw["control"]), Link.parse(raw["edge"])
        if (
            control.bridge == edge.bridge
            or control.ipv4.network.overlaps(edge.ipv4.network)
            or control.ipv6.network.overlaps(edge.ipv6.network)
        ):
            raise ValueError("Worker bridges must be distinct")
        gateways = tuple(map(ip_address, raw["gateways"]))
        database = tuple(effective_address(ip_address(value)) for value in raw["database"])
        broker = tuple(effective_address(ip_address(value)) for value in raw["broker"])
        resolver = effective_address(ip_address(raw["resolver"]))
        for addresses, link in ((gateways, edge), (database, control), (broker, control)):
            if not (
                len(addresses) == 2
                and _on_link(addresses[0], link.ipv4)
                and _on_link(addresses[1], link.ipv6)
            ):
                raise ValueError("Service peers must be specified on the designated bridge")
        if set(database) & set(broker):
            raise ValueError("Database and broker require distinct service peers")
        if (
            in_ranges(resolver, DENIED)
            or not in_ranges(resolver, INTERNAL + PUBLIC)
            or resolver.is_loopback
            or resolver.is_link_local
            or resolver.is_multicast
            or resolver.is_unspecified
            or resolver in gateways + database + broker
            or resolver in (control.ipv4.ip, control.ipv6.ip, edge.ipv4.ip, edge.ipv6.ip)
            or getattr(resolver, "scope_id", None) is not None
        ):
            raise ValueError("The resolver must be a dedicated numeric peer")
        protected = (
            control.ipv4.network,
            control.ipv6.network,
            edge.ipv4.network,
            edge.ipv6.network,
            ip_network(resolver),
            *(ip_network(value) for value in raw["protected"]),
        )
        policy = DestinationPolicy(
            frozenset(raw["extra_ports"]),
            tuple(map(ip_network, raw["internal"])),
            protected,
        )
        return cls(version, control, edge, gateways, database, broker, resolver, policy)
