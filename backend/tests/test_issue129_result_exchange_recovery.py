import contextlib
import os
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from dlr.worker import claim_http_child_v4
from dlr.worker import result_exchange_v4 as exchange
from dlr.worker.cgroup_namespace import RootLockHandle
from dlr.worker.execution_supervision_v4 import ResultSnapshot, SupervisedExecution
from dlr.worker.lease_session_v4 import WorkerLeaseError, _proof_deadline


def _response(status, body, state="response"):
    return SimpleNamespace(
        state=state,
        status=status,
        body=body,
        request_interval_ns=(100_050_000_000, 100_150_000_000),
    )


def _world(monkeypatch, responses):
    sequence = None if callable(responses) else iter(responses)
    monkeypatch.setattr(exchange, "_valid_snapshot", lambda *_: True)
    finished = False

    def require_before(_):
        nonlocal finished
        if finished:
            finished = False
            return 100.2
        return 100.0

    parent = SimpleNamespace(
        _lock=Lock(),
        _lost=Event(),
        _claims=SimpleNamespace(generation=1),
        _proof="instance-proof",
        _require_before=Mock(side_effect=require_before),
        _now=Mock(return_value=100.0),
        _check_observation_clock=Mock(),
        _body=lambda raw, _expected: raw,
        _base_url="https://control",
        _credential="credential",
        _instance_id=uuid4(),
        _timeout=5.0,
        _verification_key=b"k" * 32,
        _worker_id=1,
        _identity_id=uuid4(),
        _cluster_id=uuid4(),
        _authority_epoch=uuid4(),
    )
    parent._lost.wait = Mock(return_value=False)
    parent._die = Mock(side_effect=parent._lost.set)
    attempt = SimpleNamespace(
        _parent=parent,
        _lock=Lock(),
        _lost=Event(),
        _live_locked=lambda: (object(), "attempt-proof", 200.0),
        _start_confirmed=True,
    )
    identity = SimpleNamespace(
        attempt_id=2,
        fencing_token=1,
        execution_id=1,
        worker_identity_id=uuid4(),
        instance_id=parent._instance_id,
        instance_generation=1,
    )
    prepared = SimpleNamespace(
        attempt=attempt,
        identity=identity,
        stage_state="supervising",
        journal={"attempt": 2},
    )
    owner = SupervisedExecution.__new__(SupervisedExecution)
    owner._pid = os.getpid()
    owner._staged = SimpleNamespace(
        prepared=prepared,
        cgroup=SimpleNamespace(
            _budget=SimpleNamespace(_mark_claim_receive_accounting_unknown=Mock())
        ),
    )
    owner._physical_done = Event()
    owner._physical_done.set()
    owner._stop = Event()
    owner.stop_watchdog = Mock(return_value=True)
    snapshot = ResultSnapshot(owner, 0, 1, b"x" * 32, (0, 0, 1))
    root = RootLockHandle.__new__(RootLockHandle)
    monkeypatch.setattr(RootLockHandle, "borrow", lambda *_: contextlib.nullcontext())
    monkeypatch.setattr(RootLockHandle, "require_v4_journal", lambda *_: None)
    monkeypatch.setattr(exchange.claim_preparation_v4.ClaimPreparer, "_entry", lambda *_: object())
    records = {}
    monkeypatch.setattr(exchange.journal_v4, "load", lambda *_args, **_kwargs: prepared.journal)
    monkeypatch.setattr(exchange.journal_v4, "_read", lambda _directory, name: records[name])
    monkeypatch.setattr(
        exchange.workspace_fs_v4,
        "_write_new",
        lambda _directory, name, record: records.setdefault(name, record),
    )
    monkeypatch.setattr(exchange.recovery_checkpoint_v4, "persist_stopped", lambda *_: None)
    monkeypatch.setattr(exchange, "_proof_deadline", lambda *_: 200.0)
    monkeypatch.setattr(
        exchange,
        "verify_result_intent_binding",
        lambda *_args, **_kwargs: SimpleNamespace(observed_us=1, proof_before_us=1_000),
    )
    finalization_id = uuid4()
    monkeypatch.setattr(
        exchange,
        "verify_result_receipt",
        lambda *_args, **_kwargs: SimpleNamespace(observed_us=1, finalization_id=finalization_id),
    )

    def request_claim(**kwargs):
        nonlocal finished
        finished = True
        return responses(**kwargs) if sequence is None else next(sequence)

    request = Mock(side_effect=request_claim)
    monkeypatch.setattr(exchange.claim_http_v4, "request_claim", request)
    return owner, snapshot, root, request, parent, finalization_id


