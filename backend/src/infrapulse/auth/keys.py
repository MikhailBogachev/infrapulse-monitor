import base64
import binascii
import json
import re
from dataclasses import dataclass, field

KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


def decode_key(value: object) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,86}", value):
        raise ValueError("Invalid authentication key")
    try:
        key = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except binascii.Error:
        raise ValueError("Invalid authentication key") from None
    if (
        len(key) < 32
        or len(set(key)) < 16
        or base64.urlsafe_b64encode(key).rstrip(b"=").decode("ascii") != value
    ):
        raise ValueError("Invalid authentication key")
    return key


@dataclass(frozen=True)
class AuthKeys:
    active: str
    signing: dict[str, bytes] = field(repr=False)
    refresh: bytes = field(repr=False)

    @classmethod
    def load(cls, keyring: str, refresh_key: str) -> "AuthKeys":
        try:
            ring = json.loads(keyring)
            if set(ring) != {"active", "keys"} or not isinstance(ring["keys"], dict):
                raise ValueError
            active = ring["active"]
            if not isinstance(active, str) or active not in ring["keys"]:
                raise ValueError
            signing = {}
            for key_id, value in ring["keys"].items():
                if not KEY_ID.fullmatch(key_id):
                    raise ValueError
                signing[key_id] = decode_key(value)
            refresh = decode_key(refresh_key)
            if refresh in signing.values() or len(set(signing.values())) != len(signing):
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError):
            raise RuntimeError("Invalid authentication key material") from None
        return cls(active, signing, refresh)
