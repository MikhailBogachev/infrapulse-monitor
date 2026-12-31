"""Provision a disconnected production check worker on a native Linux Docker host."""

import argparse
import fcntl
import json
import logging
import os
import re
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from infrapulse.egress.installation import ADMISSION, POLICY_FILE, Installation, Link
from infrapulse.egress.rules import HOST_TABLE, WORKER_TABLE, host_rules, worker_rules
from infrapulse.egress.start import receipt

log = logging.getLogger(__name__)
DOCKER = ("docker", "--host=unix:///var/run/docker.sock")
PROC = Path("/proc")


def run(*args: str, data: str | None = None, fd: int | None = None) -> str:
    process = subprocess.run(
        args,
        input=data,
        capture_output=True,
        text=True,
        timeout=10,
        pass_fds=(fd,) if fd is not None else (),
    )
    if process.returncode:
        raise RuntimeError(f"{args[0]} failed: {process.stderr.strip()}")
    return process.stdout


def _read_process_file(proc: int, name: str) -> str:
    with os.fdopen(os.open(name, os.O_RDONLY, dir_fd=proc), encoding="utf-8") as file:
        return file.read()


def _confirm_worker(
    container_id: str, started_at: str, process: Path, proc: int, namespace: int
) -> None:
    (current,) = json.loads(run(*DOCKER, "inspect", "--type=container", container_id))
    state = current["State"]
    if (
        current["Id"] != container_id
        or state["Status"] != "running"
        or not state["Running"]
        or state["Pid"] != int(process.name)
        or state["StartedAt"] != started_at
    ):
        raise RuntimeError("The check worker changed during namespace acquisition")

    # Docker's cgroupfs and systemd drivers include the full container ID.
    cgroups = (line.split(":", 2) for line in _read_process_file(proc, "cgroup").splitlines())
    components = {container_id, f"docker-{container_id}.scope"}
    if not any(
        len(entry) == 3 and components.intersection(entry[2].split("/")) for entry in cgroups
    ):
        raise RuntimeError("The opened process does not belong to the check worker")

    if not (
        os.path.samestat(os.fstat(proc), process.stat())
        and os.path.samestat(os.fstat(namespace), os.stat("ns/net", dir_fd=proc))
    ):
        raise RuntimeError("The check worker process or network namespace changed")
    # The comm field can contain spaces and closing parentheses.
    status = _read_process_file(proc, "stat").rpartition(") ")[2].split(maxsplit=1)
    if not status or status[0] not in {"R", "S", "D", "T", "t", "I"}:
        raise RuntimeError("The check worker process is no longer live")


