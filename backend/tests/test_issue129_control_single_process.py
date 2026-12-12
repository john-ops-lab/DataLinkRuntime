"""Dedicated remote-mode admission uses real PostgreSQL transactions."""

import os
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session, sessionmaker

from dlr.common.config import Settings
from dlr.control.schemas.reliable_runtime import AttemptActionBody
from dlr.control.services import attempt_lease_candidates_v4 as attempt_candidates
from dlr.control.services import claim_child_v4
from dlr.control.services import claim_coordinator_v4 as claim
from dlr.control.services import control_cluster_identity as control
from dlr.control.services import control_process_v4 as lifecycle
from dlr.control.services.control_declaration_v4 import DeploymentDeclaration
from dlr.control.services.worker_token_fence_v4 import TokenFenceUnavailable


@pytest.fixture
def declaration(session_factory):
    value = control.ControlDeclaration(
        cluster_id=uuid4(),
        image_digest="sha256:" + "1" * 64,
        managed_fingerprint="2" * 64,
        builtin_fingerprint="3" * 64,
        attachment_fingerprint="4" * 64,
        capacity_fingerprint="5" * 64,
        master_key="m" * 64,
        admin_token="a" * 64,
        worker_token="w" * 64,
    )
    with session_factory.begin() as session:
        session.execute(
            text("TRUNCATE control_process_instances, control_cluster_authority CASCADE")
        )
        control.provision_authority(session, value, authority_epoch=uuid4())
    return value


def test_single_control_concurrent_start_and_normal_restart(session_factory, declaration):
    barrier = Barrier(2)

    def start():
        instance, token = uuid4(), control.new_instance_token()
        barrier.wait(timeout=5)
        try:
            with session_factory.begin() as session:
                session.execute(text("SET LOCAL lock_timeout = '2s'"))
                control.register_control(
                    session,
                    declaration,
                    instance_id=instance,
                    instance_token=token,
                    single_process=True,
                )
            return instance, token
        except control.ControlIdentityUnavailable:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: start(), range(2)))
    winners = [value for value in outcomes if value is not None]
    assert len(winners) == 1
    instance, token = winners[0]
    with session_factory.begin() as session:
        assert session.scalar(text("SELECT count(*) FROM control_process_instances")) == 1
        first = control.register_control(
            session, declaration, instance_id=instance, instance_token=token, single_process=True
        )
        renewed = control.renew_control(
            session, declaration, instance_id=instance, instance_token=token
        )
        assert renewed.lease_until >= first.lease_until
        control.fence_control(session, declaration, instance_id=instance, instance_token=token)
    with session_factory.begin() as session:
        replacement = control.register_control(
            session,
            declaration,
            instance_id=uuid4(),
            instance_token=control.new_instance_token(),
            single_process=True,
        )
        assert isinstance(replacement, control.DeclaredCompatibility)


def test_control_renewal_coexists_with_fence_but_revocation_waits(session_factory, declaration):
    instance, token = uuid4(), control.new_instance_token()
    with session_factory.begin() as session:
        control.register_control(
            session,
            declaration,
            instance_id=instance,
            instance_token=token,
            single_process=True,
        )

    with session_factory() as holder:
        holder.execute(
            text(
                "SELECT instance_id FROM control_process_instances "
                "WHERE instance_id=:id FOR KEY SHARE"
            ),
            {"id": instance},
        )
        with session_factory.begin() as renewal:
            renewal.execute(text("SET LOCAL lock_timeout = '300ms'"))
            renewed = control.renew_control(
                renewal,
                declaration,
                instance_id=instance,
                instance_token=token,
            )
            assert isinstance(renewed, control.DeclaredCompatibility)
        with session_factory() as revocation:
            revocation.execute(text("SET LOCAL lock_timeout = '300ms'"))
            with pytest.raises(control.ControlIdentityUnavailable):
                control.fence_control(
                    revocation,
                    declaration,
                    instance_id=instance,
                    instance_token=token,
                )
        holder.rollback()


def test_expired_renewal_waits_for_fenced_business_commit(
    session_factory, test_engine, declaration
):
    probe = "issue129_revocation_order_probe"
    with session_factory.begin() as session:
        session.execute(text(f"DROP TABLE IF EXISTS {probe}"))
        session.execute(text(f"CREATE TABLE {probe} (id integer PRIMARY KEY, value text NOT NULL)"))
        session.execute(text(f"INSERT INTO {probe} (id, value) VALUES (1, 'pending')"))

    instance, token = uuid4(), control.new_instance_token()
    with session_factory.begin() as session:
        control.register_control(
            session,
            declaration,
            instance_id=instance,
            instance_token=token,
            single_process=True,
        )

    upgrade_started = Event()

    def observe_upgrade(_conn, _cursor, statement, _parameters, _context, _many):
        if "control_process_instances" in statement and "FOR UPDATE" in statement:
            upgrade_started.set()

    event.listen(test_engine, "before_cursor_execute", observe_upgrade)
    try:
        with session_factory() as holder:
            control.assert_live_control(
                holder,
                declaration,
                instance_id=instance,
                instance_token=token,
            )
            with session_factory.begin() as expiry:
                expiry.execute(
                    text(
                        "UPDATE control_process_instances "
                        "SET lease_until=clock_timestamp() - interval '1s' "
                        "WHERE instance_id=:id"
                    ),
                    {"id": instance},
                )

            def renew_expired():
                with session_factory.begin() as renewal:
                    renewal.execute(text("SET LOCAL lock_timeout = '3s'"))
                    result = control.renew_control(
                        renewal,
                        declaration,
                        instance_id=instance,
                        instance_token=token,
                    )
                    assert isinstance(result, control.ExpiredControl)

            with ThreadPoolExecutor(max_workers=1) as executor:
                renewal = executor.submit(renew_expired)
                assert upgrade_started.wait(timeout=2)
                with pytest.raises(TimeoutError):
                    renewal.result(timeout=0.1)
                with session_factory() as observer:
                    assert (
                        observer.scalar(
                            text(
                                "SELECT revoked FROM control_process_instances "
                                "WHERE instance_id=:id"
                            ),
                            {"id": instance},
                        )
                        is False
                    )
                    assert (
                        observer.scalar(text(f"SELECT value FROM {probe} WHERE id=1")) == "pending"
                    )
                holder.execute(text(f"UPDATE {probe} SET value='committed' WHERE id=1"))
                holder.commit()
                renewal.result(timeout=5)

        with session_factory() as observer:
            row = observer.execute(
                text("SELECT revoked FROM control_process_instances WHERE instance_id=:id"),
                {"id": instance},
            ).one()
            assert row.revoked is True
            assert observer.scalar(text(f"SELECT value FROM {probe} WHERE id=1")) == "committed"
    finally:
        event.remove(test_engine, "before_cursor_execute", observe_upgrade)
        with session_factory.begin() as cleanup:
            cleanup.execute(text(f"DROP TABLE IF EXISTS {probe}"))