def _successful_stage_and_finalize():
    return [
        _response(200, {"intent_id": str(uuid4()), "result_proof": "intent-proof"}),
        _response(200, {"result_receipt": "receipt"}),
    ]


@pytest.mark.parametrize(
    ("remaining_ns", "expected"),
    [(10_000_000_000, 10_000_000), (1_234_567_890, 1_234_567), (1_000, 1)],
)
def test_result_timeout_header_preserves_remaining_budget(monkeypatch, remaining_ns, expected):
    monkeypatch.setattr(claim_http_child_v4.time, "CLOCK_BOOTTIME", 1, raising=False)
    monkeypatch.setattr(claim_http_child_v4.time, "clock_gettime_ns", lambda _clock: 7_000_000_000)
    assert (
        claim_http_child_v4._remaining_result_timeout_us(7_000_000_000 + remaining_ns) == expected
    )


@pytest.mark.parametrize("remaining_ns", [0, 999])
def test_result_timeout_header_rejects_expired_budget(monkeypatch, remaining_ns):
    monkeypatch.setattr(claim_http_child_v4.time, "CLOCK_BOOTTIME", 1, raising=False)
    monkeypatch.setattr(claim_http_child_v4.time, "clock_gettime_ns", lambda _clock: 7_000_000_000)
    with pytest.raises(TimeoutError):
        claim_http_child_v4._remaining_result_timeout_us(7_000_000_000 + remaining_ns)


def test_late_stage_response_cannot_restore_proof_margin(monkeypatch):
    owner, snapshot, root, request, parent, _ = _world(
        monkeypatch, _successful_stage_and_finalize()
    )
    monkeypatch.setattr(exchange, "_proof_deadline", _proof_deadline)
    # HTTP interval [100.05, 100.15]. A shortened credential leaves only
    # 0.12 seconds after the five-second margin. At 100.20 the proof is stale.
    monkeypatch.setattr(
        exchange,
        "verify_result_intent_binding",
        lambda *_args, **_kwargs: SimpleNamespace(observed_us=1, proof_before_us=5_120_001),
    )
    clock = iter([100.0, 100.0, 100.2])

    def require_before(deadline):
        now = next(clock, 100.2)
        if now >= deadline:
            raise WorkerLeaseError("proof session unavailable")
        return now

    parent._require_before.side_effect = require_before
    parent._now.return_value = 100.2
    assert not exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )
    assert request.call_count == 1 and snapshot.intent is None
    assert any(100.16 < call.args[0] < 100.18 for call in parent._require_before.call_args_list)


def test_result_stage_recovers_once_with_the_same_observation_nonce(monkeypatch):
    responses = [
        _response(503, {"detail": "unavailable"}),
        *_successful_stage_and_finalize(),
    ]
    owner, snapshot, root, request, _parent, finalization_id = _world(monkeypatch, responses)

    assert exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )

    assert request.call_count == 3
    first, second = [
        call.kwargs["_upload"].observation_nonce for call in request.call_args_list[:2]
    ]
    assert first == second
    assert snapshot.finalization_id == finalization_id


def test_result_stage_recovers_from_consecutive_transient_failures(monkeypatch):
    responses = [
        _response(503, {"detail": "unavailable"}),
        _response(503, {"detail": "unavailable"}),
        *_successful_stage_and_finalize(),
    ]
    owner, snapshot, root, request, _parent, finalization_id = _world(monkeypatch, responses)

    assert exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )

    assert request.call_count == 4
    nonces = [call.kwargs["_upload"].observation_nonce for call in request.call_args_list[:3]]
    assert len(set(nonces)) == 1
    assert snapshot.finalization_id == finalization_id


