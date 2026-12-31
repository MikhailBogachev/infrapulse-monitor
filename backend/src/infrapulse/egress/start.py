"""Proceed with the check worker only after the Linux host provisions this namespace."""

import hashlib
import os
import sys
import time
from pathlib import Path

from infrapulse.egress.installation import ADMISSION, POLICY_FILE


def receipt(policy: bytes, namespace: str) -> str:
    return f"{namespace} {hashlib.sha256(policy).hexdigest()}\n"


def admitted() -> bool:
    try:
        namespace = str(Path("/proc/self/ns/net").readlink())
        return ADMISSION.read_text() == receipt(POLICY_FILE.read_bytes(), namespace)
    except OSError:
        return False


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Missing check worker command")
    if os.environ.get("INFRAPULSE_ENVIRONMENT") in {"development", "testing"}:
        # The base Compose smoke worker is attached only to the internal control plane.
        os.execvp(sys.argv[1], sys.argv[1:])
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if admitted():
            os.execvp(sys.argv[1], sys.argv[1:])
        time.sleep(0.1)
    raise SystemExit("Check worker refused startup: host egress policy unavailable")


if __name__ == "__main__":
    main()