def test_expired_renewal_stays_expired_when_database_clock_rolls_back_during_lock_wait(
    session_factory, test_engine, declaration
):
    instance, token = uuid4(), control.new_instance_token()
    with session_factory.begin() as session:
        control.register_control(
            session,
            declaration,
            instance_id=instance,
            instance_token=token,
            single_process=True,
        )

    upgrade_started = Event()

    def observe_upgrade(_conn, _cursor, statement, _parameters, _context, _many):
        if "control_process_instances" in statement and "FOR UPDATE" in statement:
            upgrade_started.set()

    class RollbackClockSession(Session):
        clock_reads = 0

        def scalar(self, statement, *args, **kwargs):
            if str(statement) == "SELECT pg_catalog.clock_timestamp()":
                type(self).clock_reads += 1
                if type(self).clock_reads > 1:
                    return expired_at - timedelta(seconds=1)
            return super().scalar(statement, *args, **kwargs)

    factory = sessionmaker(bind=test_engine, class_=RollbackClockSession)
    event.listen(test_engine, "before_cursor_execute", observe_upgrade)
    try:
        with session_factory() as holder:
            control.assert_live_control(
                holder,
                declaration,
                instance_id=instance,
                instance_token=token,
            )
            with session_factory.begin() as expiry:
                expiry.execute(
                    text(
                        "UPDATE control_process_instances "
                        "SET lease_until=clock_timestamp() - interval '1s' "
                        "WHERE instance_id=:id"
                    ),
                    {"id": instance},
                )
            with session_factory() as observer:
                expired_at = observer.scalar(
                    text("SELECT lease_until FROM control_process_instances WHERE instance_id=:id"),
                    {"id": instance},
                )

            def renew_expired():
                with factory.begin() as renewal:
                    renewal.execute(text("SET LOCAL lock_timeout = '3s'"))
                    return control.renew_control(
                        renewal,
                        declaration,
                        instance_id=instance,
                        instance_token=token,
                    )

            with ThreadPoolExecutor(max_workers=1) as executor:
                renewal = executor.submit(renew_expired)
                assert upgrade_started.wait(timeout=2)
                with pytest.raises(TimeoutError):
                    renewal.result(timeout=0.1)
                holder.rollback()
                assert isinstance(renewal.result(timeout=5), control.ExpiredControl)

        with session_factory() as observer:
            row = observer.execute(
                text(
                    "SELECT revoked, lease_until FROM control_process_instances "
                    "WHERE instance_id=:id"
                ),
                {"id": instance},
            ).one()
            assert row.revoked is True
            assert row.lease_until == expired_at
    finally:
        event.remove(test_engine, "before_cursor_execute", observe_upgrade)


def test_single_control_expired_identity_cannot_resume_after_restart(session_factory, declaration):
    instance, token = uuid4(), control.new_instance_token()
    with session_factory.begin() as session:
        control.register_control(
            session, declaration, instance_id=instance, instance_token=token, single_process=True
        )
        session.execute(
            text(
                "UPDATE control_process_instances "
                "SET lease_until = clock_timestamp() - interval '1s'"
            )
        )
    with session_factory.begin() as session:
        control.register_control(
            session,
            declaration,
            instance_id=uuid4(),
            instance_token=control.new_instance_token(),
            single_process=True,
        )
    with session_factory.begin() as session:
        assert isinstance(
            control.renew_control(session, declaration, instance_id=instance, instance_token=token),
            control.ExpiredControl,
        )


def _process(factory, declaration, monkeypatch):
    with factory() as session:
        epoch = session.scalar(text("SELECT authority_epoch FROM control_cluster_authority"))
    deployment = DeploymentDeclaration(authority=declaration, authority_epoch=epoch)
    monkeypatch.setattr(lifecycle, "read_declaration", lambda _: deployment)
    return lifecycle.ControlProcess(
        Settings(DLR_WORKER_REMOTE_V4_ENABLED=True), factory, deployment
    )


def test_control_renewal_in_flight_keeps_only_the_confirmed_deadline(
    session_factory, test_engine, declaration, monkeypatch
):
    process = _process(session_factory, declaration, monkeypatch)
    assert process._cycle()
    previous = process._confirmed_until
    entered, release = Event(), Event()

    def before_commit(_connection):
        entered.set()
        assert release.wait(5)

    event.listen(test_engine, "commit", before_commit)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            renewal = executor.submit(process._cycle)
            try:
                assert entered.wait(5)
                process.check_authority()
                assert process._confirmed_until == previous
            finally:
                release.set()
            assert renewal.result(timeout=5)
    finally:
        release.set()
        event.remove(test_engine, "commit", before_commit)
        process._finish()


def test_control_renewal_unknown_commit_cannot_use_the_old_confirmation(
    test_engine, session_factory, declaration, monkeypatch
):
    class UnknownCommit(Session):
        fail = False

        def commit(self):
            super().commit()
            if type(self).fail:
                raise OSError("synthetic unknown commit")

    factory = sessionmaker(bind=test_engine, class_=UnknownCommit, expire_on_commit=False)
    process = _process(factory, declaration, monkeypatch)
    assert process._cycle()
    UnknownCommit.fail = True
    try:
        with pytest.raises(OSError):
            process._cycle()
        with pytest.raises(TokenFenceUnavailable):
            process.check_authority()
    finally:
        UnknownCommit.fail = False
        process._finish()