def test_result_finalize_recovers_with_a_fresh_receipt_nonce(monkeypatch):
    responses = [
        _response(200, {"intent_id": str(uuid4()), "result_proof": "intent-proof"}),
        _response(503, {"detail": "unavailable"}),
        _response(200, {"result_receipt": "receipt"}),
    ]
    owner, snapshot, root, request, _parent, finalization_id = _world(monkeypatch, responses)

    assert exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )
    assert request.call_count == 3
    owner.stop_watchdog.assert_called_once_with()
    first, second = [call.kwargs["_upload"].receipt_nonce for call in request.call_args_list[1:]]
    assert first != second
    assert snapshot.finalization_id == finalization_id


@pytest.mark.parametrize("phase", ["stage", "finalize"])
def test_signed_result_clock_violation_closes_session(monkeypatch, phase):
    owner, snapshot, root, request, parent, _ = _world(
        monkeypatch, _successful_stage_and_finalize()
    )
    parent._check_observation_clock.side_effect = (
        [WorkerLeaseError("clock")] if phase == "stage" else [None, WorkerLeaseError("clock")]
    )
    assert not exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )
    assert request.call_count == (1 if phase == "stage" else 2)
    assert parent._lost.is_set()
    assert (snapshot.intent is None) == (phase == "stage")
    assert snapshot.receipt is None


def test_expired_result_cutoff_cannot_be_extended_by_a_newer_authority(monkeypatch):
    owner, snapshot, root, request, parent, _ = _world(
        monkeypatch,
        [
            _response(200, {"intent_id": str(uuid4()), "result_proof": "intent-proof"}),
            _response(503, {"detail": "unavailable"}),
        ],
    )
    parent._now.return_value = 200.0
    options = dict(
        root_lock=root, runtime_root=Path("/runtime"), attempt_journal_root=Path("/journal")
    )
    assert not exchange.submit_result(owner, snapshot, **options)
    original = snapshot.intent
    assert original is not None and snapshot.authority.deadline == 200.0

    parent._proof = "later-instance-proof"
    owner._staged.prepared.attempt._live_locked = lambda: (object(), "later-attempt-proof", 250.0)
    assert not exchange.submit_result(owner, snapshot, **options)

    assert request.call_count == 2
    owner.stop_watchdog.assert_called_once_with()
    assert snapshot.intent is original and snapshot.receipt is None
    assert not parent._lost.is_set()


@pytest.mark.parametrize("status", [400, None])
def test_result_failure_does_not_recover_permanent_or_unresolved_io(monkeypatch, status):
    response = _response(
        status,
        {"detail": "failure"},
        state="io_unknown" if status is None else "response",
    )
    owner, snapshot, root, request, parent, _finalization_id = _world(monkeypatch, [response])

    assert not exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )
    request.assert_called_once()
    if status is None:
        parent._die.assert_called_once_with()


@pytest.mark.parametrize("where", ["journal", "checkpoint"])
def test_process_interrupt_preserves_unsettled_journal(monkeypatch, where):
    owner, snapshot, root, _request, _, _ = _world(monkeypatch, _successful_stage_and_finalize())
    interrupted = Mock(side_effect=KeyboardInterrupt())
    if where == "journal":
        monkeypatch.setattr(exchange.workspace_fs_v4, "_write_new", interrupted)
    else:
        monkeypatch.setattr(exchange.recovery_checkpoint_v4, "persist_stopped", interrupted)

    with pytest.raises(KeyboardInterrupt):
        exchange.submit_result(
            owner,
            snapshot,
            root_lock=root,
            runtime_root=Path("/runtime"),
            attempt_journal_root=Path("/journal"),
        )

    assert owner._stop.is_set()
    owner._staged.cgroup._budget._mark_claim_receive_accounting_unknown.assert_called_once_with()
    assert snapshot.receipt is None


