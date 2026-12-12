"""Selected real PostgreSQL regressions for the production Attempt candidate service."""

import hashlib
import multiprocessing
import secrets
import signal
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from dlr.common.attempt_lease_proof_wire_v4 import parse_untrusted_attempt_proof
from dlr.control.models import (
    AttemptLeaseCandidateV4,
    ClaimOperationV4,
    Execution,
    ExecutionAttempt,
    ExecutionOutbox,
    Worker,
    WorkerCredential,
    WorkerInstanceHistory,
    WorkerLeaseCandidateV4,
)
from dlr.control.schemas.reliable_runtime import AttemptActionBody
from dlr.control.services import attempt as attempt_service
from dlr.control.services import claim_operations_v4
from dlr.control.services.attempt_lease_candidates_v4 import (
    AttemptLeaseCandidateError,
    _issue_in_session,
    issue_attempt_candidate_proof,
    observe_expired_attempt_candidate,
    stage_attempt_renewal,
    stage_initial_attempt_candidate,
    validate_current_attempt_proof,
)
from dlr.control.services.claim_operations_v4 import (
    ClaimOperationError,
    bind_confirm_deadline,
    commit_operation,
    load_operation,
    prepare_operation,
)
from dlr.control.services.dispatch import (
    build_dispatch_message,
    serialize_dispatch_message,
    worker_routing_key,
)
from dlr.control.services.worker_claim_v4 import ClaimProposal
from dlr.control.services.worker_lease_candidates_v4 import (
    CandidateRef,
    ProofAuthority,
    issue_committed_candidate_proof,
)
from test_adapters import create_adapter, save_version
from test_issue127_c0 import _claim, _register_worker


@pytest.mark.parametrize("remaining_us", [4_642_273, 5_000_000, 5_000_001])
def test_claim_operation_commit_preserves_worker_proof_margin(
    monkeypatch: pytest.MonkeyPatch, remaining_us: int
) -> None:
    now = datetime(2020, 1, 1, tzinfo=UTC)
    operation = SimpleNamespace(
        state="prepared",
        attempt_id=None,
        prepare_until=now + timedelta(seconds=30),
    )
    session = Mock()
    session.scalar.return_value = operation
    monkeypatch.setattr(
        claim_operations_v4.worker_availability, "current_time", lambda _session: now
    )
    monkeypatch.setattr(
        claim_operations_v4,
        "open_record",
        lambda _session, _row: SimpleNamespace(confirm_until=now + timedelta(seconds=1)),
    )
    lease_expires_at = now + timedelta(microseconds=remaining_us)

    if remaining_us <= 5_000_000:
        with pytest.raises(ClaimOperationError):
            commit_operation(
                session,
                proposal_token="a" * 43,
                attempt_id=12,
                lease_expires_at=lease_expires_at,
            )
        assert operation.state == "prepared"
        assert operation.attempt_id is None
        session.flush.assert_not_called()
    else:
        commit_operation(
            session,
            proposal_token="a" * 43,
            attempt_id=12,
            lease_expires_at=lease_expires_at,
        )
        assert operation.state == "committed"
        assert operation.attempt_id == 12
        session.flush.assert_called_once_with()


def _fixture(
    api_client: TestClient, factory: sessionmaker[Session], *, legacy: bool = False
) -> dict:
    worker = _register_worker(api_client, "v4-attempt-owner")
    adapter = create_adapter(api_client, name="v4-attempt-adapter")
    save_version(api_client, adapter["id"])
    response = api_client.post(f"/api/adapters/{adapter['id']}/executions", json={})
    assert response.status_code == 202, response.text
    claim = _claim(api_client, worker["id"])
    assert claim.status_code == 200, claim.text
    payload = claim.json()
    secret, instance_id = "dlrw4_" + secrets.token_hex(32), uuid.uuid4()
    with factory.begin() as session:
        row = session.get(Worker, worker["id"])
        attempt = session.get(ExecutionAttempt, payload["attempt_id"])
        assert row is not None and attempt is not None
        now = session.scalar(select(func.clock_timestamp()))
        assert now is not None
        # Synthetic persisted v4 binding; no unimplemented enrollment or
        # Claim route is presented as live by this isolated service test.
        credential_id = None
        if not legacy:
            row.identity_enrolled_at = now
            row.protocol_version = 4
            row.instance_id = instance_id
            row.instance_generation = 1
            row.instance_lease_until = now + timedelta(minutes=5)
            row.scheduling_state = "draining"
            attempt.worker_identity_id = row.identity_id
            attempt.worker_instance_id = instance_id
            attempt.worker_instance_generation = 1
            credential = WorkerCredential(
                worker_id=row.id,
                kind="runtime",
                secret_digest=hashlib.sha256(bytes.fromhex(secret.removeprefix("dlrw4_"))).digest(),
            )
            session.add(credential)
            session.flush()
            credential_id = credential.id
    return {
        "worker_id": worker["id"],
        "execution_id": response.json()["id"],
        "attempt_id": payload["attempt_id"],
        "adapter_id": adapter["id"],
        "instance_id": instance_id,
        "instance_generation": 1,
        "credential": secret,
        "credential_id": credential_id,
        "action": AttemptActionBody(
            attempt_id=payload["attempt_id"],
            fencing_token=payload["fencing_token"],
            claim_token=payload["claim_token"],
        ),
    }