@pytest.mark.parametrize(
    "outcome",
    [
        "released",
        "held",
        "revoked",
        "slot_changed",
        "expired_before_retry",
        "already_unknown",
        "unknown_commit",
        "unknown_rollback",
    ],
)
def test_control_renewal_row_contention(
    test_engine, session_factory, declaration, monkeypatch, outcome
):
    renewals = []
    renew_control = control.renew_control

    def observe_renewal(session, *args, **kwargs):
        if renewals:
            assert session is not renewals[0]
            with pytest.raises(TokenFenceUnavailable):
                process.check_authority()
        renewals.append(session)
        return renew_control(session, *args, **kwargs)

    class ContendedRenewal(Session):
        def rollback(self):
            with pytest.raises(TokenFenceUnavailable):
                process.check_authority()
            if len(renewals) == 1:
                pending = process._renewal_retry
                if outcome == "already_unknown":
                    assert pending is None
                else:
                    assert pending is not None and not pending.rolled_back
                with pytest.raises(TokenFenceUnavailable):
                    process.check_authority(wait_for_renewal_retry=True)
            super().rollback()
            if outcome == "unknown_rollback":
                raise OSError("rollback acknowledgement lost")
            if outcome == "expired_before_retry":
                monkeypatch.setattr(lifecycle, "_cache_clock", lambda: previous)
            if outcome == "slot_changed":
                reader.execute(
                    text(
                        "UPDATE control_process_instances SET ha_slot = 'b' WHERE instance_id = :id"
                    ),
                    {"id": process.instance_id},
                )
            if outcome == "revoked":
                control.fence_control(
                    reader,
                    declaration,
                    instance_id=process.instance_id,
                    instance_token=process._token,
                )
            if outcome != "held":
                reader.commit()

        def commit(self):
            if self in renewals:
                with pytest.raises(TokenFenceUnavailable):
                    process.check_authority()
            super().commit()
            if self in renewals and outcome == "unknown_commit":
                raise OSError("commit acknowledgement lost")

    factory = sessionmaker(bind=test_engine, class_=ContendedRenewal, expire_on_commit=False)
    process = _process(factory, declaration, monkeypatch)
    assert process._cycle()
    previous = process._confirmed_until
    if outcome == "already_unknown":
        with session_factory.begin() as holder:
            holder.execute(text("LOCK TABLE control_process_instances IN ACCESS EXCLUSIVE MODE"))
            with pytest.raises(control.ControlIdentityUnavailable):
                process._cycle()
        with pytest.raises(TokenFenceUnavailable):
            process.check_authority()
    monkeypatch.setattr(control, "renew_control", observe_renewal)
    with session_factory() as reader:
        control.assert_live_control(
            reader, declaration, instance_id=process.instance_id, instance_token=process._token
        )
        reader.execute(
            text(
                "SELECT instance_id FROM control_process_instances "
                "WHERE instance_id=:id FOR NO KEY UPDATE"
            ),
            {"id": process.instance_id},
        )
        if outcome == "released":
            assert process._cycle()
            process.check_authority()
        elif outcome == "expired_before_retry":
            assert process._cycle() is False
            with pytest.raises(TokenFenceUnavailable):
                process.check_authority()
        else:
            error = (
                OSError
                if outcome in {"unknown_commit", "unknown_rollback"}
                else control.ControlIdentityUnavailable
            )
            with pytest.raises(error):
                process._cycle()
            assert process._confirmed_until == previous
            with pytest.raises(TokenFenceUnavailable):
                process.check_authority()
        single_attempt = outcome in {"already_unknown", "expired_before_retry", "unknown_rollback"}
        assert len(renewals) == (1 if single_attempt else 2)
        if outcome == "held":
            monkeypatch.setattr(lifecycle, "_cache_clock", lambda: previous)
            assert process._cycle() is False
            assert len(renewals) == 2
    process._finish()


@pytest.mark.parametrize("outcome", ["confirmed", "commit_unknown", "wait_timeout", "old_deadline"])
def test_worker_first_fence_waits_only_for_the_confirmed_control_retry(
    session_factory, test_engine, declaration, monkeypatch, outcome
):
    retry_started, allow_retry, worker_waiting = Event(), Event(), Event()
    renewals = []
    original_renew = control.renew_control
    fence = object()
    fence_obtained = Event()

    class RenewalSession(Session):
        def commit(self):
            super().commit()
            if outcome == "commit_unknown" and retry_started.is_set():
                raise OSError("renewal commit acknowledgement unavailable")

    def renew(session, *args, **kwargs):
        renewals.append(session)
        if len(renewals) == 2:
            retry_started.set()
            assert allow_retry.wait(5)
        return original_renew(session, *args, **kwargs)

    def acquire(*args, **kwargs):
        fence_obtained.set()
        return fence

    factory = sessionmaker(bind=test_engine, class_=RenewalSession, expire_on_commit=False)
    process = _process(factory, declaration, monkeypatch)
    assert process._cycle()
    previous = process._confirmed_until
    monkeypatch.setattr(control, "renew_control", renew)
    monkeypatch.setattr(lifecycle, "acquire_worker_fence", acquire)
    if outcome == "wait_timeout":
        monkeypatch.setattr(lifecycle, "_WORKER_RENEWAL_RETRY_WAIT_SECONDS", 0.1)
    now = 0.0
    if outcome == "old_deadline":
        assert previous is not None
        now = previous - 0.25
        monkeypatch.setattr(lifecycle, "_cache_clock", lambda: now)
    try:
        with session_factory() as holder, ThreadPoolExecutor(max_workers=2) as executor:
            control.assert_live_control(
                holder, declaration, instance_id=process.instance_id, instance_token=process._token
            )
            holder.execute(
                text(
                    "SELECT instance_id FROM control_process_instances "
                    "WHERE instance_id=:id FOR NO KEY UPDATE"
                ),
                {"id": process.instance_id},
            )
            renewal = executor.submit(process._cycle)
            try:
                assert retry_started.wait(4)
                with pytest.raises(TokenFenceUnavailable):
                    process.check_authority()
                retry = process._renewal_retry
                assert retry is not None
                original_wait = retry.finished.wait

                def wait(seconds):
                    nonlocal now
                    worker_waiting.set()
                    if outcome == "old_deadline":
                        assert 0 < seconds <= 0.25
                        assert original_wait(4)
                        now = previous + 0.05
                        return True
                    return original_wait(seconds)

                monkeypatch.setattr(retry.finished, "wait", wait)

                def enter_worker():
                    with session_factory() as session:
                        return process.worker_fence(session, wait_for_renewal_retry=True)

                worker = executor.submit(enter_worker)
                assert worker_waiting.wait(1)
                assert not fence_obtained.is_set()
                if outcome == "wait_timeout":
                    with pytest.raises(TokenFenceUnavailable):
                        worker.result(timeout=2)
            finally:
                holder.rollback()
                allow_retry.set()
            if outcome == "commit_unknown":
                with pytest.raises(OSError):
                    renewal.result(timeout=4)
                with pytest.raises(TokenFenceUnavailable):
                    worker.result(timeout=2)
            else:
                assert renewal.result(timeout=4)
                if outcome == "confirmed":
                    assert worker.result(timeout=2) is fence
                elif outcome == "old_deadline":
                    with pytest.raises(TokenFenceUnavailable):
                        worker.result(timeout=2)
                    process.check_authority()  # The successor is live for a fresh caller.
        assert len(renewals) == 2
        assert fence_obtained.is_set() == (outcome == "confirmed")
        assert process._renewal_retry is None
    finally:
        process._finish()