@pytest.mark.parametrize(
    ("lost_after_commit", "expire_during_backoff"),
    [(False, False), (True, False), pytest.param(True, True, id="committed-then-expired")],
)
def test_short_signed_attempt_recovers_original_postgres_finalization(
    api_client, session_factory, monkeypatch, lost_after_commit, expire_during_backoff
):
    from dataclasses import replace

    from dlr.common.attempt_lease_proof_wire_v4 import verify_attempt_proof_signature
    from dlr.common.result_intent_proof_wire_v4 import verify_result_intent_binding
    from dlr.common.result_receipt_proof_v4 import verify_result_receipt
    from dlr.control.models import AttemptResultIntentV4, ExecutionAttempt
    from dlr.control.schemas.reliable_runtime import AttemptResultBody
    from dlr.control.services import attempt_result_finalize_v4 as finalizer
    from dlr.control.services import attempt_result_intent_v4 as intents
    from dlr.worker.lease_session_v4 import WorkerLeaseSession, _proof_deadline
    from test_issue129_attempt_commit_v4 import _setup

    facts, issuer, instance_token, ref, action, attempt_token = _setup(
        api_client, session_factory, short_seconds=15
    )
    result = AttemptResultBody(**action.model_dump(), status="succeeded", output={"ok": True})
    context = intents.ResultIntentContext(
        facts["worker_id"],
        ref.attempt_id,
        facts["credential"],
        facts["instance_id"],
        1,
        instance_token,
        attempt_token,
        result,
        issuer,
    )
    worker_claims = verify_attempt_proof_signature(attempt_token, issuer.public_key)
    signed_deadline = _proof_deadline(
        100.0, min(worker_claims.guard_us, worker_claims.nominal_us), worker_claims.observed_us
    )
    assert 100.0 < signed_deadline < 110.0
    gate = Mock(spec=["check"])
    control = finalizer.ResultControlFence(Mock(), uuid4(), "fixture", gate.check)
    monkeypatch.setattr(finalizer, "_control_authority", lambda *_: (gate, issuer))
    finish = Mock(wraps=finalizer.attempt.finish_attempt)
    monkeypatch.setattr(finalizer.attempt, "finish_attempt", finish)
    observed_rows = []
    finalization = []

    def read_committed():
        with session_factory() as session:
            row = session.get(AttemptResultIntentV4, ref.attempt_id)
            status = session.get(ExecutionAttempt, ref.attempt_id).status
            return row.intent_id, row.finalization_id, row.finalization_xid, status

    def request(**kwargs):
        value = kwargs["_upload"]
        ctx = replace(
            context,
            instance_proof=kwargs["_instance_proof"],
            attempt_proof=kwargs["_attempt_proof"],
        )
        nonce = UUID(value.observation_nonce)
        if kwargs["url"].endswith("/stage"):
            with session_factory.begin() as session:
                staged = intents.stage_result_intent(session, ctx, max_body_bytes=100_000)
            proof = intents.observe_result_intent(
                session_factory, ctx, staged, max_body_bytes=100_000, observation_nonce=nonce
            )
            return _response(200, {"intent_id": str(staged.intent_id), "result_proof": proof.token})
        staged = intents.ResultIntentRef(ref.attempt_id, UUID(value.intent_id))
        finalization.append(UUID(value.receipt_nonce))
        if len(finalization) == 1 and not lost_after_commit:
            observed_rows.append(read_committed())
            return _response(503, {})
        receipt = finalizer.finalize_or_observe_result_from_token(
            session_factory,
            ctx,
            staged,
            value.result_proof,
            observation_nonce=nonce,
            receipt_nonce=finalization[-1],
            control=control,
            max_body_bytes=100_000,
        )
        observed_rows.append(read_committed())
        if len(finalization) == 1:
            return _response(None, {}, "unknown")
        return _response(200, {"result_receipt": receipt.token})

    owner, snapshot, root, transport, parent, _ = _world(monkeypatch, request)
    monkeypatch.setattr(exchange, "_proof_deadline", _proof_deadline)
    monkeypatch.setattr(exchange, "verify_result_intent_binding", verify_result_intent_binding)
    monkeypatch.setattr(exchange, "verify_result_receipt", verify_result_receipt)
    parent._proof = instance_token
    parent._worker_id, parent._identity_id = facts["worker_id"], worker_claims.worker_identity_id
    parent._verification_key, parent._instance_id = issuer.public_key, facts["instance_id"]
    parent._cluster_id, parent._authority_epoch = issuer.cluster_id, issuer.authority_epoch
    prepared = owner._staged.prepared
    prepared.attempt._live_locked = lambda: (worker_claims, attempt_token, signed_deadline)
    prepared.identity.attempt_id = ref.attempt_id
    prepared.identity.fencing_token = ref.fencing_token
    prepared.identity.worker_identity_id = worker_claims.worker_identity_id
    prepared.identity.instance_id = facts["instance_id"]
    snapshot.body_mac = intents._body_mac(context, 100_000)
    if expire_during_backoff:
        # Keep the instance live and advance only the local clock to the original
        # attempt cutoff after A committed. The next send must use the real gate.
        def advance_to_cutoff(_delay):
            parent._now.return_value = signed_deadline
            parent._state = "active"
            parent._trust_source = None
            parent._active_deadline = lambda: signed_deadline + 10.0
            parent._require_before.side_effect = lambda end: WorkerLeaseSession._require_before(
                parent, end
            )
            return False

        parent._lost.wait.side_effect = advance_to_cutoff

    confirmed = exchange.submit_result(
        owner,
        snapshot,
        root_lock=root,
        runtime_root=Path("/runtime"),
        attempt_journal_root=Path("/journal"),
    )
    if expire_during_backoff:
        assert not confirmed and snapshot.receipt is None
        assert not parent._lost.is_set()
        assert snapshot.intent is not None and observed_rows[0][0] == snapshot.intent.intent_id
        assert transport.call_count == 2 and len(finalization) == finish.call_count == 1
        durable = read_committed()
        assert durable == observed_rows[0] and durable[1] is not None and durable[2] is not None
        assert durable[3] == "succeeded"
        return
    assert confirmed
    owner.stop_watchdog.assert_called_once_with()
    assert transport.call_count == 3 and len(set(finalization)) == 2
    assert finish.call_count == 1
    durable = read_committed()
    assert durable[0] == snapshot.intent.intent_id
    assert durable[1] == snapshot.finalization_id and durable[2] is not None
    assert durable[3] == "succeeded"
    assert observed_rows[-1] == durable
    if lost_after_commit:
        assert observed_rows[0] == durable
    else:
        assert observed_rows[0][1:3] == (None, None)