def _setup(api_client, factory, *, short=False, short_seconds=None):
    facts = _fixture(api_client, factory)
    authority = ProofAuthority(uuid4(), uuid4(), b"s" * 32)
    candidate_id = uuid4()
    with factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        worker = session.get(Worker, facts["worker_id"])
        worker.instance_lease_until = now + timedelta(seconds=30)
        session.add(
            WorkerInstanceHistory(
                worker_id=worker.id, instance_id=facts["instance_id"], generation=1
            )
        )
        session.flush()
        session.add(
            WorkerLeaseCandidateV4(
                worker_id=worker.id,
                worker_identity_id=worker.identity_id,
                instance_id=facts["instance_id"],
                instance_generation=1,
                revision=1,
                candidate_id=candidate_id,
                nominal_until=worker.instance_lease_until,
                guard_until=worker.instance_lease_until,
                proof_before=worker.instance_lease_until,
                writer_xid=session.scalar(select(func.txid_current())),
            )
        )
    instance_ref = CandidateRef(facts["worker_id"], facts["instance_id"], 1, 1, candidate_id)
    instance_proof = issue_committed_candidate_proof(
        factory, expected=instance_ref, credential=facts["credential"], authority=authority
    ).token
    with factory.begin() as session:
        execution, _adapter, old, slot = attempt_service._lock_attempt_context(
            session, facts["worker_id"], facts["attempt_id"], existing_only=True
        )
        old.status = "worker_lost"
        slot.active_attempt_id = None
        slot.lease_expires_at = None
        session.flush()
        now = session.scalar(select(func.clock_timestamp()))
        new = ExecutionAttempt(
            execution_id=execution.id,
            adapter_id=old.adapter_id,
            attempt_no=old.attempt_no + 1,
            worker_id=old.worker_id,
            worker_identity_id=old.worker_identity_id,
            worker_instance_id=old.worker_instance_id,
            worker_instance_generation=old.worker_instance_generation,
            fencing_token=slot.fencing_token + 1,
            claim_token_hash=old.claim_token_hash,
            cleanup_token_hash=old.cleanup_token_hash,
            lease_expires_at=now
            + timedelta(seconds=short_seconds if short_seconds is not None else 6 if short else 20),
            status="claimed",
            claimed_at=now,
        )
        ref = stage_initial_attempt_candidate(
            session,
            execution=execution,
            slot=slot,
            attempt=new,
            credential=facts["credential"],
            instance_proof=instance_proof,
            authority=authority,
        )
        execution.attempt_count = new.attempt_no
        slot.active_attempt_id = ref.attempt_id
        slot.fencing_token = ref.fencing_token
        slot.lease_expires_at = new.lease_expires_at
        session.flush()
        action = AttemptActionBody(
            attempt_id=ref.attempt_id,
            fencing_token=ref.fencing_token,
            claim_token=facts["action"].claim_token,
        )
        with pytest.raises(AttemptLeaseCandidateError):
            _issue_in_session(
                session,
                expected=ref,
                credential=facts["credential"],
                instance_proof=instance_proof,
                action=action,
                authority=authority,
            )
    issued = issue_attempt_candidate_proof(
        factory,
        expected=ref,
        credential=facts["credential"],
        instance_proof=instance_proof,
        action=action,
        authority=authority,
    )
    return facts, authority, instance_proof, ref, action, issued.token


@pytest.mark.parametrize("remaining_seconds", [4, 5])
def test_initial_candidate_rejects_insufficient_worker_proof_margin(
    api_client: TestClient,
    session_factory: sessionmaker[Session],
    remaining_seconds: int,
) -> None:
    with pytest.raises(AttemptLeaseCandidateError):
        _setup(api_client, session_factory, short_seconds=remaining_seconds)

    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(AttemptLeaseCandidateV4)) == 0


def _args(facts, authority, instance_proof, ref, action):
    return dict(
        worker_id=facts["worker_id"],
        attempt_id=ref.attempt_id,
        credential=facts["credential"],
        instance_id=facts["instance_id"],
        generation=1,
        instance_proof=instance_proof,
        action=action,
        authority=authority,
    )


@pytest.fixture
def successful_result_context(api_client, session_factory):
    from dlr.control.schemas.reliable_runtime import AttemptResultBody
    from dlr.control.services import attempt_result_intent_v4 as intents

    facts, authority, instance_proof, ref, action, attempt_proof = _setup(
        api_client, session_factory
    )
    result = AttemptResultBody(**action.model_dump(), status="succeeded", output={"ok": True})
    return intents.ResultIntentContext(
        facts["worker_id"],
        ref.attempt_id,
        facts["credential"],
        facts["instance_id"],
        1,
        instance_proof,
        attempt_proof,
        result,
        authority,
    )


def test_attempt_renewal_does_not_take_adapter_row_lock(api_client, session_factory):
    facts, authority, instance_proof, ref, action, attempt_proof = _setup(
        api_client, session_factory
    )
    with session_factory() as blocker:
        blocker.execute(
            text("SELECT id FROM adapters WHERE id=:id FOR UPDATE"),
            {"id": facts["adapter_id"]},
        )
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout='250ms'"))
            renewed = stage_attempt_renewal(
                session,
                worker_id=facts["worker_id"],
                attempt_id=ref.attempt_id,
                credential=facts["credential"],
                instance_id=facts["instance_id"],
                generation=1,
                instance_proof=instance_proof,
                attempt_proof=attempt_proof,
                action=action,
                authority=authority,
            )
            assert renewed.attempt_id == ref.attempt_id
            session.commit()
        blocker.rollback()


def test_result_intent_check_does_not_take_adapter_row_lock(
    successful_result_context, session_factory
):
    from dlr.control.services import attempt_result_intent_v4 as intents

    context = successful_result_context
    with session_factory() as blocker:
        adapter_id = blocker.scalar(
            select(ExecutionAttempt.adapter_id).where(ExecutionAttempt.id == context.attempt_id)
        )
        blocker.execute(
            text("SELECT id FROM adapters WHERE id=:id FOR UPDATE"),
            {"id": adapter_id},
        )
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout='250ms'"))
            intents._snapshot(session, context)
            session.rollback()
        blocker.rollback()


@pytest.mark.parametrize("change", ["clock", "credential", "expiry", "transaction"])
def test_result_recheck_keeps_current_time_locked_rows_and_transaction(
    successful_result_context, session_factory, monkeypatch, change
):
    from dlr.control.services import attempt_result_intent_v4 as intents

    context = successful_result_context
    with session_factory() as session:
        checks = intents._IntentChecks(session, context)
        assert checks.versions is not None
        checks.recheck()
        if change == "clock":
            monkeypatch.setattr(
                intents.worker_availability, "current_time", lambda _: checks.instance.guard_until
            )
        elif change == "credential":
            session.execute(
                text(
                    "UPDATE worker_credentials SET revoked_at = clock_timestamp() "
                    "WHERE worker_id = :worker AND kind = 'runtime'"
                ),
                {"worker": context.worker_id},
            )
        elif change == "expiry":
            expiry = min(checks.instance.guard_until, checks.lease.guard_until) - timedelta(
                seconds=1
            )
            session.execute(
                text(
                    "UPDATE worker_credentials SET expires_at = :expiry "
                    "WHERE worker_id = :worker AND kind = 'runtime'"
                ),
                {"worker": context.worker_id, "expiry": expiry},
            )
            checks.recheck()
            monkeypatch.setattr(intents.worker_availability, "current_time", lambda _: expiry)
        else:
            session.rollback()
        with pytest.raises(intents.ResultIntentError):
            checks.recheck()


@pytest.mark.parametrize("phase", ["stage", "observe"])
def test_result_checks_expiry_after_the_intent_write_or_lock(
    successful_result_context, session_factory, monkeypatch, phase
):
    from dlr.control.services import attempt_result_intent_v4 as intents

    ctx = successful_result_context
    if phase == "observe":
        with session_factory.begin() as session:
            ref = intents.stage_result_intent(session, ctx, max_body_bytes=100_000)
    with session_factory() as session:
        expires = session.get(WorkerLeaseCandidateV4, ctx.worker_id).guard_until
        blocked = False
        original_clock = intents.worker_availability.current_time
        monkeypatch.setattr(
            intents.worker_availability,
            "current_time",
            lambda s: expires if blocked else original_clock(s),
        )

        def after_sql(_conn, _cursor, statement, *_args):
            nonlocal blocked
            sql = statement.lower()
            if phase == "stage":
                blocked |= "insert into attempt_result_intents_v4" in sql
            else:
                blocked |= "from attempt_result_intents_v4" in sql and "for update" in sql

        connection = session.connection()
        event.listen(connection, "after_cursor_execute", after_sql)
        try:
            with pytest.raises(intents.ResultIntentError):
                if phase == "stage":
                    intents.stage_result_intent(session, ctx, max_body_bytes=100_000)
                else:
                    intents.observe_result_in_session(
                        session, ctx, ref, max_body_bytes=100_000, observation_nonce=uuid4()
                    )
            assert blocked
        finally:
            event.remove(connection, "after_cursor_execute", after_sql)


