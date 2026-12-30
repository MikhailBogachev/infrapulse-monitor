"""Installation-owned destination policy shared by transport and Linux rule generation."""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

type Address = IPv4Address | IPv6Address
type Network = IPv4Network | IPv6Network

DEFAULT_PORTS = frozenset({80, 443})
INTERNAL = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
PUBLIC = (IPv4Network("0.0.0.0/0"), IPv6Network("2000::/3"))
# Special-use, transition, and metadata ranges are never enabled by an internal allowance.
DENIED = tuple(
    map(
        ip_network,
        (
            "0.0.0.0/8",
            "100.64.0.0/10",
            "127.0.0.0/8",
            "168.63.129.16/32",
            "169.254.0.0/16",
            "192.0.0.0/24",
            "192.0.2.0/24",
            "192.88.99.0/24",
            "198.18.0.0/15",
            "198.51.100.0/24",
            "203.0.113.0/24",
            "224.0.0.0/3",
            "2001::/23",
            "2001:db8::/32",
            "2002::/16",
            "3fff::/20",
            "fd00:ec2::254/128",
            "fd20:ce::254/128",
        ),
    )
)


def effective_address(address: Address) -> Address:
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def effective_network(network: Network) -> Network:
    if isinstance(network, IPv6Network) and network.network_address.ipv4_mapped is not None:
        return IPv4Network((network.network_address.ipv4_mapped, network.prefixlen - 96))
    return network


def in_ranges(address: Address, ranges: tuple[Network, ...]) -> bool:
    return any(address in network for network in ranges)


@dataclass(frozen=True)
class DestinationPolicy:
    extra_ports: frozenset[int] = frozenset()
    internal: tuple[Network, ...] = ()
    protected: tuple[Network, ...] = ()

    def __post_init__(self) -> None:
        if any(type(port) is not int or not 1 <= port <= 65535 for port in self.extra_ports):
            raise ValueError("Invalid operator port")
        object.__setattr__(self, "internal", tuple(map(effective_network, self.internal)))
        object.__setattr__(self, "protected", tuple(map(effective_network, self.protected)))
        if any(
            not (
                in_ranges(cidr.network_address, INTERNAL)
                and in_ranges(cidr.broadcast_address, INTERNAL)
            )
            for cidr in self.internal
        ):
            raise ValueError("Internal allowances must be within eligible private networks")

    @property
    def ports(self) -> frozenset[int]:
        return DEFAULT_PORTS | self.extra_ports

    @property
    def denied(self) -> tuple[Network, ...]:
        directed_broadcasts = tuple(
            IPv4Network(cidr.broadcast_address)
            for cidr in self.internal
            if isinstance(cidr, IPv4Network) and cidr.prefixlen <= 30
        )
        return DENIED + self.protected + directed_broadcasts

    def permits(self, address: Address, port: int) -> bool:
        address = effective_address(address)
        if isinstance(address, IPv6Address) and address.scope_id is not None:
            return False
        if port not in self.ports or in_ranges(address, self.denied):
            return False
        if in_ranges(address, INTERNAL):
            return in_ranges(address, self.internal)
        return in_ranges(address, PUBLIC)


def literal_address(host: str) -> Address | None:
    try:
        return ip_address(host)
    except ValueError:
        return None