@pytest.mark.parametrize(
    "outcome", ["confirmed", "commit_unknown", "claim_deadline", "finalize_deadline"]
)
def test_committed_claim_waits_for_confirmed_control_renewal(
    test_engine, session_factory, declaration, monkeypatch, outcome
):
    retry_started, release_retry = Event(), Event()
    renewals = []
    renew_control = control.renew_control

    class RenewalSession(Session):
        def commit(self):
            super().commit()
            if outcome == "commit_unknown" and retry_started.is_set():
                raise OSError("renewal commit acknowledgement unavailable")

    def renew(session, *args, **kwargs):
        renewals.append(session)
        if len(renewals) == 2:
            retry_started.set()
            assert release_retry.wait(4)
        return renew_control(session, *args, **kwargs)

    offset = 0.0

    def clock():
        return time.monotonic() + offset

    def observe(_session, **_fields):
        process.check_authority()
        return SimpleNamespace(token="observed-attempt-proof")

    monkeypatch.setattr(claim, "_clock", clock)
    monkeypatch.setattr(lifecycle, "_cache_clock", clock)
    factory = sessionmaker(bind=test_engine, class_=RenewalSession, expire_on_commit=False)
    process = _process(factory, declaration, monkeypatch)
    assert process._cycle()
    monkeypatch.setattr(control, "renew_control", renew)
    monkeypatch.setattr(claim.settings, "control_ha_slot", "a")
    observer = Mock(side_effect=observe)
    monkeypatch.setattr(process, "worker_fence", lambda _: Mock())
    monkeypatch.setattr(process, "worker_proof_authority", lambda _: object())
    monkeypatch.setattr(attempt_candidates, "_issue_in_session", observer)
    slot = claim._ClaimSlot()
    reap = Mock(return_value=True)
    monkeypatch.setattr(slot, "_discard_unpublished", reap)
    entry = claim._Claim(
        process=Mock(),
        spawn=Mock(),
        pidfd=3,
        channel=Mock(),
        envelope=Mock(),
        authority=process,
        token="proposal",
        credential="credential",
        worker_id=2,
        instance_id=uuid4(),
        generation=1,
        deadline=clock() + (4.0 if outcome == "claim_deadline" else 20.0),
        decision="EXECUTE",
        size=0,
        state="ready",
    )
    slot._current = entry
    with ThreadPoolExecutor(max_workers=1) as executor:
        limited = outcome in {"claim_deadline", "finalize_deadline"}
        waits = []

        def committed_frame(_channel, *, deadline):
            nonlocal offset, renewal
            assert deadline == min(entry.deadline, entry.input_cutoff)
            with session_factory() as child:
                control.assert_live_control(
                    child,
                    declaration,
                    instance_id=process.instance_id,
                    instance_token=process._token,
                )
                child.execute(
                    text(
                        "SELECT instance_id FROM control_process_instances "
                        "WHERE instance_id=:id FOR NO KEY UPDATE"
                    ),
                    {"id": process.instance_id},
                )
                renewal = executor.submit(process._cycle)
                assert retry_started.wait(3)
                child.commit()
            retry = process._renewal_retry
            assert retry is not None
            assert not retry.finished.is_set()
            with pytest.raises(TokenFenceUnavailable):
                process.check_authority()
            real_wait = retry.finished.wait

            def wait(seconds):
                waits.append(seconds)
                if not limited:
                    release_retry.set()
                return real_wait(seconds)

            monkeypatch.setattr(retry.finished, "wait", wait)
            if limited:
                assert entry.input_cutoff is not None
                offset = min(entry.deadline, entry.input_cutoff) - time.monotonic() - 0.2
            return {
                "state": "committed",
                "candidate": {
                    "worker_id": entry.worker_id,
                    "attempt_id": 3,
                    "instance_id": str(entry.instance_id),
                    "generation": entry.generation,
                    "fencing_token": 1,
                    "revision": 1,
                    "candidate_id": str(uuid4()),
                },
                "action": {"attempt_id": 3, "fencing_token": 1, "claim_token": "x" * 32},
                "execution_timeout_seconds": 60,
                "result_idle_until": clock() + 90,
                "confirmation_deadline": float(min(entry.deadline, entry.input_cutoff)),
            }

        renewal = None
        monkeypatch.setattr(claim, "_read_frame", committed_frame)
        finalize = dict(
            token=entry.token,
            worker_id=entry.worker_id,
            instance_id=entry.instance_id,
            generation=entry.generation,
            credential=entry.credential,
            instance_proof="instance-proof",
        )
        try:
            if outcome == "confirmed":
                assert slot.finalize(**finalize) == "observed-attempt-proof"
                observer.assert_called_once()
            else:
                with pytest.raises(claim.ClaimUnavailable):
                    slot.finalize(**finalize)
                observer.assert_not_called()
            assert len(waits) == 1
            if limited:
                assert 0 < waits[0] <= 0.2
            reap.assert_called_once()
        finally:
            release_retry.set()
            try:
                assert renewal is not None
                if outcome == "commit_unknown":
                    with pytest.raises(OSError, match="acknowledgement unavailable"):
                        renewal.result(timeout=4)
                else:
                    assert renewal.result(timeout=4)
            finally:
                process._finish()


