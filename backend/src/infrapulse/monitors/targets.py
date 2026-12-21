import re
from ipaddress import IPv6Address, ip_address
from urllib.parse import quote, urlsplit, urlunsplit

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
NUMERIC_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]*)")
BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


def normalize_target(value: str) -> str:
    """Parse HTTP(S) configuration under the default local policy without resolving the host."""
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
    if port is not None and port not in {80, 443}:
        raise ValueError("The destination port is denied by policy.")

    host = authority[1]
    if url.netloc.startswith("["):
        address = IPv6Address(host)
        effective = address.ipv4_mapped or address
        if not effective.is_global or effective.is_multicast or address.is_site_local:
            raise ValueError("The destination address is denied by policy.")
        host = f"[{address}]"
    else:
        host = normalize_host(host)

    default_port = 80 if url.scheme == "http" else 443
    if port is not None and port != default_port:
        host = f"{host}:{port}"
    path = quote(url.path or "/", safe="/%!$&'()*+,;=:@-._~")
    query = quote(url.query, safe="/?%!$&'()*+,;=:@-._~")
    return urlunsplit((url.scheme, host, path, query, ""))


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

    if host != str(address) or not address.is_global or address.is_multicast:
        raise ValueError("The destination address is denied by policy.")
    return str(address)
