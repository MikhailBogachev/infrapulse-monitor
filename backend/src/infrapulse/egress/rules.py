"""Render nftables rules for the worker namespace and its Linux host."""

from ipaddress import IPv4Network, IPv6Network, collapse_addresses

from infrapulse.egress.installation import Installation
from infrapulse.egress.policy import INTERNAL, PUBLIC, Address, Network

WORKER_TABLE = "infrapulse_check_worker"
HOST_TABLE = "infrapulse_check_host"


def _set(values: tuple[Network, ...], version: int) -> str:
    if version == 4:
        ipv4 = [network for network in values if isinstance(network, IPv4Network)]
        items = ", ".join(map(str, collapse_addresses(ipv4)))
    else:
        ipv6 = [network for network in values if isinstance(network, IPv6Network)]
        items = ", ".join(map(str, collapse_addresses(ipv6)))
    return "{ " + items + " }"


def _family(address: Address) -> str:
    return "ip" if address.version == 4 else "ip6"


def _destinations(installation: Installation) -> str:
    policy = installation.policy
    ports = "{ " + ", ".join(map(str, sorted(policy.ports))) + " }"
    rules = [
        f"{_family(peer)} daddr {peer} tcp dport {port} counter accept"
        for peers, port in ((installation.database, 5432), (installation.broker, 5672))
        for peer in peers
    ]
    resolver = installation.resolver
    rules.append(
        f"{_family(resolver)} daddr {resolver} "
        "meta l4proto { tcp, udp } th dport 53 counter accept"
    )
    for family, version in (("ip", 4), ("ip6", 6)):
        rules.append(f"{family} daddr {_set(policy.denied, version)} counter drop")
        if any(network.version == version for network in policy.internal):
            rules.append(
                f"{family} daddr {_set(policy.internal, version)} tcp dport {ports} accept"
            )
        rules.append(f"{family} daddr {_set(INTERNAL, version)} counter drop")
        rules.append(f"{family} daddr {_set(PUBLIC, version)} tcp dport {ports} counter accept")
    rules.append("counter drop")
    return "\n    ".join(rules)


def worker_rules(installation: Installation) -> str:
    return f"""table inet {WORKER_TABLE} {{
  chain output {{
    type filter hook output priority -5; policy drop;
    oifname "lo" counter drop
    ip6 hoplimit 255 icmpv6 type {{ nd-neighbor-solicit, nd-neighbor-advert }} accept
    ct state invalid drop
    ct status dnat counter drop
    {_destinations(installation)}
  }}
  chain input {{
    type filter hook input priority -5; policy drop;
    iifname "lo" counter drop
    ip6 hoplimit 255 icmpv6 type {{ nd-neighbor-solicit, nd-neighbor-advert }} accept
    ct state established,related accept
  }}
}}
"""


def host_rules(installation: Installation) -> str:
    control, edge = installation.control, installation.edge
    bridges = f'iifname {{ "{control.bridge}", "{edge.bridge}" }}'
    ipv4 = f"{bridges} ip saddr {{ {control.ipv4.ip}, {edge.ipv4.ip} }}"
    ipv6 = f"{bridges} ip6 saddr {{ {control.ipv6.ip}, {edge.ipv6.ip} }}"
    return f"""table inet {HOST_TABLE} {{
  counter host_block_v4 {{}}
  counter host_block_v6 {{}}
  counter translated_block_v4 {{}}
  counter translated_block_v6 {{}}
  chain input {{
    type filter hook input priority -5; policy accept;
    ip6 hoplimit 255 icmpv6 type {{ nd-neighbor-solicit, nd-neighbor-advert }} accept
    {ipv4} counter name host_block_v4 drop
    {ipv6} counter name host_block_v6 drop
  }}
  chain forward {{
    type filter hook forward priority -5; policy accept;
    {ipv4} jump check_worker
    {ipv6} jump check_worker
  }}
  chain check_worker {{
    ct status dnat meta nfproto ipv4 counter name translated_block_v4 drop
    ct status dnat meta nfproto ipv6 counter name translated_block_v6 drop
    {_destinations(installation)}
  }}
}}
"""