def test_unchanged_result_locks_are_acquired_once_per_transaction(
    successful_result_context, session_factory, monkeypatch
):
    from unittest.mock import Mock

    from dlr.control.services import attempt_result_intent_v4 as intents

    snapshot = Mock(wraps=intents._snapshot)
    monkeypatch.setattr(intents, "_snapshot", snapshot)
    ctx = successful_result_context
    with session_factory.begin() as session:
        ref = intents.stage_result_intent(session, ctx, max_body_bytes=100_000)
    assert snapshot.call_count == 1
    with session_factory.begin() as session:
        observed = intents.observe_result_in_session(
            session, ctx, ref, max_body_bytes=100_000, observation_nonce=uuid4()
        )
    assert observed.token and snapshot.call_count == 2


def test_finalize_rechecks_proof_after_intent_lock_before_terminal_write(
    successful_result_context, session_factory, monkeypatch
):
    from unittest.mock import Mock

    from dlr.control.models import AttemptResultIntentV4
    from dlr.control.services import attempt_result_finalize_v4 as finalizer
    from dlr.control.services import attempt_result_intent_v4 as intents

    ctx = successful_result_context
    with session_factory.begin() as session:
        ref = intents.stage_result_intent(session, ctx, max_body_bytes=100_000)
    with session_factory() as session:
        proof = intents.observe_result_in_session(
            session, ctx, ref, max_body_bytes=100_000, observation_nonce=uuid4()
        )
    before_attestation = proof.observed_at - timedelta(microseconds=1)
    # The case exercises ownership in real PG transactions. The deployment
    # fence itself is exercised by the restricted-role integration tests.
    gate = Mock(spec=["check"])
    control = finalizer.ResultControlFence(Mock(), uuid4(), "fixture", gate.check)
    monkeypatch.setattr(finalizer, "_control_authority", lambda *_: (gate, ctx.authority))
    locked = False

    def after_sql(_conn, _cursor, statement, *_args):
        nonlocal locked
        sql = statement.lower()
        locked |= "from attempt_result_intents_v4" in sql and "for update" in sql

    def finalize():
        finalizer.finalize_unconfirmed_result(
            session_factory, ctx, ref, proof, max_body_bytes=100_000, _control=control
        )

    engine = session_factory.kw["bind"]
    with monkeypatch.context() as patch_clock:
        clock = intents.worker_availability.current_time
        verify = Mock(wraps=finalizer.verify_result_attestation)
        finish = Mock(wraps=finalizer.attempt.finish_attempt)
        patch_clock.setattr(finalizer, "verify_result_attestation", verify)
        patch_clock.setattr(finalizer.attempt, "finish_attempt", finish)
        patch_clock.setattr(
            intents.worker_availability,
            "current_time",
            lambda s: before_attestation if locked else clock(s),
        )
        event.listen(engine, "after_cursor_execute", after_sql)
        try:
            with pytest.raises(finalizer.ResultFinalizeRejected):
                finalize()
        finally:
            event.remove(engine, "after_cursor_execute", after_sql)
        verify.assert_called_once()
        assert verify.call_args.kwargs["now"] == before_attestation
        finish.assert_not_called()
    with session_factory() as session:
        assert locked
        assert (
            session.get(ExecutionAttempt, ctx.attempt_id).status
            not in attempt_service.TERMINAL_ATTEMPT_STATUSES
        )
        assert session.get(AttemptResultIntentV4, ctx.attempt_id).finalization_id is None
    with pytest.raises(finalizer.ResultFinalizeUnknown):
        finalize()
    with session_factory() as session:
        assert session.get(ExecutionAttempt, ctx.attempt_id).status == "succeeded"
        assert session.get(AttemptResultIntentV4, ctx.attempt_id).finalization_id is not None


def test_attempt_renewal_replay_returns_the_same_direct_successor(api_client, session_factory):
    facts, authority, instance, initial, action, old = _setup(api_client, session_factory)
    args = _args(facts, authority, instance, initial, action)
    assert parse_untrusted_attempt_proof(old) is not None
    with session_factory.begin() as session:
        first = stage_attempt_renewal(session, attempt_proof=old, **args)
    with session_factory.begin() as session:
        assert stage_attempt_renewal(session, attempt_proof=old, **args) == first
        assert session.get(AttemptLeaseCandidateV4, initial.attempt_id).revision == 2
    current = issue_attempt_candidate_proof(
        session_factory,
        expected=first,
        credential=facts["credential"],
        instance_proof=instance,
        action=action,
        authority=authority,
    ).token
    with session_factory.begin() as session:
        last = stage_attempt_renewal(session, attempt_proof=current, **args)
        assert session.get(AttemptLeaseCandidateV4, initial.attempt_id).revision == 3
    with session_factory.begin() as session, pytest.raises(AttemptLeaseCandidateError):
        stage_attempt_renewal(session, attempt_proof=old, **args)
    with session_factory() as session:
        saved = session.get(AttemptLeaseCandidateV4, initial.attempt_id)
        assert (saved.revision, saved.candidate_id) == (3, last.candidate_id)


@pytest.mark.parametrize("invalid", ["other_instance", "expired_predecessor"])
def test_force_stop_requires_a_current_or_valid_predecessor_proof(
    api_client, session_factory, monkeypatch, invalid
):
    from dataclasses import replace
    from unittest.mock import Mock

    from dlr.control.services import attempt_lease_candidates_v4 as candidates
    from dlr.control.services.attempt_lease_proof_v4 import issue_attempt_lease_proof

    facts, authority, instance, initial, action, old = _setup(api_client, session_factory)
    args = _args(facts, authority, instance, initial, action)
    with session_factory.begin() as session:
        row = session.get(AttemptLeaseCandidateV4, initial.attempt_id)
        binding = candidates._binding(row, authority)
        now = session.scalar(select(func.clock_timestamp()))
        stage_attempt_renewal(session, attempt_proof=old, **args)
    if invalid == "other_instance":
        old = issue_attempt_lease_proof(
            key=authority.key, binding=replace(binding, instance_id=uuid4()), observed_at=now
        ).token
    else:
        with session_factory.begin() as session:
            row = session.get(AttemptLeaseCandidateV4, initial.attempt_id)
            prior_cutoff = row.proof_before
        monkeypatch.setattr(candidates.worker_availability, "current_time", lambda _: prior_cutoff)
    stop = Mock(return_value=uuid4())
    monkeypatch.setattr(candidates.worker_availability, "force_stop_operation_locked", stop)
    with session_factory.begin() as session, pytest.raises(AttemptLeaseCandidateError) as rejected:
        stage_attempt_renewal(session, attempt_proof=old, **args)
    assert type(rejected.value) is AttemptLeaseCandidateError
    stop.assert_not_called()
    with session_factory() as session:
        assert session.get(AttemptLeaseCandidateV4, initial.attempt_id).revision == 2


