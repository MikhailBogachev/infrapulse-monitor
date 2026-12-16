"""Create missing, project-local credentials for the isolated development stack."""

import argparse
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile


def create_secret(path: Path, value: str) -> None:
    if path.exists():
        return
    with NamedTemporaryFile(mode="w", dir=path.parent) as secret:
        secret.write(value + "\n")
        secret.flush()
        os.fchmod(secret.fileno(), 0o444)
        try:
            os.link(secret.name, path)
        except FileExistsError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=Path(".secrets"))
    args = parser.parse_args()
    directory: Path = args.directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        parser.error(f"Credential directory must be private: {directory}")
    for name in ("admin", "migration", "db", "broker", "redis"):
        create_secret(directory / f"infrapulse_{name}_password", token_urlsafe(36))
    create_secret(
        directory / "infrapulse_jwt_keyring",
        json.dumps({"active": "initial", "keys": {"initial": token_urlsafe(32)}}),
    )
    create_secret(directory / "infrapulse_refresh_key", token_urlsafe(32))
    create_secret(directory / "infrapulse_cursor_key", token_urlsafe(32))


if __name__ == "__main__":
    main()