@pytest.mark.parametrize(
    "outcome",
    ["confirmed", "recovered", "not_committed", "candidate_mismatch", "deadline", "cleanup_failed"],
)
def test_candidate_frame_commit_reply_recovery_and_rejections(monkeypatch, outcome):
    now = [time.monotonic()]
    monkeypatch.setattr(claim, "_clock", lambda: now[0])
    monkeypatch.setattr(claim.settings, "control_ha_slot", "a")
    slot = claim._ClaimSlot()
    reap = Mock(return_value=outcome != "cleanup_failed")
    monkeypatch.setattr(slot, "_discard_unpublished", reap)
    authority = Mock()
    if outcome == "not_committed":
        authority.observe_attempt_candidate.side_effect = (
            attempt_candidates.AttemptLeaseCandidateError("not committed")
        )
    else:
        authority.observe_attempt_candidate.return_value = "observed-attempt-proof"
    entry = claim._Claim(
        process=Mock(),
        spawn=Mock(),
        pidfd=3,
        channel=Mock(),
        envelope=Mock(),
        authority=authority,
        token="proposal",
        credential="credential",
        worker_id=2,
        instance_id=uuid4(),
        generation=1,
        deadline=now[0] + 20,
        decision="EXECUTE",
        size=0,
        state="ready",
    )
    slot._current = entry
    candidate_id = uuid4()
    candidate = attempt_candidates.AttemptCandidateRef(
        entry.worker_id, 3, entry.instance_id, entry.generation, 1, 1, candidate_id
    )
    action = AttemptActionBody(attempt_id=3, fencing_token=1, claim_token="x" * 32)

    def frame(state, expected):
        return {
            "state": state,
            "candidate": {
                "worker_id": expected.worker_id,
                "attempt_id": expected.attempt_id,
                "instance_id": str(expected.instance_id),
                "generation": expected.generation,
                "fencing_token": expected.fencing_token,
                "revision": expected.revision,
                "candidate_id": str(expected.candidate_id),
            },
            "action": action.model_dump(mode="json"),
            "execution_timeout_seconds": 60,
            "result_idle_until": now[0] + 90,
            "confirmation_deadline": float(now[0] + 5.0),
        }

    replies = [frame("candidate", candidate)]
    if outcome == "confirmed":
        replies.append(frame("committed", candidate))
    elif outcome == "candidate_mismatch":
        mismatched = attempt_candidates.AttemptCandidateRef(
            entry.worker_id, 3, entry.instance_id, entry.generation, 1, 1, uuid4()
        )
        replies.append(frame("committed", mismatched))
    else:
        replies.append(OSError("committed reply unavailable"))

    def read_frame(_channel, *, deadline):
        assert deadline == entry.input_cutoff
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            if outcome == "deadline":
                now[0] += 6
            raise reply
        return reply

    read = Mock(side_effect=read_frame)
    send = Mock()
    monkeypatch.setattr(claim, "_read_frame", read)
    monkeypatch.setattr(claim, "_send_frame", send)
    finalize = dict(
        token=entry.token,
        worker_id=entry.worker_id,
        instance_id=entry.instance_id,
        generation=entry.generation,
        credential=entry.credential,
        instance_proof="instance-proof",
    )
    if outcome in {"confirmed", "recovered"}:
        assert slot.finalize(**finalize) == "observed-attempt-proof"
    else:
        with pytest.raises(claim.ClaimUnavailable):
            slot.finalize(**finalize)
    send.assert_called_once_with(
        entry.channel,
        {
            "op": "finalize",
            "instance_proof": "instance-proof",
            "input_cutoff": entry.input_cutoff,
        },
    )
    assert read.call_count == 2
    if outcome in {"candidate_mismatch", "deadline"}:
        authority.observe_attempt_candidate.assert_not_called()
    else:
        authority.observe_attempt_candidate.assert_called_once_with(
            candidate,
            entry.credential,
            "instance-proof",
            action,
            request_deadline=entry.input_cutoff,
        )
    reap.assert_called_once()


