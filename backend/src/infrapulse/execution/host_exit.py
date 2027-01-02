"""Capture and attest an exact stopped worker generation on the native Docker host."""

import argparse
import json
import os
import re
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, cast

from infrapulse.execution.identity import GENERATION, PROC, generation, process_birth

CGROUP = Path("/sys/fs/cgroup")
HOST_PROOFS = Path("/var/lib/infrapulse/guard-exits")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Snapshot:
    container: str
    started_at: str
    generation: str
    cgroup: str
    processes: dict[str, int]


def inspect(container: str) -> dict[str, Any]:
    if not CONTAINER_ID.fullmatch(container):
        raise ValueError("A full check-worker container ID is required")
    result = subprocess.run(
        ["docker", "--host", "unix:///var/run/docker.sock", "container", "inspect", container],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
        env={key: value for key, value in os.environ.items() if not key.startswith("DOCKER_")},
    )
    (metadata,) = json.loads(result.stdout)
    labels = metadata["Config"]["Labels"]
    if (
        metadata["Id"] != container
        or metadata["HostConfig"]["PidMode"] not in ("", "private")
        or labels.get("com.docker.compose.service") != "worker-checks"
        or labels.get("org.infrapulse.egress") != "host-managed"
    ):
        raise ValueError("Expected a host-managed check worker with a private PID namespace")
    return cast(dict[str, Any], metadata)


def cgroup_of(pid: int, container: str) -> Path:
    entries = (PROC / str(pid) / "cgroup").read_text().splitlines()
    for entry in entries:
        if entry.startswith("0::/"):
            group = CGROUP / entry.removeprefix("0::/")
            if group.name in {container, f"docker-{container}.scope"}:
                return group
    raise ValueError("Cannot identify the dedicated Docker cgroup v2 subtree")


def capture(container: str) -> Snapshot:
    state = inspect(container)["State"]
    pid = state["Pid"]
    if state["Status"] != "running" or type(pid) is not int or pid <= 1:
        raise ValueError("Expected a running check-worker generation")
    current = generation(pid, host=True)
    if (PROC / str(pid) / "ns/pid").stat().st_ino == (PROC / "self/ns/pid").stat().st_ino:
        raise ValueError("Check worker shares the host PID namespace")
    group = cgroup_of(pid, container)
    processes: dict[str, int] = {}
    for entry in (group / "cgroup.threads").read_text().split():
        try:
            # Snapshot thread-group leaders. The later populated check covers
            # processes born after this snapshot and every descendant cgroup.
            status = (PROC / entry / "status").read_text().splitlines()
            leader = next(line.split()[1] for line in status if line.startswith("Tgid:"))
            processes[leader] = process_birth(int(leader))
        except FileNotFoundError:
            continue
    observed = inspect(container)["State"]
    if (
        observed["Status"] != "running"
        or observed["Pid"] != pid
        or observed["StartedAt"] != state["StartedAt"]
        or generation(pid, host=True) != current
        or cgroup_of(pid, container) != group
        or processes.get(str(pid)) != process_birth(pid)
    ):
        raise ValueError("Worker generation changed during capture")
    return Snapshot(container, state["StartedAt"], current, str(group), processes)


def verify_exit(snapshot: Snapshot) -> None:
    if (
        not GENERATION.fullmatch(snapshot.generation)
        or snapshot.generation.split("-", 1)[0] != generation().split("-", 1)[0]
    ):
        raise ValueError("Snapshot requires the same Linux host boot")
    # Missing cgroup metadata only proves removal when the host still exposes cgroup v2.
    (CGROUP / "cgroup.controllers").stat()
    group = Path(snapshot.cgroup)
    if (
        not group.is_relative_to(CGROUP)
        or ".." in group.parts
        or group.name not in {snapshot.container, f"docker-{snapshot.container}.scope"}
    ):
        raise ValueError("Unknown worker cgroup")
    state = inspect(snapshot.container)["State"]
    if (
        state["StartedAt"] != snapshot.started_at
        or state["Status"] != "exited"
        or state["Pid"] != 0
    ):
        raise ValueError("Previous container has not exited")
    try:
        if "populated 0" not in (group / "cgroup.events").read_text().splitlines():
            raise ValueError("Previous cgroup still has live processes")
    except FileNotFoundError:
        try:
            group.stat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Previous cgroup population is unavailable") from None
    for pid, birth in snapshot.processes.items():
        try:
            if process_birth(int(pid)) == birth:
                raise ValueError(f"Previous process {pid} has not been reaped")
        except FileNotFoundError:
            continue


def publish(path: Path, data: str, mode: int) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        source = Path(staged.name)
        try:
            staged.write(data.encode())
            staged.flush()
            os.fchmod(staged.fileno(), mode)
            os.fsync(staged.fileno())
            source.replace(path)
        finally:
            source.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proof-dir", type=Path, default=HOST_PROOFS)
    parser.add_argument("operation", choices=("capture", "attest"))
    parser.add_argument("container", help="Full container ID")
    args = parser.parse_args()
    try:
        directory = args.proof_dir
        info = directory.lstat()
        if (
            os.geteuid() != 0
            or info.st_uid != 0
            or info.st_mode & 0o022
            or not stat.S_ISDIR(info.st_mode)
            or not CONTAINER_ID.fullmatch(args.container)
        ):
            raise ValueError("A root-owned proof directory and full container ID are required")
        saved = directory / f".{args.container}.json"
        if args.operation == "capture":
            snapshot = capture(args.container)
            publish(saved, json.dumps(asdict(snapshot)) + "\n", 0o600)
        else:
            snapshot = Snapshot(**json.loads(saved.read_text()))
            if snapshot.container != args.container:
                raise ValueError("Snapshot container identity does not match")
            verify_exit(snapshot)
            publish(directory / snapshot.generation, f"{snapshot.generation}\n", 0o644)
        print(
            f"{args.operation}: container={snapshot.container} generation={snapshot.generation} "
            f"cgroup={snapshot.cgroup} recorded_processes={len(snapshot.processes)}"
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"Worker exit proof unavailable: {exc}\n")


if __name__ == "__main__":
    main()