@pytest.mark.parametrize("retry_at_cutoff", [False, True])
def test_committed_result_lookup_reuses_finalization_on_retry(
    api_client, session_factory, monkeypatch, retry_at_cutoff
):
    from datetime import timedelta

    from dlr.common.result_receipt_proof_v4 import verify_result_receipt
    from dlr.control.models import AttemptResultIntentV4, WorkerLeaseCandidateV4
    from dlr.control.schemas.reliable_runtime import AttemptResultBody
    from dlr.control.services import attempt_result_finalize_v4 as finalizer
    from dlr.control.services import attempt_result_intent_v4 as intents
    from test_issue129_attempt_commit_v4 import _setup

    facts, issuer, instance_token, ref, action, attempt_token = _setup(api_client, session_factory)
    result = AttemptResultBody(**action.model_dump(), status="succeeded", output={"ok": True})
    context = intents.ResultIntentContext(
        facts["worker_id"],
        ref.attempt_id,
        facts["credential"],
        facts["instance_id"],
        1,
        instance_token,
        attempt_token,
        result,
        issuer,
    )
    gate = Mock(spec=["check"])
    control = finalizer.ResultControlFence(Mock(), uuid4(), "fixture", gate.check)
    monkeypatch.setattr(finalizer, "_control_authority", lambda *_: (gate, issuer))
    with session_factory.begin() as session:
        staged = intents.stage_result_intent(session, context, max_body_bytes=100_000)
    nonce = uuid4()
    proof = intents.observe_result_intent(
        session_factory, context, staged, max_body_bytes=100_000, observation_nonce=nonce
    )
    with contextlib.suppress(finalizer.ResultFinalizeRejected, finalizer.ResultFinalizeUnknown):
        finalizer.finalize_unconfirmed_result_from_token(
            session_factory,
            context,
            staged,
            proof.token,
            observation_nonce=nonce,
            control=control,
            max_body_bytes=100_000,
        )
    with session_factory() as session:
        committed = session.get(AttemptResultIntentV4, ref.attempt_id)
        instance = session.get(WorkerLeaseCandidateV4, facts["worker_id"])
        assert committed is not None and instance is not None
        finalization_id = committed.finalization_id
        finalization_xid = committed.finalization_xid
        retry_now = (
            committed.proof_before
            if retry_at_cutoff
            else proof.observed_at + timedelta(milliseconds=1)
        )
        assert retry_now >= proof.observed_at
        if not retry_at_cutoff:
            assert retry_now < committed.proof_before
        assert retry_now < instance.nominal_until

    monkeypatch.setattr(finalizer.worker_availability, "current_time", lambda _session: retry_now)
    finish = Mock(wraps=finalizer.attempt.finish_attempt)
    monkeypatch.setattr(finalizer.attempt, "finish_attempt", finish)
    sign = Mock(wraps=finalizer._sign_receipt)
    monkeypatch.setattr(finalizer, "_sign_receipt", sign)
    receipt_nonce = uuid4()
    if retry_at_cutoff:
        with pytest.raises(finalizer.ResultReceiptUnavailable):
            finalizer.finalize_or_observe_result_from_token(
                session_factory,
                context,
                staged,
                proof.token,
                observation_nonce=nonce,
                receipt_nonce=receipt_nonce,
                control=control,
                max_body_bytes=100_000,
            )
        sign.assert_not_called()
    else:
        receipt = finalizer.finalize_or_observe_result_from_token(
            session_factory,
            context,
            staged,
            proof.token,
            observation_nonce=nonce,
            receipt_nonce=receipt_nonce,
            control=control,
            max_body_bytes=100_000,
        )
        assert receipt.finalization_id == finalization_id
        assert (
            verify_result_receipt(
                receipt.token,
                public_key=issuer.public_key,
                intent_token=proof.token,
                observation_nonce=receipt_nonce,
            )
            is not None
        )

    finish.assert_not_called()
    with session_factory() as session:
        committed = session.get(AttemptResultIntentV4, ref.attempt_id)
        assert committed is not None
        assert (committed.finalization_id, committed.finalization_xid) == (
            finalization_id,
            finalization_xid,
        )