@contextmanager
def namespace_worker(container: str) -> Iterator[tuple[int, Path, str]]:
    if re.fullmatch(r"[a-f0-9]{12,64}", container) is None:
        raise ValueError("Provide the approved check worker container ID")
    (info,) = json.loads(run(*DOCKER, "inspect", "--type=container", container))
    state, config = info["State"], info["HostConfig"]
    labels = info["Config"]["Labels"]
    container_id, started_at = info["Id"], state["StartedAt"]
    if (
        not state["Running"]
        or state["Pid"] <= 1
        or config["NetworkMode"] != "none"
        or not config["ReadonlyRootfs"]
        or config["Privileged"]
        or config["CapAdd"]
        or "ALL" not in config["CapDrop"]
        or "no-new-privileges" not in " ".join(config["SecurityOpt"])
        or config["PidMode"]
        or config["RestartPolicy"]["Name"] not in ("", "no")
        or labels.get("com.docker.compose.service") != "worker-checks"
        or labels.get("org.infrapulse.egress") != "host-managed"
        or str(ADMISSION.parent) not in config["Tmpfs"]
        or info["Config"]["User"] != "10001:10001"
    ):
        raise RuntimeError("The container lacks the required production isolation configuration")
    if (
        re.fullmatch(r"[a-f0-9]{64}", container_id) is None
        or not container_id.startswith(container)
        or not started_at
    ):
        raise RuntimeError("The check worker container identity is unavailable")

    process = PROC / str(state["Pid"])
    proc = os.open(process, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open("ns/net", os.O_RDONLY, dir_fd=proc)
        try:
            namespace = os.fstat(fd)
            if any(
                os.path.samestat(namespace, (PROC / pid / "ns/net").stat()) for pid in ("self", "1")
            ):
                raise RuntimeError("Refusing to modify the host network namespace")
            _confirm_worker(container_id, started_at, process, proc, fd)
            yield fd, PROC / "self/fd" / str(proc) / "root", f"net:[{namespace.st_ino}]"
        finally:
            os.close(fd)
    finally:
        os.close(proc)


def inside(fd: int, *args: str, data: str | None = None) -> str:
    return run("nsenter", f"--net=/proc/self/fd/{fd}", *args, data=data, fd=fd)


def attach(fd: int, link: Link, interface: str, outer: str) -> None:
    # Create the peer directly inside the pinned namespace.
    run(
        "ip",
        "link",
        "add",
        outer,
        "type",
        "veth",
        "peer",
        "name",
        interface,
        "netns",
        f"/proc/self/fd/{fd}",
        fd=fd,
    )
    run("ip", "link", "set", outer, "master", link.bridge, "up")
    inside(fd, "ip", "link", "set", interface, "addrgenmode", "none")
    inside(fd, "ip", "addr", "add", str(link.ipv4), "dev", interface)
    inside(fd, "ip", "-6", "addr", "add", str(link.ipv6), "dev", interface, "nodad")
    inside(fd, "ip", "link", "set", interface, "up")


def apply(container: str, path: Path) -> None:
    if os.uname().sysname != "Linux" or os.geteuid() != 0:
        raise RuntimeError("Requires a native Linux host operator")
    if "Docker Desktop" in run(*DOCKER, "info", "--format", "{{.OperatingSystem}}"):
        raise RuntimeError("Requires native Linux Docker Engine")
    with Path("/run/lock/infrapulse-egress.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _apply(container, path)


def replace_table(table: str, rules: str) -> str:
    return f"add table inet {table}\ndelete table inet {table}\n{rules}"


def _apply(container: str, path: Path) -> None:
    policy_bytes = path.read_bytes()
    installation = Installation.from_bytes(policy_bytes)
    outer_control, outer_edge = "ip013-check-ct", "ip013-check-eg"
    if any(
        link["ifname"] in {outer_control, outer_edge}
        for link in json.loads(run("ip", "-j", "link", "show"))
    ):
        raise RuntimeError("The previous check worker attachment is still present")
    for link in (installation.control, installation.edge):
        (bridge,) = json.loads(run("ip", "-j", "-d", "link", "show", "dev", link.bridge))
        if bridge.get("linkinfo", {}).get("info_kind") != "bridge":
            raise RuntimeError("Required Linux bridge unavailable")
    with namespace_worker(container) as (ns, root, identity):
        ready = root / ADMISSION.relative_to("/")
        links = json.loads(inside(ns, "ip", "-j", "link", "show"))
        if ready.exists() or [link["ifname"] for link in links] != ["lo"]:
            raise RuntimeError("Provisioning requires a newly created disconnected worker")
        admission_dir = ready.parent.stat()
        if admission_dir.st_uid != 0 or stat.S_IMODE(admission_dir.st_mode) != 0o755:
            raise RuntimeError("Worker admission requires a host-controlled directory")
        if (root / POLICY_FILE.relative_to("/")).read_bytes() != policy_bytes:
            raise RuntimeError("Worker and host policy versions differ")
        downstream = replace_table(WORKER_TABLE, worker_rules(installation))
        upstream = replace_table(HOST_TABLE, host_rules(installation))
        run("nft", "--check", "-f", "-", data=upstream)
        inside(ns, "nft", "--check", "-f", "-", data=downstream)
        run("nft", "-f", "-", data=upstream)
        inside(ns, "nft", "-f", "-", data=downstream)
        expected_host = run("nft", "-s", "list", "table", "inet", HOST_TABLE)
        expected_worker = inside(ns, "nft", "-s", "list", "table", "inet", WORKER_TABLE)
        inside(
            ns,
            "sysctl",
            "-qw",
            "net.ipv6.conf.all.disable_ipv6=0",
            "net.ipv6.conf.default.disable_ipv6=0",
            "net.ipv6.conf.default.accept_ra=0",
            "net.ipv6.conf.default.autoconf=0",
            "net.ipv6.conf.default.accept_redirects=0",
            "net.ipv4.conf.default.accept_redirects=0",
        )
        attach(ns, installation.control, "control", outer_control)
        attach(ns, installation.edge, "edge", outer_edge)
        for family, gateway in zip(("-4", "-6"), installation.gateways, strict=True):
            inside(ns, "ip", family, "route", "add", "default", "via", str(gateway), "dev", "edge")
        if (
            run("nft", "-s", "list", "table", "inet", HOST_TABLE) != expected_host
            or inside(ns, "nft", "-s", "list", "table", "inet", WORKER_TABLE) != expected_worker
            or (root / POLICY_FILE.relative_to("/")).read_bytes() != policy_bytes
        ):
            raise RuntimeError("Active egress policy changed before worker admission")
        staged = ready.with_name("staged")
        staged.write_text(receipt(policy_bytes, identity))
        staged.chmod(0o644)
        staged.replace(ready)
        log.info(
            "Admitted check worker %s policy=%s namespace=%s",
            container,
            installation.version,
            identity,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--policy", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        apply(args.container, args.policy)
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"Check worker egress provisioning refused: {exc}\n")


if __name__ == "__main__":
    main()
