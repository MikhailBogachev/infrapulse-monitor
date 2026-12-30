"""Direct socket assertions that exercise Linux enforcement independently of the probe."""

import socket
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from egress_fixture import bind_listener, family, ready, refused, shutdown_requested

READY = Path("/tmp/fixture-workload-ready")
DNS_PAYLOAD = b"fixture-dns"


def dns_exchange(address: str) -> None:
    with socket.socket(family(address), socket.SOCK_DGRAM) as client:
        client.settimeout(0.3)
        client.connect((address, 53))
        client.send(DNS_PAYLOAD)
        assert client.recv(64) == DNS_PAYLOAD


def quarantined() -> None:
    from infrapulse.egress.start import admitted

    assert not READY.exists() and not admitted()
    assert socket.if_nameindex() == [(1, "lo")]
    refused(("10.213.73.2", "fd42:213:73::2"), 18080)


def verify() -> None:
    end = time.monotonic() + 2
    while not READY.exists():
        assert time.monotonic() < end, "Workload did not start"
        time.sleep(0.05)
    ready("db", ("10.213.70.2", "fd42:213:70::2"), (5432,))
    ready("amqp", ("10.213.70.3", "fd42:213:70::3"), (5672,))
    from infrapulse.egress.installation import POLICY_FILE, Installation

    resolver = Installation.read(POLICY_FILE).resolver
    ready("dns", (str(resolver),), (53,))
    dns_exchange(str(resolver))
    ready("allowed", ("10.213.73.2", "fd42:213:73::2", "::ffff:10.213.73.2"), (18080,))
    refused(
        (
            "10.213.73.3",
            "fd42:213:73::3",
            "::ffff:10.213.73.3",
            "10.213.73.8",
            "fd42:213:73::8",
            "10.213.73.9",
            "fd42:213:73::9",
            "10.213.70.2",
            "fd42:213:70::2",
            "10.213.72.2",
            "fd42:213:72::2",
            "10.213.74.2",
            "fd42:213:74::2",
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
        ),
        18080,
    )
    refused(("10.213.70.3", "fd42:213:70::3"), 5432)
    refused(("10.213.73.2", "fd42:213:73::2"), 18081)
    other_dns = "10.213.72.2" if resolver.version == 6 else "fd42:213:72::2"
    refused((other_dns,), 53)
    try:
        dns_exchange(other_dns)
    except OSError:
        pass
    else:
        raise AssertionError("Unexpected UDP reply from the unapproved resolver peer")
    print("Verified raw dual-stack target, DB, broker, DNS, scope and host routing")


def main(action: str, *args: str) -> None:
    if action == "quarantined":
        quarantined()
    elif action == "workload":
        stopping = shutdown_requested()
        with ExitStack() as listeners:
            for address in ("127.0.0.1", "::1"):
                bind_listener(listeners, address, 18080)
            READY.touch()
            while not stopping():
                time.sleep(0.1)
    elif action == "verify":
        verify()
    elif action == "serve-dns":
        with socket.socket(family(args[0]), socket.SOCK_DGRAM) as listener:
            listener.bind((args[0], 53))
            while True:
                data, peer = listener.recvfrom(64)
                if data == DNS_PAYLOAD:
                    listener.sendto(data, peer)
    elif action == "wait-dns":
        deadline = time.monotonic() + 3
        while True:
            try:
                dns_exchange(args[0])
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
    else:
        raise SystemExit("Unknown fixture action")


if __name__ == "__main__":
    main(*sys.argv[1:])