@pytest.mark.parametrize(
    "change", ["intent", "body", "credential", "instance", "instance_proof", "attempt_proof"]
)
def test_committed_result_lookup_rejects_changed_binding_without_finalizing(
    api_client, session_factory, monkeypatch, change
):
    from dataclasses import replace

    from dlr.control.models import AttemptResultIntentV4
    from dlr.control.schemas.reliable_runtime import AttemptResultBody
    from dlr.control.services import attempt_result_finalize_v4 as finalizer
    from dlr.control.services import attempt_result_intent_v4 as intents
    from test_issue129_attempt_commit_v4 import _setup

    facts, issuer, instance_token, ref, action, attempt_token = _setup(api_client, session_factory)
    result = AttemptResultBody(**action.model_dump(), status="succeeded", output={"ok": True})
    context = intents.ResultIntentContext(
        facts["worker_id"],
        ref.attempt_id,
        facts["credential"],
        facts["instance_id"],
        1,
        instance_token,
        attempt_token,
        result,
        issuer,
    )
    gate = Mock(spec=["check"])
    control = finalizer.ResultControlFence(Mock(), uuid4(), "fixture", gate.check)
    monkeypatch.setattr(finalizer, "_control_authority", lambda *_: (gate, issuer))
    with session_factory.begin() as session:
        staged = intents.stage_result_intent(session, context, max_body_bytes=100_000)
    nonce = uuid4()
    proof = intents.observe_result_intent(
        session_factory, context, staged, max_body_bytes=100_000, observation_nonce=nonce
    )
    with contextlib.suppress(finalizer.ResultFinalizeRejected, finalizer.ResultFinalizeUnknown):
        finalizer.finalize_unconfirmed_result_from_token(
            session_factory,
            context,
            staged,
            proof.token,
            observation_nonce=nonce,
            control=control,
            max_body_bytes=100_000,
        )
    with session_factory() as session:
        committed = session.get(AttemptResultIntentV4, ref.attempt_id)
        assert committed is not None
        finalization_id = committed.finalization_id

    changed_context = context
    changed_ref = staged
    if change == "intent":
        changed_ref = replace(staged, intent_id=uuid4())
    elif change == "body":
        changed_context = replace(
            context,
            action=result.model_copy(update={"output": {"ok": False}}),
        )
    elif change == "credential":
        changed_context = replace(context, credential="dlrw4_" + "0" * 64)
    elif change == "instance":
        changed_context = replace(context, instance_id=uuid4())
    elif change == "instance_proof":
        changed_context = replace(context, instance_proof="invalid")
    else:
        changed_context = replace(context, attempt_proof="invalid")
    finish = Mock(wraps=finalizer.attempt.finish_attempt)
    monkeypatch.setattr(finalizer.attempt, "finish_attempt", finish)

    with pytest.raises(finalizer.ResultReceiptUnavailable):
        finalizer.finalize_or_observe_result_from_token(
            session_factory,
            changed_context,
            changed_ref,
            proof.token,
            observation_nonce=nonce,
            receipt_nonce=uuid4(),
            control=control,
            max_body_bytes=100_000,
        )

    finish.assert_not_called()
    with session_factory() as session:
        committed = session.get(AttemptResultIntentV4, ref.attempt_id)
        assert committed is not None and committed.finalization_id == finalization_id


