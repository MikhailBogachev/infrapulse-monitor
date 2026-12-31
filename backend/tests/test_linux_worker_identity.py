import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from infrapulse.egress import linux

CONTAINER_ID = "a" * 64
SHORT_ID = CONTAINER_ID[:12]
PID = 431
START = "2026-12-30T12:00:00.000000000Z"


@dataclass
class WorkerFixture:
    process: Path
    policy: Path
    receipt: Path
    commands: list[tuple[str, ...]]
    before_inspect: Callable[[int, dict[str, Any]], None] | None = None

    def run(self, *args: str, **kwargs: object) -> str:
        self.commands.append(args)
        match args:
            case ("ip", "-j", "link", "show"):
                return "[]"
            case ("ip", "-j", "-d", "link", "show", "dev", _):
                return '[{"linkinfo": {"info_kind": "bridge"}}]'
            case ("docker", _, "inspect", "--type=container", identifier):
                inspection = sum(command[:1] == ("docker",) for command in self.commands)
                assert identifier == (SHORT_ID if inspection == 1 else CONTAINER_ID)
                assert inspection <= 2
                info = {
                    "Id": CONTAINER_ID,
                    "State": {"Status": "running", "Running": True, "Pid": PID, "StartedAt": START},
                    "HostConfig": {
                        "NetworkMode": "none",
                        "ReadonlyRootfs": True,
                        "Privileged": False,
                        "CapAdd": None,
                        "CapDrop": ["ALL"],
                        "SecurityOpt": ["no-new-privileges"],
                        "PidMode": "",
                        "RestartPolicy": {"Name": "no"},
                        "Tmpfs": {str(linux.ADMISSION.parent): "rw,mode=0755"},
                    },
                    "Config": {
                        "User": "10001:10001",
                        "Labels": {
                            "com.docker.compose.service": "worker-checks",
                            "org.infrapulse.egress": "host-managed",
                        },
                    },
                }
                if self.before_inspect is not None:
                    self.before_inspect(inspection, info)
                return json.dumps([info])
            case _:
                pytest.fail(f"Unexpected provisioning command: {args}")


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkerFixture:
    proc = tmp_path / "proc"
    process = proc / str(PID)
    for entry in (process, proc / "self", proc / "1"):
        (entry / "ns").mkdir(parents=True)
        (entry / "ns/net").touch()
    (process / "stat").write_text(f"{PID} (proc ) with spaces) S 1\n")
    (process / "cgroup").write_text(f"0::/system.slice/docker-{CONTAINER_ID}.scope\n")
    policy = tmp_path / "policy.json"
    policy.write_bytes(Path("infra/egress-policy.example.json").read_bytes())
    root = tmp_path / "worker-root"
    (process / "root").symlink_to(root)
    ready = root / linux.ADMISSION.relative_to("/")
    ready.parent.mkdir(parents=True)
    (root / linux.POLICY_FILE.relative_to("/")).write_bytes(policy.read_bytes())

    fixture = WorkerFixture(process, policy, ready, [])
    monkeypatch.setattr(linux, "PROC", proc)
    monkeypatch.setattr(linux, "run", fixture.run)
    return fixture


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("foreign-cgroup", "opened process does not belong"),
        ("changed-start", "changed during namespace acquisition"),
        ("exited", "no longer live"),
        ("process-replaced", "process or network namespace changed"),
        ("namespace-changed", "process or network namespace changed"),
        ("unreadable-cgroup", "cgroup"),
        ("host-namespace", "Refusing to modify the host network namespace"),
    ],
)
def test_refuses_unconfirmed_identity_before_provisioning(
    worker: WorkerFixture, change: str, error: str
) -> None:
    def change_identity(inspection: int, info: dict[str, Any]) -> None:
        if inspection == 1 and change == "foreign-cgroup":
            # The numeric PID and both daemon snapshots still agree.
            (worker.process / "cgroup").write_text(
                "0::/system.slice/docker-" + "b" * 64 + ".scope\n"
            )
        if inspection == 1 and change == "host-namespace":
            host_ns = worker.process.parent / "1/ns/net"
            (worker.process / "ns/net").unlink()
            (worker.process / "ns/net").symlink_to(host_ns)
        if inspection == 2:
            if change == "changed-start":
                info["State"]["StartedAt"] = "2026-12-30T12:00:01.000000000Z"
            elif change == "exited":
                (worker.process / "stat").write_text(f"{PID} (exited) Z 1\n")
            elif change == "process-replaced":
                worker.process.rename(worker.process.with_name("previous"))
                worker.process.mkdir()
            elif change == "namespace-changed":
                replacement = worker.process / "ns/replacement"
                replacement.touch()
                replacement.replace(worker.process / "ns/net")
            elif change == "unreadable-cgroup":
                (worker.process / "cgroup").unlink()

    worker.before_inspect = change_identity
    with pytest.raises((RuntimeError, FileNotFoundError), match=error):
        linux._apply(SHORT_ID, worker.policy)

    assert not list(worker.receipt.parent.iterdir())
    assert len(worker.commands) == (4 if change == "host-namespace" else 5)


@pytest.mark.parametrize(
    "cgroup",
    [f"0::/system.slice/docker-{CONTAINER_ID}.scope\n", f"2:cpu:/docker/{CONTAINER_ID}\n"],
)
def test_matching_worker_generation_yields_pinned_namespace(
    worker: WorkerFixture, cgroup: str
) -> None:
    (worker.process / "cgroup").write_text(cgroup)
    with linux.namespace_worker(SHORT_ID) as (namespace, root, identity):
        expected = (worker.process / "ns/net").stat()
        assert os.path.samestat(os.fstat(namespace), expected)
        assert identity == f"net:[{expected.st_ino}]"
        assert root.parent.parent == worker.process.parent / "self/fd"
    with pytest.raises(OSError):
        os.fstat(namespace)
    assert len(worker.commands) == 2