def test_cancel_before_attempt_renewal_does_not_extend_lease(api_client, session_factory):
    facts, authority, instance, initial, action, old = _setup(api_client, session_factory)
    args = _args(facts, authority, instance, initial, action)
    with session_factory.begin() as session:
        execution = session.get(Execution, facts["execution_id"])
        execution.cancel_requested = True
        previous = session.get(ExecutionAttempt, initial.attempt_id).lease_expires_at
    with session_factory.begin() as session, pytest.raises(AttemptLeaseCandidateError):
        stage_attempt_renewal(session, attempt_proof=old, **args)
    with session_factory.begin() as session:
        assert session.get(ExecutionAttempt, initial.attempt_id).lease_expires_at == previous
        assert session.get(AttemptLeaseCandidateV4, initial.attempt_id).revision == 1
        # Cancellation does not invalidate the old proof for a separately
        # authorized result/cleanup path while its existing lease remains live.
        assert validate_current_attempt_proof(session, attempt_proof=old, **args).revision == 1


def test_cancel_after_attempt_candidate_commit_blocks_proof(api_client, session_factory):
    facts, authority, instance, initial, action, old = _setup(api_client, session_factory)
    args = _args(facts, authority, instance, initial, action)
    with session_factory.begin() as session:
        successor = stage_attempt_renewal(session, attempt_proof=old, **args)
    with session_factory.begin() as session:
        session.get(Execution, facts["execution_id"]).cancel_requested = True
    with pytest.raises(AttemptLeaseCandidateError):
        issue_attempt_candidate_proof(
            session_factory,
            expected=successor,
            credential=facts["credential"],
            instance_proof=instance,
            action=action,
            authority=authority,
        )
    with session_factory.begin() as session, pytest.raises(AttemptLeaseCandidateError):
        stage_attempt_renewal(session, attempt_proof=old, **args)
    with session_factory.begin() as session, pytest.raises(AttemptLeaseCandidateError):
        validate_current_attempt_proof(session, attempt_proof=old, **args)


def test_second_attempt_renewal_commit_after_guard_cannot_be_proven(api_client, session_factory):
    facts, authority, instance, initial, action, old = _setup(
        api_client, session_factory, short=True
    )
    args = _args(facts, authority, instance, initial, action)
    with session_factory.begin() as session:
        timely = stage_attempt_renewal(session, attempt_proof=old, **args)
    current = issue_attempt_candidate_proof(
        session_factory,
        expected=timely,
        credential=facts["credential"],
        instance_proof=instance,
        action=action,
        authority=authority,
    ).token
    with session_factory.begin() as session:
        session.execute(
            text(
                "CREATE FUNCTION dlr129_delay_candidate_attempt_commit() "
                "RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN PERFORM pg_sleep(1.8); RETURN NULL; END $$"
            )
        )
        session.execute(
            text(
                "CREATE CONSTRAINT TRIGGER dlr129_delay_candidate_attempt_commit "
                "AFTER UPDATE ON attempt_lease_candidates_v4 DEFERRABLE INITIALLY DEFERRED "
                "FOR EACH ROW EXECUTE FUNCTION dlr129_delay_candidate_attempt_commit()"
            )
        )
    try:
        with session_factory() as writer:
            late = stage_attempt_renewal(writer, attempt_proof=current, **args)
            commit_started, observe_started, issue_started = Event(), Event(), Event()

            def commit():
                commit_started.set()
                writer.commit()

            def observe():
                observe_started.set()
                with session_factory.begin() as session:
                    return observe_expired_attempt_candidate(
                        session, worker_id=facts["worker_id"], attempt_id=initial.attempt_id
                    )

            def issue():
                issue_started.set()
                return issue_attempt_candidate_proof(
                    session_factory,
                    expected=late,
                    credential=facts["credential"],
                    instance_proof=instance,
                    action=action,
                    authority=authority,
                )

            with ThreadPoolExecutor(max_workers=3) as pool:
                committing = pool.submit(commit)
                observing = pool.submit(observe)
                issuing = pool.submit(issue)
                assert commit_started.wait(2) and observe_started.wait(2) and issue_started.wait(2)
                time.sleep(0.2)
                assert not committing.done() and not observing.done() and not issuing.done()
                committing.result(timeout=5)
                assert not observing.result(timeout=5)
                with pytest.raises(AttemptLeaseCandidateError):
                    issuing.result(timeout=5)
    finally:
        with session_factory.begin() as session:
            session.execute(
                text(
                    "DROP TRIGGER dlr129_delay_candidate_attempt_commit "
                    "ON attempt_lease_candidates_v4"
                )
            )
            session.execute(text("DROP FUNCTION dlr129_delay_candidate_attempt_commit()"))
    with session_factory.begin() as session:
        with pytest.raises(AttemptLeaseCandidateError):
            validate_current_attempt_proof(session, attempt_proof=current, **args)
        assert not observe_expired_attempt_candidate(
            session, worker_id=facts["worker_id"], attempt_id=initial.attempt_id
        )


def test_written_claim_offer_is_reauthenticated_before_return(monkeypatch):
    from dlr.control.services import claim_child_v4, claim_operations_v4

    session = Mock()
    row = object()
    fence, proof, stored = object(), object(), object()
    wire = b'{"decision":"EXECUTE"}'
    decision = SimpleNamespace(_wire_bytes=wire)
    record = Mock(return_value=row)
    monkeypatch.setattr(claim_operations_v4, "record_for_message", record)
    get_fence = Mock(return_value=fence)
    get_proof = Mock(return_value=proof)
    existing = Mock(return_value=(decision, stored))

    assert claim_child_v4._reauthenticate_offer(
        session,
        key={"worker_id": 1},
        message=object(),
        get_fence=get_fence,
        get_proof_authority=get_proof,
        existing_offer=existing,
    ) == (decision, stored, wire)
    get_fence.assert_called_once_with(session)
    get_proof.assert_called_once_with(session)
    existing.assert_called_once_with(session, row, fence, proof)


