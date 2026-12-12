"""The fixed Worker's real run loop with a deterministic clock and no external services."""

import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from dlr.control.schemas.worker import REQUIRED_ISOLATION_CAPABILITIES
from dlr.worker import (
    agent_v4,
    consumer_v4,
    recovery_checkpoint_v4,
    recovery_execution_v4,
    sandbox,
    workspace,
    workspace_fs_v4,
)


@pytest.mark.parametrize(
    "scenario", ["ordinary", "covered", "slow_retry", "recovery", "stop", "lost"]
)
def test_registration_anchored_heartbeat_and_maintenance(monkeypatch, tmp_path, scenario):
    events = []
    now = 0.0
    end = 44.0

    def record(name, duration=0.0):
        nonlocal now
        events.append((name, now))
        now += duration

    class Stop(threading.Event):
        def wait(self, timeout=None):
            nonlocal now
            if not self.is_set():
                now = min(end, now + timeout)
                if now >= end:
                    self.set()
            return self.is_set()

    stop = Stop()
    lease = Mock()
    lease._state = "pending"
    registrations = 0

    def register(*, stop):
        nonlocal registrations
        registrations += 1
        if scenario == "slow_retry" and registrations == 1:
            record("register", 4)
            raise agent_v4.lease_session_v4.WorkerLeaseError("unconfirmed registration")
        record("register", 1)

    def ready(*args, **kwargs):
        record("ready", 6 if scenario in {"slow_retry", "stop", "lost"} else 1)
        if scenario == "stop":
            stop.set()

    def heartbeat(**kwargs):
        assert kwargs["stop"] is stop and not stop.is_set()
        if scenario == "covered" and not any(k == "covered" for k, _ in events):
            assert kwargs["_scheduled_tick"] == (5.0, 5.0)
            record("covered")
            return 9.0  # A Claim started at t=4, before this periodic call.
        record("heartbeat")
        if scenario == "lost":
            raise agent_v4.lease_session_v4.WorkerLeaseError("expired proof")

    def capacity(*args):
        first = not any(k == "capacity" for k, _ in events)
        record("capacity", 6 if scenario == "slow_retry" and first else 1)

    lease.register.side_effect = register
    lease.report_ready.side_effect = ready
    lease.heartbeat.side_effect = heartbeat
    lease.replace_runtime_credential.side_effect = lambda _: record(
        "check_credential", 1 if scenario in {"ordinary", "covered"} else 0
    )
    monkeypatch.setattr(agent_v4, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(agent_v4, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(
        agent_v4.lease_session_v4.WorkerLeaseSession, "from_trusted_file", lambda **_: lease
    )
    monkeypatch.setattr(
        agent_v4.runtime_credential_v4, "load_runtime_credential", lambda *a, **kw: Mock()
    )
    monkeypatch.setattr(agent_v4, "_report_capacity", capacity)
    monkeypatch.setattr(agent_v4, "_settle_adapter_cleanup", lambda *a: record("cleanup"))
    monkeypatch.setattr(agent_v4, "_retire_local_history", lambda *a: record("history"))
    anchor = Mock()
    anchor.verify.side_effect = lambda: record("check_roots")
    lock = SimpleNamespace(_entries=[], borrow=lambda *a: nullcontext())
    monkeypatch.setattr(
        agent_v4.journal_anchor_v4, "prepare_roots", lambda *a, **kw: nullcontext(anchor)
    )
    monkeypatch.setattr(agent_v4.cgroup_namespace, "lock_roots_v4", lambda *a: nullcontext(lock))
    config = SimpleNamespace(
        cpu_cores=1,
        memory_bytes=2**28,
        pids=128,
        tmp_bytes=2**24,
        nofile=256,
        execution_timeout_seconds=30,
        namespace_identity=SimpleNamespace(boot_id="original"),
    )
    monkeypatch.setattr(sandbox.SandboxConfig, "from_environment", lambda: config)
    monkeypatch.setattr(agent_v4.cgroup_namespace, "prepare", lambda c: c)
    monkeypatch.setattr(sandbox, "_mount", lambda *a: None)
    monkeypatch.setattr(
        agent_v4.broker_config_v4.BrokerConfigV4, "from_private_file", lambda *a, **kw: Mock()
    )
    monkeypatch.setattr(workspace, "ensure_private_directory", lambda *a: None)
    monkeypatch.setattr(workspace_fs_v4, "_mounts_safe", lambda *a: True)
    monkeypatch.setattr(sandbox, "read_verified_resource_envelope", lambda *a: Mock())
    monkeypatch.setattr(sandbox.ResourceBudget, "from_verified_envelope", lambda *a: Mock())
    monkeypatch.setattr(
        sandbox,
        "run_preflight",
        lambda *a, **kw: {
            "capabilities": dict.fromkeys(REQUIRED_ISOLATION_CAPABILITIES, True),
            "details": {"status": "passed"},
        },
    )
    startup = iter((["recovery_required"] if scenario == "recovery" else []) + ["local_empty"] * 4)
    monkeypatch.setattr(
        agent_v4.startup_v4_gate,
        "inspect_local_startup",
        lambda **_: SimpleNamespace(status=next(startup)),
    )
    if scenario == "recovery":
        monkeypatch.setattr(
            recovery_execution_v4,
            "scan",
            lambda **_: SimpleNamespace(prepared={"process": {}, "attempt_id": 1}),
        )
        monkeypatch.setattr(recovery_checkpoint_v4, "fresh_process", lambda *a: True)
        monkeypatch.setattr(recovery_checkpoint_v4, "process_identity", lambda: {})
        monkeypatch.setattr(recovery_execution_v4, "read_operation", lambda *a: {})
        monkeypatch.setattr(recovery_execution_v4, "recover", lambda **kw: record("recover", 10))
    consumer = Mock()
    consumer.failed.is_set.return_value = False
    consumer.idle.is_set.return_value = True

    def build_consumer(**kwargs):
        record("consumer")
        return consumer

    monkeypatch.setattr(consumer_v4, "FixedWorkerConsumer", build_consumer)
    worker = agent_v4.WorkerConfig(
        base_url="https://control.example",
        worker_id=1,
        worker_identity_id=UUID(int=1),
        credential_directory=tmp_path / "credential",
        proof_trust_file=tmp_path / "trust",
        runtime_root=tmp_path / "runtime",
        journal_anchor=tmp_path / "journal",
        cleanup_journal_root=tmp_path / "cleanup",
        attempt_journal_root=tmp_path / "attempt",
        broker_config_file=tmp_path / "broker",
        recovery_operation=UUID(int=2) if scenario == "recovery" else None,
    )
    result = agent_v4.run(worker, stop)

    def times(name):
        return [t for k, t in events if k == name]

    if scenario == "lost":
        assert result == "worker_unavailable"
        assert times("heartbeat") == [7] and not times("capacity") and not times("consumer")
        lease.retire.assert_not_called()
    else:
        assert result == "stopped"
        lease.retire.assert_called_once()
    if scenario == "stop":
        assert not times("heartbeat") and not times("capacity") and not times("consumer")
        assert not times("cleanup") and not times("history")
        lease.close.assert_called_once()
    elif scenario != "lost":
        if scenario == "slow_retry":
            assert times("register") == [0, 5]
            assert times("heartbeat")[:3] == [6, 12, 18]
            assert (
                times("ready") == [6] and times("capacity")[0] == 12 and times("consumer") == [18]
            )
            first_maintenance = 24
        elif scenario == "recovery":
            assert times("recover") == [1] and times("heartbeat")[:2] == [11, 16]
            first_maintenance = 17
        elif scenario == "covered":
            assert times("covered") == [6]
            assert times("check_credential")[:3] == [5, 9, 14]
            assert times("heartbeat")[:2] == [10, 15]
            assert times("capacity")[:3] == [2, 6, 10]
            assert all(
                b - a < 15 for a, b in zip(times("capacity"), times("capacity")[1:], strict=False)
            )
            first_maintenance = 11
        else:
            assert times("check_credential")[:2] == [5, 10]
            assert times("heartbeat")[:2] == [6, 11]
            first_maintenance = 12
        assert times("cleanup")[:2] == [first_maintenance, first_maintenance + 15]
        assert times("history") == times("cleanup")
    operations = [k for k, _ in events]
    guarded_heartbeats = [
        i for i, name in enumerate(operations) if name in {"heartbeat", "covered"}
    ]
    if scenario == "recovery":
        guarded_heartbeats = guarded_heartbeats[1:]  # existing post-recovery exchange
    for i in guarded_heartbeats:
        assert operations[i - 2 : i] == ["check_roots", "check_credential"]
