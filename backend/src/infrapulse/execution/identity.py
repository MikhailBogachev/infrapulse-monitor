"""Linux process identity and read-only host attestations for cross-generation recovery."""

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

PROC = Path("/proc")
PROOFS = Path("/run/infrapulse-guard-exits")
GENERATION = re.compile(r"[0-9a-f]{32}-[1-9][0-9]*-[0-9]+")


def process_birth(pid: int) -> int:
    return int((PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19])


def generation(namespace_init: int = 1, *, host: bool = False) -> str:
    boot = UUID((PROC / "sys/kernel/random/boot_id").read_text().strip())
    anchor = str(namespace_init) if host else "self"
    namespace = (PROC / anchor / "ns/pid").stat().st_ino
    return f"{boot.hex}-{namespace}-{process_birth(namespace_init)}"


@dataclass(frozen=True)
class Owner:
    generation: str
    pid: int
    birth: int

    @classmethod
    def current(cls) -> "Owner":
        pid = os.getpid()
        parent = os.getppid()
        # A check child must have a live prefork parent in its own PID namespace.
        if parent <= 1 or (PROC / "self").readlink().name != str(pid):
            raise ValueError("Check child identity unavailable")
        owner = cls(generation(), pid, process_birth(pid))
        if os.getppid() != parent:
            raise ValueError("Check parent changed")
        return owner

    def exited(self, current: "Owner", proofs: Path) -> bool:
        if not GENERATION.fullmatch(self.generation) or self.pid <= 1 or self.birth < 0:
            return False
        try:
            if self.generation == current.generation:
                # A zombie still has a /proc entry. Wait for disappearance or exact PID reuse.
                try:
                    return process_birth(self.pid) != self.birth
                except FileNotFoundError:
                    # Confirm that this is still the same functioning procfs view.
                    return generation() == current.generation and (
                        process_birth(current.pid) == current.birth
                    )
            return host_attested(proofs, self.generation)
        except (OSError, ValueError, IndexError):
            return False


def host_attested(proofs: Path, previous: str) -> bool:
    # The deployment mounts a root-owned host directory read-only into the worker.
    root = proofs.lstat()
    if not stat.S_ISDIR(root.st_mode) or root.st_uid != 0 or root.st_mode & 0o022:
        return False
    fd = os.open(proofs / previous, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as proof:
        info = os.fstat(proof.fileno())
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and not info.st_mode & 0o022
            and proof.read(256) == f"{previous}\n".encode()
        )