def test_claim_confirmation_deadline_survives_takeover_without_extension(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4

    facts = _fixture(api_client, session_factory)
    message = build_dispatch_message(
        execution_id=facts["execution_id"],
        dispatch_generation=2,
        adapter_id=facts["adapter_id"],
        language="python",
        resource_class="default",
        target_worker_id=facts["worker_id"],
    )
    token = "e" + "p" * 42
    response_wire = b'{"decision":"EXECUTE"}'
    with session_factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        session.add(
            ExecutionOutbox(
                execution_id=message.execution_id,
                dispatch_generation=2,
                message_id=message.message_id,
                routing_key=worker_routing_key(message.target_worker_id),
                payload_json=message.model_dump(mode="json"),
                payload_bytes=len(serialize_dispatch_message(message)),
                status="published",
                available_at=now,
            )
        )
        proposal = ClaimProposal(
            facts["attempt_id"],
            1,
            1,
            now + timedelta(seconds=30),
            "claim-secret",
            "cleanup-secret",
            hashlib.sha256(response_wire).digest(),
        )
    with session_factory() as session:
        stored = prepare_operation(
            session,
            worker_id=message.target_worker_id,
            instance_id=facts["instance_id"],
            generation=1,
            message=message,
            proposal_token=token,
            decision="EXECUTE",
            response_wire=response_wire,
            proposal=proposal,
            retain_until=now + timedelta(days=1),
            prepare_until=now + timedelta(seconds=25),
            check_authority=lambda: None,
        )
        confirm_until = now + timedelta(seconds=4)
        stored = bind_confirm_deadline(
            session, proposal_token=token, stored=stored, confirm_until=confirm_until
        )
        session.commit()
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        assert recovered.prepare_until > now + timedelta(seconds=20)
        assert recovered.confirm_until == confirm_until
        monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
        assert claim_child_v4._confirmation_deadline(recovered, 105.0, now) == confirm_until
        with pytest.raises(ValueError):
            claim_child_v4._confirmation_deadline(
                replace(recovered, confirm_until=None),
                99.0,
                now,
            )


def test_confirmation_deadline_clamps_to_the_original_absolute_header(monkeypatch):
    from dlr.control.services import claim_child_v4

    now = datetime(2026, 1, 1, tzinfo=UTC)
    absolute = now + timedelta(seconds=2)
    absolute_ns = int(absolute.timestamp()) * 1_000_000_000
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    stored = SimpleNamespace(prepare_until=now + timedelta(seconds=10), confirm_until=None)
    assert claim_child_v4._confirmation_deadline(stored, 105.0, now, absolute_ns) == absolute


def test_confirmation_check_rejects_a_fence_query_that_crosses_the_cutoff(monkeypatch):
    from dlr.control.services import claim_child_v4

    now = [100.0]
    local_check = Mock()
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: now[0])

    def fence_check():
        now[0] = 105.0

    with pytest.raises(ValueError):
        claim_child_v4._check_confirmation_authority(
            deadline=110.0,
            input_cutoff=105.0,
            local_check=local_check,
            fence_check=fence_check,
        )
    assert local_check.call_count == 1


def test_confirmation_check_revalidates_after_a_fence_query_before_cutoff(monkeypatch):
    from dlr.control.services import claim_child_v4

    now = [100.0]
    local_check = Mock()
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: now[0])

    def fence_check():
        now[0] = 104.0

    claim_child_v4._check_confirmation_authority(
        deadline=110.0,
        input_cutoff=105.0,
        local_check=local_check,
        fence_check=fence_check,
    )
    assert local_check.call_count == 2


def _prepared_claim_operation(api_client, session_factory, *, prepare_seconds=25, token_prefix="t"):
    facts = _fixture(api_client, session_factory)
    message = build_dispatch_message(
        execution_id=facts["execution_id"],
        dispatch_generation=2,
        adapter_id=facts["adapter_id"],
        language="python",
        resource_class="default",
        target_worker_id=facts["worker_id"],
    )
    token = token_prefix + "p" * 42
    response_wire = b'{"decision":"EXECUTE"}'
    with session_factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        session.add(
            ExecutionOutbox(
                execution_id=message.execution_id,
                dispatch_generation=2,
                message_id=message.message_id,
                routing_key=worker_routing_key(message.target_worker_id),
                payload_json=message.model_dump(mode="json"),
                payload_bytes=len(serialize_dispatch_message(message)),
                status="published",
                available_at=now,
            )
        )
        proposal = ClaimProposal(
            facts["attempt_id"],
            1,
            1,
            now + timedelta(seconds=30),
            "claim-secret",
            "cleanup-secret",
            hashlib.sha256(response_wire).digest(),
        )
    with session_factory() as session:
        stored = prepare_operation(
            session,
            worker_id=message.target_worker_id,
            instance_id=facts["instance_id"],
            generation=1,
            message=message,
            proposal_token=token,
            decision="EXECUTE",
            response_wire=response_wire,
            proposal=proposal,
            retain_until=now + timedelta(days=1),
            prepare_until=now + timedelta(seconds=prepare_seconds),
            check_authority=lambda: None,
        )
    return facts, message, token, proposal, now, stored


def _crash_confirmation_child(session_factory, token, crash_window, ready):
    from dlr.control.services import claim_child_v4, claim_operations_v4, worker_availability

    session_factory.kw["bind"].dispose(close=False)
    with session_factory() as session:
        stored = load_operation(session, proposal_token=token, live_only=True)
        observed_at = session.scalar(select(func.clock_timestamp()))
        worker_availability.current_time = lambda _session: observed_at
        claim_child_v4._clock = lambda: 100.0
        if crash_window == "before_commit":
            bind = claim_operations_v4.bind_confirm_deadline

            def blocked_bind(*args, **kwargs):
                bound = bind(*args, **kwargs)
                ready.send((observed_at, bound.confirm_until))
                time.sleep(60)
                return bound

            claim_operations_v4.bind_confirm_deadline = blocked_bind
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=stored,
            input_cutoff=104.0,
            check_authority=lambda: None,
        )
        ready.send((observed_at, bound.confirm_until))
        time.sleep(60)


@pytest.mark.skipif(sys.platform != "linux", reason="requires fork and SIGKILL")
@pytest.mark.parametrize("crash_window", ["before_commit", "after_commit"])
def test_confirmation_crash_takeover_keeps_original_request_budget(
    api_client, session_factory, monkeypatch, crash_window
):
    from dlr.control.services import claim_child_v4, worker_availability

    _, _, token, _, _, _ = _prepared_claim_operation(api_client, session_factory, token_prefix="k")
    context = multiprocessing.get_context("fork")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(
        target=_crash_confirmation_child,
        args=(session_factory, token, crash_window, send),
    )
    process.start()
    send.close()
    try:
        assert receive.poll(10), process.exitcode
        observed_at, original_cutoff = receive.recv()
    finally:
        if process.is_alive():
            process.kill()
        process.join(5)
        receive.close()
    assert process.exitcode == -signal.SIGKILL
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 101.0)
    monkeypatch.setattr(
        worker_availability,
        "current_time",
        lambda _session: observed_at + timedelta(seconds=1),
    )
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        if crash_window == "before_commit":
            assert recovered.confirm_until is None
        else:
            assert recovered.confirm_until == original_cutoff
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=recovered,
            input_cutoff=104.0,
            check_authority=lambda: None,
        )
        assert bound.confirm_until == original_cutoff
        assert bound.confirm_until == observed_at + timedelta(seconds=4)