@pytest.mark.parametrize("valid_trace", [True, False])
def test_claim_rollback_correlates_http_and_child_decision(monkeypatch, caplog, valid_trace):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dlr.control.api import worker_claim_v4 as api

    app = FastAPI()
    app.include_router(api.router)
    coordinator = claim.ClaimCoordinator()
    app.state.claim_coordinator_v4 = coordinator
    instance = uuid4()
    token = "p" * 43
    slot = coordinator._slots[0]
    slot._worker_id = 42
    entry = Mock(
        token=token,
        worker_id=42,
        instance_id=instance,
        generation=1,
        credential="scoped-credential",
        state="ready",
        deadline=time.monotonic() + 30,
    )
    slot._current = entry
    # Run the real HTTP handler, registry lookup and retained finalize. The
    # private IPC reply stands for a child that has already rolled back.
    monkeypatch.setattr(
        api, "_proved_identity", lambda *_: ("scoped-credential", instance, 1, "scoped-proof")
    )
    monkeypatch.setattr(api, "_clock", time.monotonic)
    monkeypatch.setattr(claim, "_clock", time.monotonic)
    monkeypatch.setattr(api, "_process", lambda *_: Mock())
    monkeypatch.setattr(slot, "_check_envelope", lambda *args, **kwargs: None)
    monkeypatch.setattr(slot, "_expire", lambda *_args: True)
    monkeypatch.setattr(claim, "_send_frame", lambda *_args: None)
    reply = {
        "state": "not_committed",
        "decision": "ACK_NOOP",
        "reason": "stale_generation",
        "execution_id": 12,
        "dispatch_generation": 1,
        "current_dispatch_generation": 2,
        "pg_pid": 345,
        "detail": "sensitive-unrecognized-detail",
    }
    request_id = uuid4().hex if valid_trace else "sensitive-invalid-correlation"
    if not valid_trace:
        reply.update(
            reason="sensitive-unrecognized-reason", decision="sensitive-unrecognized-decision"
        )
    monkeypatch.setattr(claim, "_read_frame", lambda *_args, **_kwargs: reply)

    response = TestClient(app).post(
        "/api/workers/42/v4/claim/finalize",
        headers={
            "X-DLR-Claim-Proposal": token,
            "X-DLR-Claim-Request-Id": request_id,
            "X-DLR-Claim-Confirm-Until-Ns": str(time.time_ns() + 5_000_000_000),
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "worker_claim_unavailable"
    messages = [record.getMessage() for record in caplog.records]
    child, http = (
        next(line for line in messages if marker in line)
        for marker in (
            "Control Claim finalize unavailable",
            "Control Claim finalize HTTP",
        )
    )
    import re

    correlation = re.search(r"\brequest_id=([0-9a-f]{32})\b", http).group(1)
    assert f"request_id={correlation}" in child
    if valid_trace:
        assert correlation == request_id
        assert "decision=ACK_NOOP reason=stale_generation" in http
    else:
        assert "decision=unreported reason=unreported" in http
    assert "path=retained status=503" in http
    assert "execution_id=12 dispatch_generation=1 current_dispatch_generation=2 pg_pid=345" in http
    assert all(
        value not in caplog.text
        for value in (token, "scoped-proof", "scoped-credential", "sensitive-")
    )


def test_claim_frame_reads_share_the_original_deadline(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(claim_child_v4, "_clock", lambda: now[0])
    channel = Mock()
    timeouts = []
    channel.settimeout.side_effect = timeouts.append
    pending = iter(((4.0, struct.pack("!I", 2)), (0.5, b"{"), (1.0, b"}")))

    def recv(size):
        delay, chunk = next(pending)
        assert len(chunk) <= size
        if delay >= timeouts[-1]:
            raise TimeoutError("socket timed out")
        now[0] += delay
        return chunk

    channel.recv.side_effect = recv
    with pytest.raises(TimeoutError, match="socket timed out"):
        claim_child_v4._read_frame(channel, deadline=105.0)
    assert timeouts == [5.0, 1.0, 0.5]


@pytest.mark.parametrize(
    "outcome",
    ["confirmed", "renewal_rollback_unknown", "readback_close_unknown", "close_over_budget"],
)
@pytest.mark.parametrize("route", ["claim", "renew"])
def test_attempt_readback_releases_its_row_lock_before_resuming_renewal(
    test_engine, declaration, monkeypatch, outcome, route
):
    rollback_started, readback_closed = Event(), Event()
    renewals, readbacks = [], []
    renew_control = control.renew_control
    now = lifecycle._cache_clock()
    assert now is not None
    monkeypatch.setattr(lifecycle, "_cache_clock", lambda: now)

    class ObservedSession(Session):
        def rollback(self):
            if renewals and self is renewals[0]:
                rollback_started.set()
                assert readback_closed.wait(4)
                super().rollback()
                if outcome == "renewal_rollback_unknown":
                    raise OSError("renewal rollback unconfirmed")
                return
            super().rollback()

        def close(self):
            nonlocal now
            super().close()
            if readbacks and self is readbacks[0]:
                if outcome == "close_over_budget":
                    now += 1.1
                readback_closed.set()
                if outcome == "readback_close_unknown":
                    raise OSError("readback close unconfirmed")

    def renew(session, *args, **kwargs):
        renewals.append(session)
        return renew_control(session, *args, **kwargs)

    factory = sessionmaker(bind=test_engine, class_=ObservedSession, expire_on_commit=False)
    process = _process(factory, declaration, monkeypatch)
    assert process._cycle()
    monkeypatch.setattr(control, "renew_control", renew)
    monkeypatch.setattr(process, "worker_proof_authority", lambda _: object())
    candidate = attempt_candidates.AttemptCandidateRef(2, 3, uuid4(), 1, 1, 1, uuid4())
    action = AttemptActionBody(attempt_id=3, fencing_token=1, claim_token="x" * 32)

    def fence(session):
        process.assert_live(session)
        session.execute(
            text(
                "SELECT instance_id FROM control_process_instances "
                "WHERE instance_id=:id FOR NO KEY UPDATE"
            ),
            {"id": process.instance_id},
        )
        return Mock()

    monkeypatch.setattr(process, "worker_fence", fence)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            renewal = None

            def issue(session, **kwargs):
                nonlocal renewal
                assert kwargs["expected"] is candidate
                readbacks.append(session)
                if len(readbacks) == 1:
                    renewal = executor.submit(process._cycle)
                    assert rollback_started.wait(3)
                    assert not readback_closed.is_set()
                else:
                    assert readback_closed.is_set() and session is not readbacks[0]
                    process.check_authority()
                return SimpleNamespace(token=f"readback-{len(readbacks)}")

            monkeypatch.setattr(attempt_candidates, "_issue_in_session", issue)
            args = (candidate, "credential", "instance-proof", action)
            now = lifecycle._cache_clock()
            assert now is not None
            deadline = now + 4.0
            stage = Mock(return_value=candidate)
            if route == "renew":
                import json

                from fastapi import HTTPException

                from dlr.control.api import worker_attempt_authority_v4 as api

                monkeypatch.setattr(api, "_process", lambda _: process)
                monkeypatch.setattr(api, "_cache_clock", lambda: now)
                monkeypatch.setattr(
                    api,
                    "_proved_identity",
                    lambda *_: ("credential", candidate.instance_id, 1, "instance-proof"),
                )
                monkeypatch.setattr(api, "_one_header", lambda *_: "attempt-proof")
                monkeypatch.setattr(api, "_anticipate_result", Mock())
                monkeypatch.setattr(attempt_candidates, "stage_attempt_renewal", stage)

            def invoke():
                if route == "claim":
                    return process.observe_attempt_candidate(*args, request_deadline=deadline)
                with Session(test_engine) as route_session:
                    response = api._renew(Mock(), route_session, 2, 3, action)
                return json.loads(response.body)["attempt_proof"]

            try:
                if outcome == "confirmed":
                    assert invoke() == "readback-2"
                    assert len(readbacks) == 2
                else:
                    if route == "renew":
                        with pytest.raises(HTTPException) as caught:
                            invoke()
                        assert caught.value.status_code == 503
                    else:
                        error = (
                            OSError
                            if outcome == "readback_close_unknown"
                            else TokenFenceUnavailable
                        )
                        with pytest.raises(error):
                            invoke()
                    assert len(readbacks) == 1
                if route == "renew":
                    stage.assert_called_once()
            finally:
                assert renewal is not None
                if outcome == "renewal_rollback_unknown":
                    with pytest.raises(OSError, match="renewal rollback unconfirmed"):
                        renewal.result(timeout=4)
                else:
                    assert renewal.result(timeout=4)
    finally:
        process._finish()


@pytest.mark.parametrize(
    ("route", "initial_failure"), [("heartbeat", True), ("ready", True), ("ready", False)]
)
def test_worker_proof_handler_opts_in_only_at_initial_fence(monkeypatch, route, initial_failure):
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock, call

    from fastapi import HTTPException

    from dlr.control.api import worker_instance_v4
    from dlr.control.schemas.worker import REQUIRED_ISOLATION_CAPABILITIES
    from dlr.control.services import worker_capacity

    instance = uuid4()
    process = Mock()
    monkeypatch.setattr(worker_instance_v4, "_process", lambda _: process)
    monkeypatch.setattr(
        worker_instance_v4, "_proved_identity", lambda *_: ("fixture", instance, 1, "proof")
    )

    async def stream():
        flags = {name: True for name in REQUIRED_ISOLATION_CAPABILITIES}
        yield json.dumps({"isolation_capabilities": flags}).encode()

    request = SimpleNamespace(url=SimpleNamespace(query=""), stream=stream)
    session = Mock()
    if initial_failure:
        process.worker_fence.side_effect = TokenFenceUnavailable("unconfirmed")
        with pytest.raises(HTTPException) as failure:
            if route == "heartbeat":
                worker_instance_v4.heartbeat(request, 1, session)
            else:
                asyncio.run(worker_instance_v4.ready(request, 1, session))
        assert failure.value.status_code == 503
        process.worker_fence.assert_called_once_with(session, wait_for_renewal_retry=True)
        session.commit.assert_not_called()
    else:
        session.get.return_value = SimpleNamespace(
            id=1,
            identity_lifecycle="reserved",
            instance_id=instance,
            instance_generation=1,
            v4_storage_profile=None,
            capacity_state="unready",
        )
        monkeypatch.setattr(worker_instance_v4.candidates, "validate_current_proof", Mock())
        monkeypatch.setattr(worker_instance_v4.worker_availability, "current_time", Mock())
        monkeypatch.setattr(
            worker_instance_v4.worker_availability,
            "has_unreconciled_v4_attempt",
            Mock(return_value=False),
        )
        monkeypatch.setattr(worker_capacity, "lock_capacity", Mock(return_value=None))
        transaction = Mock()
        transaction.attach_mock(process.worker_fence, "fence")
        transaction.attach_mock(session.commit, "commit")

        response = asyncio.run(worker_instance_v4.ready(request, 1, session))
        assert response.status_code == 200
        assert transaction.method_calls == [
            call.fence(session, wait_for_renewal_retry=True),
            call.commit(),
            call.fence(session),
        ]
    session.rollback.assert_called_once_with()


@pytest.mark.parametrize("ddl", ["table", "index"])
def test_control_renewal_ddl_timeout_is_not_retried(
    test_engine, session_factory, declaration, monkeypatch, ddl
):
    started = []
    renew_control = control.renew_control

    class ObserveClose(Session):
        def close(self):
            if self in started:
                with pytest.raises(TokenFenceUnavailable):
                    process.check_authority()
            super().close()

    factory = sessionmaker(bind=test_engine, class_=ObserveClose, expire_on_commit=False)
    process = _process(factory, declaration, monkeypatch)
    assert process._cycle()

    def observe_renewal(session, *args, **kwargs):
        started.append(session)
        session.execute(text("SET LOCAL enable_seqscan = off"))
        return renew_control(session, *args, **kwargs)

    monkeypatch.setattr(control, "renew_control", observe_renewal)
    with session_factory.begin() as holder:
        if ddl == "table":
            holder.execute(text("LOCK TABLE control_process_instances IN ACCESS EXCLUSIVE MODE"))
        else:
            index = holder.scalar(
                text(
                    "SELECT indexrelid::regclass::text FROM pg_index "
                    "WHERE indrelid = 'control_process_instances'::regclass AND indisprimary"
                )
            )
            holder.execute(
                text("REINDEX INDEX " + test_engine.dialect.identifier_preparer.quote(index))
            )
        with pytest.raises(control.ControlIdentityUnavailable):
            process._cycle()
        assert len(started) == 1
        with pytest.raises(TokenFenceUnavailable):
            process.check_authority()
    process._finish()


def test_control_renewal_statement_timeout_while_waiting_for_instance_tuple_is_retried(
    test_engine, session_factory, declaration, monkeypatch
):
    renewals = []
    renew_control = control.renew_control

    with session_factory() as holder:

        class RetriedRenewal(Session):
            def rollback(self):
                if len(renewals) == 1:
                    with pytest.raises(TokenFenceUnavailable):
                        process.check_authority()
                    super().rollback()
                    holder.rollback()
                else:
                    super().rollback()

        factory = sessionmaker(bind=test_engine, class_=RetriedRenewal, expire_on_commit=False)
        process = _process(factory, declaration, monkeypatch)
        assert process._cycle()

        def renew(session, *args, **kwargs):
            renewals.append(session)
            if len(renewals) == 1:
                session.execute(text("SET LOCAL lock_timeout = 0"))
                session.execute(text("SET LOCAL statement_timeout = '400ms'"))
            return renew_control(session, *args, **kwargs)

        monkeypatch.setattr(control, "renew_control", renew)
        holder.execute(
            text(
                "SELECT instance_id FROM control_process_instances WHERE instance_id=:id FOR SHARE"
            ),
            {"id": process.instance_id},
        )
        try:
            assert process._cycle()
            assert len(renewals) == 2 and renewals[0] is not renewals[1]
            process.check_authority()
        finally:
            process._finish()


def test_control_process_does_not_restore_local_state_after_late_renew_commit(
    session_factory, declaration, monkeypatch
):
    process = _process(session_factory, declaration, monkeypatch)
    assert process._cycle()
    with session_factory.begin() as session:
        session.execute(
            text(
                "UPDATE control_process_instances "
                "SET lease_until = pg_catalog.clock_timestamp() + interval '1.5 seconds' "
                "WHERE instance_id = :id"
            ),
            {"id": process._instance},
        )
        session.execute(
            text(
                "CREATE FUNCTION dlr129_delay_local_control_commit() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(1.8); RETURN NULL; END $$"
            )
        )
        session.execute(
            text(
                "CREATE CONSTRAINT TRIGGER dlr129_delay_local_control_commit "
                "AFTER UPDATE ON control_process_instances DEFERRABLE INITIALLY DEFERRED "
                "FOR EACH ROW EXECUTE FUNCTION dlr129_delay_local_control_commit()"
            )
        )
    with process._lock:
        process._confirmed_until = lifecycle._cache_clock() + 1.5
    try:
        assert process._cycle() is False
        assert process.status().state == "unknown"
        assert process._cycle() is False
        with session_factory() as session:
            assert session.scalar(
                text(
                    "SELECT lease_until > pg_catalog.clock_timestamp() "
                    "FROM control_process_instances WHERE instance_id = :id"
                ),
                {"id": process._instance},
            )
    finally:
        with session_factory.begin() as session:
            session.execute(
                text("DROP TRIGGER dlr129_delay_local_control_commit ON control_process_instances")
            )
            session.execute(text("DROP FUNCTION dlr129_delay_local_control_commit()"))
        process._finish()


def test_idle_release_does_not_hold_the_slot_lock_while_entering_registry():
    observed = []

    class Coordinator:
        _lock = Lock()

        def _release_idle(self, slot, allocation):
            observed.append(slot._lock.acquire(blocking=False))
            if observed[-1]:
                slot._lock.release()

    slot = claim._ClaimSlot(Coordinator())
    slot._lock = Lock()
    slot._notify_idle()

    assert observed == [True]


def test_recovery_admission_precedes_any_database_read(monkeypatch):
    process = Mock()
    coordinator = claim.ClaimCoordinator()
    monkeypatch.setattr(claim, "_clock", time.monotonic)
    monkeypatch.setattr(coordinator, "_check_resources", Mock(side_effect=claim.ClaimUnavailable))
    with pytest.raises(claim.ClaimUnavailable):
        coordinator.finalize(
            token="a" * 43,
            worker_id=3,
            instance_id=uuid4(),
            generation=1,
            credential="credential",
            instance_proof="proof",
            process=process,
        )
    process._sessions.assert_not_called()


def test_claim_service_imports_do_not_load_web_framework():
    code = """
import sys
from dlr.control.services import adapter, attempt, attempt_lease_candidates_v4
from dlr.control.services import attempt_result_finalize_v4, attempt_result_intent_v4
from dlr.control.services import execution, worker, worker_legacy_window
from dlr.control.services import worker_pool, worker_reservation
assert 'fastapi' not in sys.modules
from fastapi import HTTPException
error = adapter.domain_error(409, 'fixture', 'fixture')
assert type(error) is HTTPException
"""
    env = os.environ | {
        "DLR_RABBITMQ_URL": "amqp://fixture:fixture@127.0.0.1:5672/",
        "DLR_RABBITMQ_MANAGEMENT_URL": "https://127.0.0.1:15672",
        "DLR_RABBITMQ_MANAGEMENT_USER": "management",
        "DLR_RABBITMQ_MANAGEMENT_PASSWORD": "management",
    }
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=20)


def test_ready_child_can_only_be_recycled_for_its_authenticated_delivery(monkeypatch):
    worker_id, instance_id = 3, uuid4()
    process = Mock()
    coordinator = claim.ClaimCoordinator()
    monkeypatch.setattr(claim, "_clock", time.monotonic)
    monkeypatch.setattr(coordinator, "_check_resources", Mock())
    authenticate = Mock()
    monkeypatch.setattr(claim, "validate_current_proof", authenticate)
    slot = coordinator._slots[0]
    slot._worker_id = worker_id
    message = object()
    entry = SimpleNamespace(
        state="ready", message=message, instance_id=instance_id, generation=1, credential="current"
    )
    slot._current = entry

    def expire(value):
        assert value is entry and value.state == "recycling"
        # The racing finalize must see the reservation before the child is reaped.
        with pytest.raises(claim.ClaimUnavailable):
            slot.finalize(token="x" * 43, **identity)
        slot._current = None
        return True

    slot._expire = Mock(side_effect=expire)
    slot.prepare = Mock(return_value="replayed")
    process._sessions.return_value = nullcontext(Mock())
    identity = dict(
        worker_id=worker_id,
        instance_id=instance_id,
        generation=1,
        credential="current",
        instance_proof="proof",
    )
    with pytest.raises(claim.ClaimCapacityBusy):
        coordinator.prepare(process, **identity, message=object(), wire_budget=512)
    with pytest.raises(claim.ClaimCapacityBusy):
        coordinator.prepare(
            process, **(identity | {"credential": "retired"}), message=message, wire_budget=512
        )
    authenticate.assert_not_called()
    authenticate.side_effect = ValueError("invalid proof")
    with pytest.raises(ValueError):
        coordinator.prepare(process, **identity, message=message, wire_budget=512)
    slot._expire.assert_not_called()
    authenticate.side_effect = None
    assert coordinator.prepare(process, **identity, message=message, wire_budget=512) == "replayed"
    slot._expire.assert_called_once_with(entry)
