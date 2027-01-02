import asyncio
import fcntl
import os
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

LockKind = Literal["execution", "start"]


class LockUnavailable(Exception):
    """The lock is busy or its shared file could not be verified."""


class MonitorLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.descriptor = os.open(
            path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )

    def acquire(self) -> bool:
        try:
            fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        held = os.fstat(self.descriptor)
        named = self.path.lstat()
        if (
            not stat.S_ISREG(held.st_mode)
            or held.st_nlink != 1
            or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
        ):
            raise LockUnavailable
        self.identity = f"{held.st_dev}:{held.st_ino}"
        return True

    def close(self) -> None:
        if self.descriptor != -1:
            descriptor, self.descriptor = self.descriptor, -1
            os.close(descriptor)


@contextmanager
def _open_lock(root: Path, monitor_id: UUID, kind: LockKind) -> Iterator[MonitorLock]:
    if not isinstance(monitor_id, UUID):
        raise LockUnavailable
    try:
        # Never create the root. A missing mount must not produce private lock files.
        lock = MonitorLock(root / f"{monitor_id}.{kind}.lock")
    except OSError:
        raise LockUnavailable from None
    try:
        yield lock
    finally:
        lock.close()


def _try_acquire(lock: MonitorLock) -> bool:
    try:
        return lock.acquire()
    except OSError:
        raise LockUnavailable from None


@contextmanager
def try_lock(root: Path, monitor_id: UUID, kind: LockKind) -> Iterator[MonitorLock]:
    # Each child opens its own file description, after fork.
    with _open_lock(root, monitor_id, kind) as lock:
        if not _try_acquire(lock):
            raise LockUnavailable
        yield lock


@asynccontextmanager
async def lifecycle_lock(
    root: Path, monitor_id: UUID, *, timeout: float = 0.65
) -> AsyncIterator[None]:
    with _open_lock(root, monitor_id, "start") as lock:
        try:
            async with asyncio.timeout(timeout):
                while not _try_acquire(lock):
                    await asyncio.sleep(0.02)
        except TimeoutError:
            raise LockUnavailable from None
        yield


def matches_start_lock(root: Path, monitor_id: UUID, identity: str | None) -> bool:
    if identity is None:
        return True
    try:
        info = (root / f"{monitor_id}.start.lock").lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and f"{info.st_dev}:{info.st_ino}" == identity
    )
