import re
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address
from urllib.parse import quote, urlsplit, urlunsplit

from infrapulse.egress.policy import DestinationPolicy, literal_address

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
NUMERIC_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]*)")
BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


@dataclass(frozen=True)
class Target:
    url: str
    host: str
    authority: str
    port: int


def parse_target(value: str) -> Target:
    """Canonical HTTP(S) syntax shared by save-time and runtime validation."""
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Provide a valid HTTP or HTTPS URL.")
    if "\\" in value or BAD_ESCAPE.search(value):
        raise ValueError("Provide a valid HTTP or HTTPS URL.")
    url = urlsplit(value)
    if url.scheme not in {"http", "https"} or not url.netloc:
        raise ValueError("Provide a valid HTTP or HTTPS URL.")
    if "@" in url.netloc or "%" in url.netloc:
        raise ValueError("URL credentials and scoped addresses are forbidden.")
    if url.netloc.startswith("["):
        authority = re.fullmatch(r"\[([^\[\]]+)\](?::([0-9]+))?", url.netloc)
    else:
        authority = re.fullmatch(r"([^:\[\]]+)(?::([0-9]+))?", url.netloc)
    if authority is None:
        raise ValueError("Provide a valid URL host and port.")
    port = url.port
    if port == 0:
        raise ValueError("Provide a valid URL host and port.")

    if url.netloc.startswith("["):
        host = str(IPv6Address(authority[1]))
        header = f"[{host}]"
    else:
        host = normalize_host(authority[1])
        header = host

    default_port = 80 if url.scheme == "http" else 443
    if port is not None and port != default_port:
        header = f"{header}:{port}"
    path = quote(url.path or "/", safe="/%!$&'()*+,;=:@-._~")
    query = quote(url.query, safe="/?%!$&'()*+,;=:@-._~")
    canonical = urlunsplit((url.scheme, header, path, query, ""))
    return Target(canonical, host, header, port or default_port)


def normalize_target(value: str, policy: DestinationPolicy | None = None) -> str:
    """Check configuration syntax, port and literal eligibility without network I/O."""
    target = parse_target(value)
    current = policy if policy is not None else DestinationPolicy()
    if target.port not in current.ports:
        raise ValueError("The destination port is denied by policy.")
    address = literal_address(target.host)
    if address is not None and not current.permits(address, target.port):
        raise ValueError("The destination address is denied by policy.")
    return target.url


def normalize_host(host: str) -> str:
    name = host.encode("idna").decode("ascii").lower().removesuffix(".")
    try:
        address = ip_address(name)
    except ValueError:
        labels = name.split(".")
        if (
            len(name) > 253
            or any(not LABEL.fullmatch(label) for label in labels)
            or NUMERIC_LABEL.fullmatch(labels[-1])
        ):
            raise ValueError("Provide a valid DNS name or canonical IP address.") from None
        if name == "localhost" or name.endswith(".localhost"):
            raise ValueError("The destination name is denied by policy.") from None
        return name

    if host != str(address):
        raise ValueError("The destination address is denied by policy.")
    return str(address)