def test_prepared_claim_takeover_accepts_first_confirmation(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4, worker_availability

    facts, message, token, proposal, _, stored = _prepared_claim_operation(
        api_client, session_factory
    )
    assert stored.confirm_until is None
    claim_child_v4._validate_resume_operation(stored)
    with pytest.raises(ValueError):
        claim_child_v4._validate_resume_operation(
            replace(stored, state="committed", confirm_until=None)
        )
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        claim_child_v4._validate_resume_operation(recovered)
        observed_at = session.scalar(select(func.clock_timestamp()))
        monkeypatch.setattr(worker_availability, "current_time", lambda _session: observed_at)
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=recovered,
            input_cutoff=105.0,
            check_authority=lambda: None,
        )
        assert bound.confirm_until == observed_at + timedelta(seconds=5)
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        assert recovered.proposal_token == token
        assert recovered.attempt_id is None
        assert recovered.proposal == proposal
        assert recovered.confirm_until == bound.confirm_until
        assert (
            claim_child_v4._confirmation_deadline(recovered, 110.0, observed_at)
            == bound.confirm_until
        )


def test_confirmation_cutoff_survives_attempt_write_rollback(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4

    facts, _, token, proposal, _, _ = _prepared_claim_operation(
        api_client, session_factory, token_prefix="r"
    )
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=recovered,
            input_cutoff=105.0,
            check_authority=lambda: None,
        )
        commit_operation(
            session,
            proposal_token=token,
            attempt_id=facts["attempt_id"],
            lease_expires_at=proposal.lease_expires_at,
        )
        session.rollback()
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        assert recovered.state == "prepared"
        assert recovered.attempt_id is None
        assert recovered.confirm_until == bound.confirm_until
        claim_child_v4._validate_resume_operation(recovered)
        observed_at = session.scalar(select(func.clock_timestamp()))
        assert (
            claim_child_v4._confirmation_deadline(recovered, 110.0, observed_at)
            == bound.confirm_until
        )


def test_committed_claim_takeover_keeps_original_cutoff_after_lost_reply(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4

    facts, _, token, proposal, _, _ = _prepared_claim_operation(
        api_client, session_factory, token_prefix="c"
    )
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=recovered,
            input_cutoff=105.0,
            check_authority=lambda: None,
        )
        commit_operation(
            session,
            proposal_token=token,
            attempt_id=facts["attempt_id"],
            lease_expires_at=proposal.lease_expires_at,
        )
        session.commit()
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        assert recovered.state == "committed"
        assert recovered.attempt_id == facts["attempt_id"]
        assert recovered.confirm_until == bound.confirm_until
        claim_child_v4._validate_resume_operation(recovered)
        observed_at = session.scalar(select(func.clock_timestamp()))
        assert (
            claim_child_v4._confirmation_deadline(recovered, 110.0, observed_at)
            == bound.confirm_until
        )


@pytest.mark.parametrize("expired", [False, True])
def test_short_prepare_window_uses_earlier_cutoff(
    api_client, session_factory, monkeypatch, expired
):
    from dlr.control.services import claim_child_v4

    facts, _, token, proposal, _, _ = _prepared_claim_operation(
        api_client, session_factory, prepare_seconds=5, token_prefix="s"
    )
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=recovered,
            input_cutoff=110.0,
            check_authority=lambda: None,
        )
        assert bound.confirm_until == recovered.prepare_until
        if expired:
            monkeypatch.setattr(
                claim_operations_v4.worker_availability,
                "current_time",
                lambda _session: bound.prepare_until + timedelta(seconds=1),
            )
            with pytest.raises(ClaimOperationError):
                commit_operation(
                    session,
                    proposal_token=token,
                    attempt_id=facts["attempt_id"],
                    lease_expires_at=proposal.lease_expires_at,
                )
        else:
            commit_operation(
                session,
                proposal_token=token,
                attempt_id=facts["attempt_id"],
                lease_expires_at=proposal.lease_expires_at,
            )
            session.commit()