@pytest.mark.parametrize("renewals", [1, 2])
def test_committed_result_observation_allows_only_one_inflight_renewal(
    api_client, session_factory, monkeypatch, renewals
):
    from dataclasses import replace

    from dlr.control.schemas.reliable_runtime import AttemptResultBody
    from dlr.control.services import attempt_result_finalize_v4 as finalizer
    from dlr.control.services import attempt_result_intent_v4 as intents
    from dlr.control.services.worker_lease_candidates_v4 import (
        issue_committed_candidate_proof,
        stage_renewal_candidate,
    )
    from test_issue129_attempt_commit_v4 import _setup

    facts, issuer, instance_token, ref, action, attempt_token = _setup(api_client, session_factory)
    result = AttemptResultBody(**action.model_dump(), status="succeeded", output={"ok": True})
    context = intents.ResultIntentContext(
        facts["worker_id"],
        ref.attempt_id,
        facts["credential"],
        facts["instance_id"],
        1,
        instance_token,
        attempt_token,
        result,
        issuer,
    )
    gate = Mock(spec=["check"])
    control = finalizer.ResultControlFence(Mock(), uuid4(), "fixture", gate.check)
    monkeypatch.setattr(finalizer, "_control_authority", lambda *_: (gate, issuer))
    with session_factory.begin() as session:
        staged = intents.stage_result_intent(
            session, replace(context, authority=issuer), max_body_bytes=100_000
        )
    nonce = uuid4()
    proof = intents.observe_result_intent(
        session_factory, context, staged, max_body_bytes=100_000, observation_nonce=nonce
    )
    with contextlib.suppress(finalizer.ResultFinalizeRejected, finalizer.ResultFinalizeUnknown):
        finalizer.finalize_unconfirmed_result_from_token(
            session_factory,
            context,
            staged,
            proof.token,
            observation_nonce=nonce,
            control=control,
            max_body_bytes=100_000,
        )
    with session_factory.begin() as session:
        renewed = stage_renewal_candidate(
            session,
            worker_id=context.worker_id,
            credential=context.credential,
            instance_id=context.instance_id,
            generation=context.generation,
            token=instance_token,
            authority=issuer,
        )
    if renewals == 2:
        renewed_token = issue_committed_candidate_proof(
            session_factory,
            expected=renewed,
            credential=context.credential,
            authority=issuer,
        ).token
        with session_factory.begin() as session:
            stage_renewal_candidate(
                session,
                worker_id=context.worker_id,
                credential=context.credential,
                instance_id=context.instance_id,
                generation=context.generation,
                token=renewed_token,
                authority=issuer,
            )
    if renewals == 1:
        receipt = finalizer.observe_committed_result_from_token(
            session_factory,
            context,
            staged,
            proof.token,
            observation_nonce=nonce,
            receipt_nonce=uuid4(),
            control=control,
            max_body_bytes=100_000,
        )
        assert receipt.finalization_id is not None
    else:
        with pytest.raises(finalizer.ResultReceiptUnavailable):
            finalizer.observe_committed_result_from_token(
                session_factory,
                context,
                staged,
                proof.token,
                observation_nonce=nonce,
                receipt_nonce=uuid4(),
                control=control,
                max_body_bytes=100_000,
            )
