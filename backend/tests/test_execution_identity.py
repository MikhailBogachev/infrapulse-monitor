from pathlib import Path

import pytest
from infrapulse.execution import host_exit, identity
from infrapulse.execution.identity import Owner

GENERATION = "9" * 32 + "-400-30"
OTHER = "9" * 32 + "-500-90"


def test_exit_requires_exact_incarnation_or_trusted_generation(monkeypatch, tmp_path):
    current = Owner(GENERATION, 100, 18)
    prior = Owner(GENERATION, 120, 25)

    def birth(pid):
        assert pid in (100, 120)
        return 18 if pid == 100 else 25

    monkeypatch.setattr(identity, "process_birth", birth)
    assert not prior.exited(current, tmp_path)
    assert Owner(GENERATION, 120, 24).exited(current, tmp_path)
    assert not Owner(OTHER, 120, 24).exited(current, tmp_path)

    def missing(pid):
        if pid == 120:
            raise FileNotFoundError
        return birth(pid)

    monkeypatch.setattr(identity, "process_birth", missing)
    monkeypatch.setattr(identity, "generation", lambda: GENERATION)
    assert prior.exited(current, tmp_path)
    monkeypatch.setattr(identity, "generation", lambda: OTHER)
    assert not prior.exited(current, tmp_path)


def test_exit_claim_rejects_writable_or_symlink_proof(tmp_path):
    candidate = tmp_path / OTHER
    unrelated = tmp_path / "unrelated"
    unrelated.write_text(OTHER + "\n")
    candidate.symlink_to(unrelated)
    previous = Owner(OTHER, 33, 2)
    assert not previous.exited(Owner(GENERATION, 60, 7), tmp_path)
    candidate.unlink()
    candidate.write_text(OTHER + "\n")
    candidate.chmod(0o666)
    assert not previous.exited(Owner(GENERATION, 60, 7), tmp_path)


def test_host_attestation_requires_container_cgroup_and_exact_process_exit(
    monkeypatch, tmp_path: Path
):
    container = "a" * 64
    group = tmp_path / f"docker-{container}.scope"
    group.mkdir()
    (tmp_path / "cgroup.controllers").write_text("cpu memory")
    events = group / "cgroup.events"
    events.write_text("populated 1\n")
    saved = host_exit.Snapshot(container, "start", GENERATION, str(group), {"120": 700})
    state = {"State": {"StartedAt": "start", "Status": "running", "Pid": 120}}
    monkeypatch.setattr(host_exit, "CGROUP", tmp_path)
    monkeypatch.setattr(host_exit, "inspect", lambda _: state)
    monkeypatch.setattr(host_exit, "generation", lambda: OTHER)
    monkeypatch.setattr(host_exit, "process_birth", lambda _: 700)
    with pytest.raises(ValueError, match="container has not exited"):
        host_exit.verify_exit(saved)
    state["State"].update(Status="exited", Pid=0)
    with pytest.raises(ValueError, match="cgroup still has live processes"):
        host_exit.verify_exit(saved)
    events.write_text("populated 0\n")
    with pytest.raises(ValueError, match="has not been reaped"):
        host_exit.verify_exit(saved)
    monkeypatch.setattr(host_exit, "process_birth", lambda _: 701)
    host_exit.verify_exit(saved)
    state["State"]["StartedAt"] = "restart"
    with pytest.raises(ValueError, match="container has not exited"):
        host_exit.verify_exit(saved)