def test_confirmation_expiry_before_prepare_rejects_commit(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4

    facts, _, token, proposal, _, _ = _prepared_claim_operation(
        api_client, session_factory, token_prefix="x"
    )
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    with session_factory() as session:
        recovered = load_operation(session, proposal_token=token, live_only=True)
        bound = claim_child_v4._persist_confirmation_deadline(
            session,
            proposal_token=token,
            stored=recovered,
            input_cutoff=101.0,
            check_authority=lambda: None,
        )
        assert bound.confirm_until < bound.prepare_until
        monkeypatch.setattr(
            claim_operations_v4.worker_availability,
            "current_time",
            lambda _session: bound.confirm_until + timedelta(seconds=1),
        )
        with pytest.raises(ClaimOperationError):
            commit_operation(
                session,
                proposal_token=token,
                attempt_id=facts["attempt_id"],
                lease_expires_at=proposal.lease_expires_at,
            )


def test_rejected_confirmation_authority_leaves_no_persisted_cutoff(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4, claim_operations_v4, worker_availability

    _, _, token, _, _, _ = _prepared_claim_operation(api_client, session_factory, token_prefix="f")
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    events = []
    original_bind = claim_operations_v4.bind_confirm_deadline
    original_time = worker_availability.current_time
    observed_at = None

    def bind(*args, **kwargs):
        events.append("bind")
        return original_bind(*args, **kwargs)

    def current_time(session):
        nonlocal observed_at
        events.append("time")
        observed_at = original_time(session)
        return observed_at

    def check_authority():
        events.append("authority")
        raise ValueError("confirmation authority unavailable")

    with session_factory() as session:
        monkeypatch.setattr(claim_operations_v4, "bind_confirm_deadline", bind)
        monkeypatch.setattr(worker_availability, "current_time", current_time)
        recovered = load_operation(session, proposal_token=token, live_only=True)
        events.clear()
        with pytest.raises(ValueError):
            claim_child_v4._persist_confirmation_deadline(
                session,
                proposal_token=token,
                stored=recovered,
                input_cutoff=105.0,
                check_authority=check_authority,
            )
        assert observed_at is not None
    assert events == ["time", "bind", "time", "authority"]
    with session_factory() as session:
        assert load_operation(session, proposal_token=token).confirm_until is None


def test_expired_confirmation_before_commit_leaves_no_persisted_cutoff(
    api_client, session_factory, monkeypatch
):
    from dlr.control.services import claim_child_v4, worker_availability

    _, _, token, _, _, stored = _prepared_claim_operation(
        api_client, session_factory, token_prefix="z"
    )
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: 100.0)
    with session_factory() as session:
        observed_at = session.scalar(select(func.clock_timestamp()))
        recovered = load_operation(session, proposal_token=token, live_only=True)
        times = iter((observed_at, stored.prepare_until))
        monkeypatch.setattr(worker_availability, "current_time", lambda _session: next(times))
        with pytest.raises(ValueError):
            claim_child_v4._persist_confirmation_deadline(
                session,
                proposal_token=token,
                stored=recovered,
                input_cutoff=105.0,
                check_authority=lambda: None,
            )
    with session_factory() as session:
        assert load_operation(session, proposal_token=token).confirm_until is None


def test_confirmation_request_budget_survives_control_takeover_before_commit(monkeypatch):
    from starlette.requests import Request

    from dlr.control.api import worker_claim_v4
    from dlr.control.services import claim_child_v4

    db_now = datetime(2026, 1, 1, tzinfo=UTC)
    db_ns = int(db_now.timestamp()) * 1_000_000_000
    cutoff = db_ns + 5_000_000_000
    stored = SimpleNamespace(prepare_until=db_now + timedelta(seconds=10), confirm_until=None)
    for offset, elapsed in ((-1, 0), (3, 1), (2, 5)):
        now = 100.0 + elapsed
        monkeypatch.setattr(time, "time_ns", Mock(return_value=db_ns + (elapsed + offset) * 10**9))
        monkeypatch.setattr(worker_claim_v4, "_clock", Mock(return_value=now))
        monkeypatch.setattr(claim_child_v4, "_clock", Mock(return_value=now))
        request = Request(
            {
                "type": "http",
                "headers": [(b"x-dlr-claim-confirm-until-ns", str(cutoff).encode())],
            }
        )
        io_cap, header = worker_claim_v4._confirmation_request_cutoff(request)
        assert io_cap == now + 5 and header == cutoff
        observed = db_now + timedelta(seconds=elapsed)
        if elapsed < 5:
            assert claim_child_v4._confirmation_deadline(
                stored, io_cap, observed, header
            ) == db_now + timedelta(seconds=5)
        else:
            with pytest.raises(ValueError):
                claim_child_v4._confirmation_deadline(stored, io_cap, observed, header)
    with pytest.raises(ValueError):
        claim_child_v4._confirmation_deadline(stored, 110.0, db_now, db_ns + 6_000_000_000)


def test_claim_operation_replays_encrypted_response_and_commits_once(api_client, session_factory):
    facts = _fixture(api_client, session_factory)
    message = build_dispatch_message(
        execution_id=facts["execution_id"],
        dispatch_generation=2,
        adapter_id=facts["adapter_id"],
        language="python",
        resource_class="default",
        target_worker_id=facts["worker_id"],
    )
    token = "a" + "p" * 42
    response_wire = b'{"decision":"EXECUTE"}'
    with session_factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        session.add(
            ExecutionOutbox(
                execution_id=message.execution_id,
                dispatch_generation=2,
                message_id=message.message_id,
                routing_key=worker_routing_key(message.target_worker_id),
                payload_json=message.model_dump(mode="json"),
                payload_bytes=len(serialize_dispatch_message(message)),
                status="published",
                available_at=now,
            )
        )
        proposal = ClaimProposal(
            facts["attempt_id"],
            1,
            1,
            now + timedelta(seconds=30),
            "claim-secret",
            "cleanup-secret",
            hashlib.sha256(response_wire).digest(),
        )
        retain_until = now + timedelta(days=1)

    with session_factory() as session:
        stored = prepare_operation(
            session,
            worker_id=message.target_worker_id,
            instance_id=facts["instance_id"],
            generation=1,
            message=message,
            proposal_token=token,
            decision="EXECUTE",
            response_wire=response_wire,
            proposal=proposal,
            retain_until=retain_until,
            prepare_until=now + timedelta(seconds=25),
            check_authority=lambda: None,
        )
    assert stored.proposal_token == token
    assert stored.response_wire == response_wire
    assert stored.state == "prepared"

    with session_factory() as session:
        replay = prepare_operation(
            session,
            worker_id=message.target_worker_id,
            instance_id=facts["instance_id"],
            generation=1,
            message=message,
            proposal_token="b" + "q" * 42,
            decision="EXECUTE",
            response_wire=response_wire,
            proposal=proposal,
            retain_until=retain_until,
            prepare_until=now + timedelta(seconds=25),
            check_authority=lambda: None,
        )
        row = session.get(
            ClaimOperationV4,
            (message.target_worker_id, facts["instance_id"], 1, message.message_id),
        )
        assert replay is None
        original = load_operation(session, proposal_token=token)
        assert original.response_wire == response_wire
        assert row is not None
        assert token not in row.response_ciphertext
        assert "claim-secret" not in row.response_ciphertext
        assert "cleanup-secret" not in row.response_ciphertext
        assert session.scalar(select(func.count()).select_from(ClaimOperationV4)) == 1

        bind_confirm_deadline(
            session,
            proposal_token=token,
            stored=original,
            confirm_until=now + timedelta(seconds=4),
        )
        commit_operation(
            session,
            proposal_token=token,
            attempt_id=facts["attempt_id"],
            lease_expires_at=proposal.lease_expires_at,
        )
        session.commit()
    with session_factory() as session:
        committed = load_operation(session, proposal_token=token)
        assert committed.state == "committed"
        assert committed.attempt_id == facts["attempt_id"]
        assert committed.proposal is not None
        assert committed.proposal.claim_token == "claim-secret"


def test_claim_operation_replaces_only_an_expired_prepared_proposal(api_client, session_factory):
    from dlr.control.services.claim_operations_v4 import ClaimOperationError

    facts = _fixture(api_client, session_factory)
    message = build_dispatch_message(
        execution_id=facts["execution_id"],
        dispatch_generation=2,
        adapter_id=facts["adapter_id"],
        language="python",
        resource_class="default",
        target_worker_id=facts["worker_id"],
    )
    old_token = "c" + "p" * 42
    new_token = "d" + "q" * 42
    old_wire = b'{"decision":"EXECUTE","version":"old"}'
    new_wire = b'{"decision":"EXECUTE","version":"new"}'
    with session_factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        session.add(
            ExecutionOutbox(
                execution_id=message.execution_id,
                dispatch_generation=2,
                message_id=message.message_id,
                routing_key=worker_routing_key(message.target_worker_id),
                payload_json=message.model_dump(mode="json"),
                payload_bytes=len(serialize_dispatch_message(message)),
                status="published",
                available_at=now,
            )
        )
        original = ClaimProposal(
            facts["attempt_id"],
            1,
            1,
            now + timedelta(seconds=30),
            "old-claim-secret",
            "old-cleanup-secret",
            hashlib.sha256(old_wire).digest(),
        )
        fresh = ClaimProposal(
            facts["attempt_id"],
            1,
            1,
            now + timedelta(seconds=30),
            "new-claim-secret",
            "new-cleanup-secret",
            hashlib.sha256(new_wire).digest(),
        )
        retain_until = now + timedelta(days=1)

    with session_factory() as session:
        stored = prepare_operation(
            session,
            worker_id=message.target_worker_id,
            instance_id=facts["instance_id"],
            generation=1,
            message=message,
            proposal_token=old_token,
            decision="EXECUTE",
            response_wire=old_wire,
            proposal=original,
            retain_until=retain_until,
            prepare_until=now + timedelta(seconds=25),
            check_authority=lambda: None,
        )
    assert stored.proposal_token == old_token
    # The Control prepare window ends while the proposed Attempt lease is still live.
    with session_factory.begin() as session:
        row = session.scalar(select(ClaimOperationV4))
        row.prepare_until = now - timedelta(milliseconds=1)
    with session_factory() as session, pytest.raises(ClaimOperationError):
        commit_operation(
            session,
            proposal_token=old_token,
            attempt_id=facts["attempt_id"],
            lease_expires_at=original.lease_expires_at,
        )

    with session_factory() as session:
        refreshed = prepare_operation(
            session,
            worker_id=message.target_worker_id,
            instance_id=facts["instance_id"],
            generation=1,
            message=message,
            proposal_token=new_token,
            decision="EXECUTE",
            response_wire=new_wire,
            proposal=fresh,
            retain_until=retain_until,
            prepare_until=now + timedelta(seconds=25),
            check_authority=lambda: None,
        )
        assert refreshed.proposal_token == new_token
        assert refreshed.response_wire == new_wire
        assert refreshed.proposal == fresh
        with pytest.raises(ClaimOperationError):
            load_operation(session, proposal_token=old_token)
        assert load_operation(session, proposal_token=new_token) == refreshed
        assert session.scalar(select(func.count()).select_from(ClaimOperationV4)) == 1
        row = session.get(
            ClaimOperationV4,
            (message.target_worker_id, facts["instance_id"], 1, message.message_id),
        )
        assert row is not None
        assert old_token not in row.response_ciphertext
        assert "old-claim-secret" not in row.response_ciphertext
        assert "old-cleanup-secret" not in row.response_ciphertext


@pytest.mark.parametrize("failure", ["after_commit", "readback"])
@pytest.mark.parametrize("recovered", [True, False])
def test_start_replays_after_renewal_interruption_without_restarting_attempt(
    monkeypatch, failure, recovered
):
    import json

    from fastapi import HTTPException

    from dlr.control.api import worker_attempt_authority_v4 as api
    from dlr.control.services.control_process_v4 import _RenewalPending, _RenewalRetry
    from dlr.control.services.worker_token_fence_v4 import TokenFenceUnavailable

    now = 100.0
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    attempt = SimpleNamespace(status="claimed", started_at=None, execution_id=7)
    execution = SimpleNamespace(cancel_requested=False)
    session = Mock()
    session.scalar.return_value = started_at
    session.get.side_effect = lambda model, _id: attempt if model is ExecutionAttempt else execution
    process = Mock()
    retry = _RenewalRetry()
    pending = _RenewalPending(retry, now + 1.0)
    fences = 0
    checks = 0

    def fence(_session, *, request_deadline):
        nonlocal fences
        fences += 1
        assert request_deadline == now + api._RENEW_REQUEST_SECONDS
        if failure == "readback" and fences == 2:
            raise pending
        process.check_authority(request_deadline=request_deadline)
        return Mock()

    def check_authority(*, request_deadline):
        nonlocal checks
        checks += 1
        assert request_deadline == now + api._RENEW_REQUEST_SECONDS
        if failure == "after_commit" and checks == 3:
            raise pending

    def await_renewal(observed, wait_until):
        assert observed is retry and wait_until == now + 1.0
        session.rollback.assert_called_once_with()
        if not recovered:
            raise TokenFenceUnavailable("renewal unconfirmed")

    process.worker_fence.side_effect = fence
    process.check_authority.side_effect = check_authority
    process._await_renewal.side_effect = await_renewal
    monkeypatch.setattr(api, "_cache_clock", lambda: now)
    monkeypatch.setattr(api, "_process", lambda _: process)
    monkeypatch.setattr(
        api, "_proved_identity", lambda *_: ("credential", uuid4(), 1, "instance-proof")
    )
    monkeypatch.setattr(api, "_one_header", lambda *_: "attempt-proof")
    monkeypatch.setattr(api.candidates, "validate_current_attempt_proof", Mock())
    monkeypatch.setattr(api, "_anticipate_result", Mock())
    action = AttemptActionBody(attempt_id=3, fencing_token=1, claim_token="x" * 32)

    if recovered:
        response = api._start(Mock(), session, 2, 3, action)
        assert response.status_code == 200
        assert json.loads(response.body)["reason"] == "started"
        assert fences == (3 if failure == "after_commit" else 4)
    else:
        with pytest.raises(HTTPException) as rejected:
            api._start(Mock(), session, 2, 3, action)
        assert rejected.value.status_code == 503
        assert fences == (1 if failure == "after_commit" else 2)
    session.commit.assert_called_once_with()
    session.flush.assert_called_once_with()
    assert attempt.status == "running" and attempt.started_at is started_at
    process._await_renewal.assert_called_once()


def test_start_rollback_failure_returns_503_without_waiting_or_retrying(monkeypatch):
    from fastapi import HTTPException

    from dlr.control.api import worker_attempt_authority_v4 as api
    from dlr.control.services.control_process_v4 import _RenewalPending, _RenewalRetry

    now = 100.0
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    attempt = SimpleNamespace(status="claimed", started_at=None, execution_id=7)
    execution = SimpleNamespace(cancel_requested=False)
    session = Mock()
    session.scalar.return_value = started_at
    session.get.side_effect = lambda model, _id: attempt if model is ExecutionAttempt else execution
    session.rollback.side_effect = RuntimeError("rollback failed")
    process = Mock()
    pending = _RenewalPending(_RenewalRetry(), now + 1.0)
    process.worker_fence.return_value = Mock()
    process.check_authority.side_effect = pending
    monkeypatch.setattr(api, "_cache_clock", lambda: now)
    monkeypatch.setattr(api, "_process", lambda _: process)
    monkeypatch.setattr(
        api, "_proved_identity", lambda *_: ("credential", uuid4(), 1, "instance-proof")
    )
    monkeypatch.setattr(api, "_one_header", lambda *_: "attempt-proof")
    monkeypatch.setattr(api.candidates, "validate_current_attempt_proof", Mock())
    monkeypatch.setattr(api, "_anticipate_result", Mock())
    action = AttemptActionBody(attempt_id=3, fencing_token=1, claim_token="x" * 32)

    with pytest.raises(HTTPException) as rejected:
        api._start(Mock(), session, 2, 3, action)

    assert rejected.value.status_code == 503
    session.rollback.assert_called_once_with()
    session.commit.assert_not_called()
    process.worker_fence.assert_called_once()
    process._await_renewal.assert_not_called()
    api._anticipate_result.assert_not_called()
