import contextlib
import json
import os
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from dlr.worker import cleanup_execution_v4 as cleanup
from dlr.worker import result_exchange_v4
from dlr.worker.cgroup_namespace import RootLockHandle
from dlr.worker.execution_supervision_v4 import ResultSnapshot, SupervisedExecution


def _response(status, body, state="response"):
    return SimpleNamespace(state=state, status=status, body=json.dumps(body).encode())


def _world(monkeypatch, finalize_responses, *, stage_errors=()):
    identity = SimpleNamespace(
        execution_id=1,
        attempt_id=2,
        fencing_token=3,
        worker_identity_id=uuid4(),
        instance_id=uuid4(),
        instance_generation=1,
    )
    parent = SimpleNamespace(
        _lock=Lock(),
        _lost=Event(),
        _active_deadline=lambda: 200.0,
        _proof="instance-proof",
        _claims=SimpleNamespace(generation=1),
        _base_url="https://control",
        _credential="credential",
        _worker_id=1,
        _instance_id=uuid4(),
        _timeout=5.0,
        _verification_key=b"k" * 32,
        _body=lambda raw, _expected: json.loads(raw),
        _now=Mock(return_value=100.0),
        _require_before=Mock(side_effect=lambda cutoff: 100.0),
        _check_observation_clock=Mock(),
        _die=Mock(),
    )
    parent._lost.wait = Mock(return_value=False)
    parent._die.side_effect = parent._lost.set
    attempt = SimpleNamespace(_parent=parent, close=Mock())
    prepared = SimpleNamespace(
        identity=identity,
        stage_state="supervising",
        journal={"cleanup_token": "cleanup-token"},
        managed_files=False,
        intent_names=("claim.intent.json", "claim.bound.json"),
        intent={"claim": "intent"},
        attempt=attempt,
        attempt_reservation=object(),
        receive_reservation=object(),
    )
    budget = SimpleNamespace(
        _release_settled_v4=Mock(), _mark_claim_receive_accounting_unknown=Mock()
    )
    root = RootLockHandle.__new__(RootLockHandle)
    live = SimpleNamespace(
        _budget=budget,
        _root_lock=root,
        _execution_finished=True,
        _runtime_root=Path("/runtime"),
        _attempt_journal_root=Path("/journal"),
        _config=object(),
        _intent={"cgroup": "intent"},
        _bound={"cgroup": "bound"},
    )
    workspace = SimpleNamespace(
        _parent_record={"parent": "intent"},
        _parent_bound={"parent": "bound"},
        _record={"workspace": "intent"},
        _bound={"workspace": "bound"},
    )
    staged = SimpleNamespace(
        prepared=prepared,
        cgroup=live,
        workspace=workspace,
        redaction_fd=-1,
        redaction_identity=None,
    )
    preparer = cleanup.claim_preparation_v4.ClaimPreparer.__new__(
        cleanup.claim_preparation_v4.ClaimPreparer
    )
    preparer._pid = os.getpid()
    preparer._lock = Lock()
    preparer._poisoned = False
    preparer._active = prepared
    preparer._staged = staged
    owner = SupervisedExecution.__new__(SupervisedExecution)
    owner._pid = os.getpid()
    owner._staged = staged
    owner._physical_done = Event()
    owner._physical_done.set()
    owner._observation = SimpleNamespace(code="cgroup_empty_supervisor_reaped")
    owner._watchdog = Mock()
    owner._watchdog.is_alive.return_value = False
    owner._collector = SimpleNamespace(
        _thread=Mock(is_alive=Mock(return_value=False)), _failed=False
    )
    owner._stop = Event()
    monkeypatch.setattr(cleanup.os, "close", Mock())
    snapshot = ResultSnapshot(
        owner=owner,
        fd=12345,
        size=0,
        body_mac=b"x" * 32,
        identity=(0, 0, 0),
        receipt="result-receipt",
        finalization_id=uuid4(),
        intent=result_exchange_v4.ResultIntent(
            uuid4(), uuid4(), "result-proof", 200.0, "result.intent.json", b"x" * 32
        ),
    )
    owner._snapshot = snapshot

    first, last = cleanup.recovery_checkpoint_v4.names(identity.attempt_id)
    records = {
        first: {"runtime_record": {}},
        last: {"stopped": True},
        cleanup.recovery_local_v4.progress_name(identity.attempt_id): {"physical": True},
    }
    cleanup_record = {}

    def write_new(_directory, name, record):
        records.setdefault(name, record)
        if name.startswith("cleanup-"):
            cleanup_record.update(record)

    monkeypatch.setattr(RootLockHandle, "borrow", lambda *_: contextlib.nullcontext())
    monkeypatch.setattr(RootLockHandle, "require_v4_journal", lambda *_: None)
    monkeypatch.setattr(cleanup.claim_preparation_v4.ClaimPreparer, "_entry", lambda *_: object())
    monkeypatch.setattr(cleanup.journal_v4, "_read", lambda _directory, name: records.get(name))
    monkeypatch.setattr(
        cleanup.workspace_fs_v4,
        "_write_new",
        write_new,
    )
    monkeypatch.setattr(cleanup.journal_v4, "_name", lambda *_args: "attempt.json")
    monkeypatch.setattr(
        cleanup.journal_v4, "_locked_root", lambda *_: contextlib.nullcontext(object())
    )
    monkeypatch.setattr(cleanup.recovery_local_v4, "physical_intent", lambda *_, **__: None)
    monkeypatch.setattr(cleanup.recovery_local_v4, "_entries", lambda _directory: [])
    monkeypatch.setattr(cleanup.recovery_local_v4, "retire", lambda *_, **__: None)
    monkeypatch.setattr(cleanup.recovery_checkpoint_v4, "digest", lambda record: str(record))
    monkeypatch.setattr(
        cleanup.cgroup_intent_v4,
        "stop_live_cgroup",
        lambda *_, **__: SimpleNamespace(code="cgroup_removed"),
    )
    monkeypatch.setattr(
        cleanup.workspace_live_v4,
        "cleanup_live_workspace",
        Mock(return_value=SimpleNamespace(code="workspace_removed")),
    )
    monkeypatch.setattr(
        cleanup.workspace_live_v4,
        "observe_removed_workspace",
        lambda *_, **__: SimpleNamespace(code="workspace_removal_rechecked"),
    )
    monkeypatch.setattr(cleanup, "_proof_deadline", lambda *_: 150.0)
    monkeypatch.setattr(
        cleanup,
        "verify_cleanup_intent_proof",
        lambda *_, **__: SimpleNamespace(
            observed_us=1,
            proof_before_us=1_000,
            execution_id=identity.execution_id,
            attempt_id=identity.attempt_id,
            fencing_token=identity.fencing_token,
            original_instance_id=identity.instance_id,
            original_generation=identity.instance_generation,
            intent_id=UUID(cleanup_record["intent_id"]),
            observation_nonce=UUID(cleanup_record["observation_nonce"]),
        ),
    )
    completion_id = uuid4()
    monkeypatch.setattr(
        cleanup,
        "verify_cleanup_receipt_proof",
        lambda *_, **__: SimpleNamespace(observed_us=1, completion_id=completion_id),
    )
    responses = [
        *stage_errors,
        _response(200, {"cleanup_proof": "cleanup-proof"}),
        *finalize_responses,
    ]
    request = Mock(side_effect=responses)
    monkeypatch.setattr(cleanup.claim_http_v4, "request_proof", request)
    return SimpleNamespace(
        owner=owner,
        snapshot=snapshot,
        preparer=preparer,
        parent=parent,
        budget=budget,
        request=request,
    )


def _settle(world):
    return cleanup.settle_execution(world.preparer, world.owner, world.snapshot)


@pytest.mark.parametrize(("state", "status"), [("unknown", None), ("response", 503)])
def test_cleanup_stage_recovers_same_intent_across_control_failure(
    monkeypatch, caplog, state, status
):
    world = _world(
        monkeypatch,
        [_response(200, {"cleanup_receipt": "receipt"})],
        stage_errors=[_response(status, {}, state=state)],
    )
    assert _settle(world)
    first, replay, finish = [call.kwargs for call in world.request.call_args_list]
    assert first == replay
    assert first["url"].endswith("/cleanup/stage") and finish["url"].endswith("/cleanup/finalize")
    assert first["_cleanup"].intent_id == finish["_cleanup"].intent_id
    assert first["_cleanup"].observation_nonce == finish["_cleanup"].observation_nonce
    assert first["instance_proof"] == finish["instance_proof"] == "instance-proof"
    cleanup.workspace_live_v4.cleanup_live_workspace.assert_called_once()
    world.budget._release_settled_v4.assert_called_once()
    assert f"try=1 state={state} status={status}" in caplog.text
    assert "try=2 state=response status=200" in caplog.text
    assert "cleanup-token" not in caplog.text


@pytest.mark.parametrize(
    "case", ["permanent", "io_unknown", "stop_in_backoff", "lost_in_backoff", "cutoff"]
)
def test_cleanup_stage_leaves_original_unsettled_without_extra_send(monkeypatch, case):
    first = {
        "permanent": _response(403, {}),
        "io_unknown": _response(None, {}, state="io_unknown"),
    }.get(case, _response(503, {}))
    world = _world(monkeypatch, [], stage_errors=[first])
    original_cutoff = 101.0
    # A later deadline must never be reread for this session's already journalled Stage.
    world.parent._active_deadline = Mock(side_effect=[original_cutoff, 200.0])
    world.parent._now.return_value = 100.0

    def before(cutoff):
        now = world.parent._now()
        if now >= cutoff or world.parent._lost.is_set():
            raise cleanup.WorkerLeaseError("expired")
        return now

    def wait(seconds):
        assert seconds == 1.0
        if case == "stop_in_backoff":
            world.owner._stop.set()
        elif case == "lost_in_backoff":
            world.parent._lost.set()
        else:
            world.parent._now.return_value = original_cutoff
        return world.parent._lost.is_set()

    world.parent._require_before.side_effect = before
    world.parent._lost.wait.side_effect = wait
    assert not _settle(world)
    world.parent._active_deadline.assert_called_once_with()
    world.request.assert_called_once()
    assert world.request.call_args.kwargs["_absolute_deadline"] == original_cutoff
    assert world.request.call_args.kwargs["url"].endswith("/cleanup/stage")
    assert world.parent._lost.wait.call_count == int(case not in {"permanent", "io_unknown"})
    assert world.parent._die.call_count == int(case == "io_unknown")
    cleanup.workspace_live_v4.cleanup_live_workspace.assert_called_once()
    world.budget._release_settled_v4.assert_not_called()


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize(("state", "status"), [("response", 503), ("unknown", None)])
def test_cleanup_finalize_recovers_with_fresh_receipt_nonces(monkeypatch, failures, state, status):
    world = _world(
        monkeypatch,
        [_response(status, {}, state=state) for _ in range(failures)]
        + [_response(200, {"cleanup_receipt": "receipt"})],
    )

    result = _settle(world)
    assert world.request.call_count == failures + 2, (
        world.request.call_args_list,
        world.parent._lost.is_set(),
        world.owner._stop.is_set(),
        world.parent._now.call_args_list,
        world.parent._lost.wait.call_args_list,
    )
    assert result
    finalize_calls = [
        call for call in world.request.call_args_list if call.kwargs["url"].endswith("/finalize")
    ]
    assert len(finalize_calls) == failures + 1
    values = [call.kwargs["_cleanup"] for call in finalize_calls]
    assert len({value.intent_id for value in values}) == 1
    assert len({value.observation_nonce for value in values}) == 1
    assert len({value.intent_proof for value in values}) == 1
    assert len({value.receipt_nonce for value in values}) == failures + 1
    assert all(call.kwargs["_absolute_deadline"] == 105.0 for call in finalize_calls)
    assert not world.owner._stop.is_set()
    assert not world.parent._lost.is_set()
    world.budget._release_settled_v4.assert_called_once()


def test_cleanup_finalize_does_not_retry_permanent_failure(monkeypatch):
    world = _world(monkeypatch, [_response(400, {})])

    assert not _settle(world)

    assert world.request.call_count == 2
    assert world.owner._stop.is_set()
    world.budget._release_settled_v4.assert_not_called()


def test_cleanup_finalize_does_not_retry_unresolved_io(monkeypatch):
    world = _world(monkeypatch, [_response(None, {}, state="io_unknown")])

    assert not _settle(world)

    assert world.request.call_count == 2
    world.parent._die.assert_called_once_with()
    assert world.owner._stop.is_set()
    world.budget._release_settled_v4.assert_not_called()


def test_cleanup_finalize_does_not_extend_expired_cutoff(monkeypatch):
    world = _world(
        monkeypatch, [_response(503, {}), _response(200, {"cleanup_receipt": "receipt"})]
    )
    world.parent._now.return_value = 150.0

    assert not _settle(world)

    assert world.request.call_count == 2
    world.parent._lost.wait.assert_not_called()
    assert world.owner._stop.is_set()
    world.budget._release_settled_v4.assert_not_called()
