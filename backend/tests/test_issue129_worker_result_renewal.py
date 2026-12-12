"""Attempt renewal should leave room for result handoff while the task runs."""

import json
import os
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event, Lock, RLock, Thread
from types import MethodType, SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from dlr.common.attempt_lease_proof_wire_v4 import verify_attempt_proof_signature
from dlr.common.lease_proof_wire_v4 import verify_worker_proof_signature
from dlr.control.services.attempt_lease_proof_v4 import (
    AttemptLeaseProofBinding,
    AttemptLeaseProofError,
    issue_attempt_lease_proof,
)
from dlr.control.services.worker_lease_proof_v4 import LeaseProofBinding, issue_observation_proof
from dlr.worker import attempt_session_v4, claim_preparation_v4
from dlr.worker import execution_supervision_v4 as supervision
from dlr.worker.claim_heartbeat_observation_v4 import (
    ClaimHeartbeatObservation,
    current_claim_heartbeat,
)
from dlr.worker.lease_session_v4 import WorkerLeaseError, WorkerLeaseSession, _proof_deadline


@pytest.mark.parametrize("remaining_us", [4_642_273, 5_000_000, 5_000_001])
def test_attempt_proof_preserves_worker_clock_margin(remaining_us):
    origin = datetime(2020, 1, 1, tzinfo=UTC)
    deadline = origin + timedelta(microseconds=remaining_us)
    key = Ed25519PrivateKey.generate()
    cluster, epoch, identity, instance = (uuid4() for _ in range(4))
    binding = AttemptLeaseProofBinding(
        cluster,
        epoch,
        1,
        identity,
        instance,
        1,
        2,
        1,
        1,
        uuid4(),
        deadline,
        deadline,
        deadline,
    )

    if remaining_us <= 5_000_000:
        with pytest.raises(AttemptLeaseProofError):
            issue_attempt_lease_proof(
                key=key.private_bytes_raw(), binding=binding, observed_at=origin
            )
        with pytest.raises(WorkerLeaseError):
            _proof_deadline(0.0, remaining_us, 0)
    else:
        issued = issue_attempt_lease_proof(
            key=key.private_bytes_raw(), binding=binding, observed_at=origin
        )
        assert verify_attempt_proof_signature(issued.token, key.public_key().public_bytes_raw())
        assert _proof_deadline(0.0, remaining_us, 0) > 0


def _signed_launch_attempt(monkeypatch, case, clock):
    origin = datetime(2020, 1, 1, tzinfo=UTC)

    def at(seconds):
        return origin + timedelta(seconds=seconds)

    key = Ed25519PrivateKey.generate()
    private, public = key.private_bytes_raw(), key.public_key().public_bytes_raw()
    cluster, epoch, identity, instance = (uuid4() for _ in range(4))
    initial_bound = {"already_enough": 29.0, "legal_15_second_lease": 19.45}.get(case, 20.0)
    parent_bound = initial_bound if case == "parent_is_limit" else 33.0
    parent = WorkerLeaseSession(
        base_url="https://fixture.invalid",
        worker_id=1,
        worker_identity_id=identity,
        instance_id=instance,
        verification_key=public,
        cluster_id=cluster,
        authority_epoch=epoch,
        credential="dlrw4_" + "a" * 64,
        clock=lambda: clock.now,
    )
    binding = LeaseProofBinding(
        cluster, epoch, 1, identity, instance, 1, 3, uuid4(), at(34.9), at(parent_bound), at(19)
    )
    parent._proof = issue_observation_proof(key=private, binding=binding, observed_at=at(5)).token
    parent._claims = verify_worker_proof_signature(parent._proof, public)
    parent._state = "active"
    parent._nominal_deadline = _proof_deadline(
        4.8, parent._claims.nominal_us, parent._claims.observed_us
    )
    parent._guard_deadline = _proof_deadline(
        4.8, parent._claims.guard_us, parent._claims.observed_us
    )
    first_nominal = 32.0 if case == "one_successor_enough" else initial_bound
    initial_revision = 2 if case == "one_successor_enough" else 1
    bound = AttemptLeaseProofBinding(
        cluster,
        epoch,
        1,
        identity,
        instance,
        1,
        2,
        1,
        initial_revision,
        uuid4(),
        at(first_nominal),
        at(initial_bound),
        at(initial_bound),
    )
    attempt = attempt_session_v4.AttemptLeaseSession.__new__(attempt_session_v4.AttemptLeaseSession)
    attempt._initialize(parent)
    attempt._proof = issue_attempt_lease_proof(
        key=private, binding=bound, observed_at=at(4.45)
    ).token
    attempt._claims = verify_attempt_proof_signature(attempt._proof, public)
    attempt._deadline = _proof_deadline(3.4, attempt._claims.guard_us, attempt._claims.observed_us)
    attempt._claim_token, attempt._start_confirmed = "test", True
    parent._observation = (parent._claims.observed_us, 4.8, 5.2)
    operation = uuid4()
    requests = []

    def post(request, *, timeout, deadline, **kwargs):
        nonlocal bound
        assert request.full_url.endswith("/attempts/2/renew")
        assert request.get_header("X-dlr-worker-attempt-proof") == attempt._proof
        assert clock.now < deadline <= min(attempt._deadline, parent._active_deadline())
        assert timeout <= 5.0
        requests.append(bound.revision)
        clock.now = deadline + 0.01 if case == "late_response" else clock.now + 1.3
        if case in {"force_stop", "force_stop_unverified"}:
            return json.dumps({"stop_requested": True, "operation_id": str(operation)}).encode()
        if case == "cancel_during_renewal":
            # The Control refuses a pending cancellation; the active proof stays bounded.
            clock.now = deadline
            raise WorkerLeaseError("unavailable", status=503)
        observed = clock.now + 5.5 if case == "clock_violation" else clock.now - 0.2
        nominal = (
            min(parent_bound, observed + 15.0) if case == "legal_15_second_lease" else parent_bound
        )
        bound = replace(
            bound,
            revision=bound.revision + 1,
            candidate_id=uuid4(),
            nominal_until=at(nominal),
            guard_until=bound.nominal_until,
            proof_before=min(bound.nominal_until, bound.guard_until),
        )
        proof = issue_attempt_lease_proof(
            key=private, binding=bound, observed_at=at(observed)
        ).token
        return json.dumps({"attempt_proof": proof}).encode()

    monkeypatch.setattr(parent, "_post", post)
    monkeypatch.setattr(parent, "heartbeat", Mock())
    return attempt, operation, requests, initial_revision


def _start_gated_launch(monkeypatch, case, clock, attempt):
    physical_updates, gates = [], []
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: clock.now)
    # Keep the periodic watchdog separate from the deterministic one-shot launch.
    monkeypatch.setattr(supervision.SupervisedExecution, "_renew", lambda self: None)
    collector = Mock()
    collector.finish.return_value = (b"", False, b"", b"")
    monkeypatch.setattr(supervision, "_OutputCollector", lambda *args, **kwargs: collector)
    supervisor = Mock()
    supervisor.prepare_sandbox.return_value = True
    supervisor.collect.return_value = SimpleNamespace(
        state="stopped",
        code="unknown" if case == "force_stop_unverified" else "cgroup_empty_supervisor_reaped",
        exit_code=None,
        stop_reason="execution_cutoff" if case == "original_execution_cutoff" else None,
    )
    timeout = 2 if case in {"execution_is_limit", "original_execution_cutoff"} else 20
    declared_deadline = clock.now + timeout
    physical_cutoff = None

    def spawn(staged, initial, *, execution_deadline):
        nonlocal physical_cutoff
        assert execution_deadline == pytest.approx(declared_deadline)
        physical_cutoff = initial.deadline
        return SimpleNamespace(code="supervisor_started"), supervisor, Mock()

    def renew_physical(renewal, *, send_with_authority):
        nonlocal physical_cutoff
        assert clock.now < physical_cutoff
        assert renewal.deadline <= declared_deadline
        assert send_with_authority(lambda: physical_updates.append(renewal.deadline))
        physical_cutoff = renewal.deadline
        return True

    def release(*, send_with_authority):
        if case == "original_execution_cutoff":
            return False
        assert clock.now < physical_cutoff
        return send_with_authority(lambda: gates.append(attempt._claims.revision))

    supervisor.renew.side_effect = renew_physical
    supervisor.release_sandbox.side_effect = release
    if case == "original_execution_cutoff":

        def gated_timeout():
            clock.now = declared_deadline
            return True

        supervisor.prepare_sandbox.side_effect = gated_timeout
    if case == "go":
        # The later, separate compiled-runtime gate already owns its own renewal.
        supervisor.prepare_go_runtime.return_value = "ready"
        monkeypatch.setattr(
            supervision.SupervisedExecution, "release_go_runtime", lambda self: True
        )
    monkeypatch.setattr(supervision.attempt_supervisor_v4, "start_sandbox_supervisor", spawn)
    staged = claim_preparation_v4.StagedClaim(
        SimpleNamespace(
            attempt=attempt,
            json_input=case != "non_json",
            managed_files=case == "managed_input",
            business_credentials=case == "credential",
            dispatch={
                "language": case if case in {"go", "typescript", "java", "javascript"} else "python"
            },
            execution_deadline=declared_deadline,
            reservation=SimpleNamespace(
                limits=SimpleNamespace(
                    execution_timeout_seconds=timeout,
                    stream_max_bytes=1024,
                )
            ),
        ),
        object(),
        object(),
        -1,
        0,
    )
    stop = Event()
    owner = supervision.start_execution(staged, stop=stop)
    return owner, stop, supervisor, physical_updates, gates


@pytest.mark.parametrize(
    ("case", "exchanges", "released"),
    [
        ("short_predecessor", 2, True),
        ("javascript", 2, True),
        ("one_successor_enough", 1, True),
        ("already_enough", 0, True),
        # The second gate must not restart the two-successor budget.
        ("legal_15_second_lease", 2, True),
        ("parent_is_limit", 2, True),
        ("execution_is_limit", 0, True),
        ("original_execution_cutoff", 0, False),
        ("non_json", 2, True),
        ("java", 2, True),
        ("typescript", 2, True),
        ("go", 2, True),
        ("credential", 2, True),
        ("managed_input", 2, True),
        ("force_stop", 1, False),
        ("force_stop_unverified", 1, False),
        ("cancel_during_renewal", 1, False),
        ("clock_violation", 1, False),
        ("late_response", 1, False),
    ],
)
def test_first_launch_checks_signed_guards_for_every_helper(monkeypatch, case, exchanges, released):
    """Real start, proof checks and gate; substitute the transport and Linux supervisor."""
    clock = SimpleNamespace(now=7.7)
    attempt, operation, requests, initial_revision = _signed_launch_attempt(
        monkeypatch, case, clock
    )
    owner, stop, supervisor, physical_updates, gates = _start_gated_launch(
        monkeypatch, case, clock, attempt
    )
    assert requests == list(range(initial_revision, initial_revision + exchanges))
    assert gates == ([initial_revision + exchanges] if released else [])
    if released:
        assert clock.now < attempt.local_deadline() <= attempt._parent._active_deadline()
        assert all(d <= attempt._parent._active_deadline() for d in physical_updates)
    assert len(physical_updates) == (exchanges if released else 0)
    if exchanges:
        assert attempt._parent.heartbeat.call_count == exchanges
    else:
        attempt._parent.heartbeat.assert_not_called()
    if case == "force_stop":
        assert owner._force_stop_operation == operation and owner._physical_done.is_set()
        assert not stop.is_set()
        supervisor.request_stop.assert_called_once()
    elif case == "original_execution_cutoff":
        assert owner is not None and owner._physical_done.is_set() and not stop.is_set()
        assert owner._observation.stop_reason == "execution_cutoff"
    elif released:
        assert owner is not None and not stop.is_set()
        if case == "legal_15_second_lease":
            assert 0 < attempt.local_deadline() - clock.now < 12
    else:
        assert owner is None and stop.is_set()
        assert attempt._parent._lost.is_set() is (case == "clock_violation")


def test_running_renewal_advances_successor_guards_across_separate_cycles(monkeypatch):
    now = 100.0
    deadline = 107.0
    renewals = []
    physical_deadlines = []
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=None, renew_seconds=15),
    )
    supervisor = Mock()
    collector = SimpleNamespace(take_progress=lambda: "progress")

    def renew_physical(renewal, *, send_with_authority):
        physical_deadlines.append(renewal.deadline)
        assert send_with_authority(lambda: True)
        if renewal.deadline == 130.0:
            owner._done.set()
        return True

    supervisor.renew.side_effect = renew_physical
    owner = supervision.SupervisedExecution(staged, supervisor, None, collector, Event(), 140.0)

    def renew():
        nonlocal deadline
        renewals.append(deadline)
        if len(renewals) == 2:
            deadline = 130.0

    attempt = SimpleNamespace(
        _parent=parent,
        local_deadline=lambda: deadline,
        renew=renew,
        send_with_authority=lambda send, *, deadline: send(),
        progress=Mock(return_value=False),
    )
    staged.prepared.attempt = attempt

    def wait(delay):
        nonlocal now
        now += delay
        return False

    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", wait)

    owner._renew()

    assert renewals == [107.0, 107.0]
    assert physical_deadlines == [107.0, 130.0]
    assert parent.heartbeat.call_count == 2
    assert supervisor.renew.call_count == 2
    assert not owner._stop.is_set()


def test_running_renewal_does_not_repeat_exchanges_within_one_cycle():
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    attempt = SimpleNamespace(
        _parent=parent,
        local_deadline=lambda: 107.0,
        renew=Mock(),
    )
    owner = supervision.SupervisedExecution.__new__(supervision.SupervisedExecution)
    owner._stop = Event()
    owner._physical_done = Event()
    owner._execution_deadline = 140.0
    owner._supervisor = Mock()
    owner._supervisor.renew.return_value = True

    assert owner._renew_supervisor(attempt) == 107.0

    parent.heartbeat.assert_called_once_with(stop=owner._stop)
    attempt.renew.assert_called_once_with()
    owner._supervisor.renew.assert_called_once()


def test_running_renewal_refreshes_instance_before_attempt():
    calls = []
    attempt = SimpleNamespace(
        _parent=SimpleNamespace(
            heartbeat=lambda **_: calls.append("instance"), renewal_guard=nullcontext
        ),
        renew=lambda: calls.append("attempt"),
        local_deadline=lambda: 120.0,
    )
    owner = supervision.SupervisedExecution.__new__(supervision.SupervisedExecution)
    owner._stop = Event()
    owner._physical_done = Event()
    owner._physical_done.set()
    owner._execution_deadline = 130.0
    owner._supervisor = Mock()

    assert owner._renew_supervisor(attempt) is None
    assert calls == ["instance", "attempt"]
    owner._supervisor.renew.assert_not_called()


def test_running_renewal_does_not_interleave_another_instance_heartbeat():
    parent_lock = Lock()
    first_entered = Event()
    release_first = Event()
    background_acquired = Event()
    calls = []

    def heartbeat(**_):
        with parent.renewal_guard(), parent_lock:
            calls.append("instance")
            if len(calls) == 1:
                first_entered.set()
                assert release_first.wait(2.0)
            else:
                background_acquired.set()

    def renew():
        calls.append("attempt")
        assert not background_acquired.wait(0.1)

    parent = SimpleNamespace(
        heartbeat=heartbeat,
        _renewal_lock=RLock(),
    )
    parent.renewal_guard = MethodType(WorkerLeaseSession.renewal_guard, parent)
    attempt = SimpleNamespace(_parent=parent, renew=renew, local_deadline=lambda: 120.0)
    owner = supervision.SupervisedExecution.__new__(supervision.SupervisedExecution)
    owner._stop = Event()
    owner._physical_done = Event()
    owner._physical_done.set()
    owner._execution_deadline = 130.0
    owner._supervisor = Mock()
    errors = []

    def run_renewal():
        try:
            owner._renew_supervisor(attempt)
        except BaseException as error:
            errors.append(error)

    renewal = Thread(target=run_renewal)
    renewal.start()
    assert first_entered.wait(2.0)
    background = Thread(target=heartbeat)
    background.start()
    release_first.set()
    renewal.join(2.0)
    background.join(2.0)
    assert not renewal.is_alive() and not background.is_alive()
    assert not errors
    assert calls == ["instance", "attempt", "instance"]


def test_renewal_guard_serializes_owners_and_releases_after_failure():
    session = WorkerLeaseSession.__new__(WorkerLeaseSession)
    session._renewal_lock = RLock()
    entered = Event()
    release = Event()
    acquired = Event()
    errors = []

    def first():
        try:
            with session.renewal_guard():
                entered.set()
                assert release.wait(2.0)
                raise RuntimeError
        except RuntimeError as error:
            errors.append(error)

    def second():
        with session.renewal_guard():
            acquired.set()

    owner = Thread(target=first)
    waiting = Thread(target=second)
    owner.start()
    assert entered.wait(2.0)
    waiting.start()
    assert not acquired.wait(0.1)
    release.set()
    owner.join(2.0)
    waiting.join(2.0)
    assert not owner.is_alive() and not waiting.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    assert acquired.is_set()


def test_background_heartbeat_reserves_guard_before_acquiring_state_lock():
    session = WorkerLeaseSession.__new__(WorkerLeaseSession)
    session._pid = os.getpid()
    session._renewal_lock = RLock()
    session._die = Mock()
    state_lock_entered = Event()
    release_state_lock = Event()
    paired_attempted = Event()
    paired_entered = Event()
    stop = Event()
    stop.set()

    class PausingStateLock:
        def __enter__(self):
            state_lock_entered.set()
            assert release_state_lock.wait(2)

        def __exit__(self, *_):
            pass

    session._lock = PausingStateLock()

    def background():
        with pytest.raises(WorkerLeaseError):
            session.heartbeat(stop=stop)

    def paired():
        paired_attempted.set()
        with session.renewal_guard():
            paired_entered.set()

    heartbeat_thread = Thread(target=background)
    paired_thread = Thread(target=paired)
    heartbeat_thread.start()
    assert state_lock_entered.wait(2)
    paired_thread.start()
    try:
        assert paired_attempted.wait(2)
        assert not paired_entered.wait(0.1)
    finally:
        release_state_lock.set()
        heartbeat_thread.join(2)
        paired_thread.join(2)
    assert not heartbeat_thread.is_alive() and not paired_thread.is_alive()
    assert paired_entered.is_set()


def test_running_renewal_does_not_use_stale_attempt_after_instance_failure():
    attempt = SimpleNamespace(
        _parent=SimpleNamespace(
            heartbeat=Mock(side_effect=WorkerLeaseError("unavailable", status=503)),
            renewal_guard=nullcontext,
        ),
        renew=Mock(),
    )
    owner = supervision.SupervisedExecution.__new__(supervision.SupervisedExecution)
    owner._stop = Event()

    with pytest.raises(WorkerLeaseError):
        owner._renew_supervisor(attempt)
    attempt.renew.assert_not_called()


@pytest.mark.parametrize(
    (
        "remaining",
        "preparation_only",
        "stops_while_waiting",
        "deadline_extension",
        "expected_offsets",
    ),
    [
        (13.0, False, False, 0.0, (1.0,)),
        (13.0, False, False, 0.0, (1.0, 2.0)),
        (13.0, False, False, 8.0, (1.0, 6.0)),
        (8.0, False, False, 0.0, (1.0,)),
        (20.0, False, False, 0.0, (5.0,)),
        (25.0, False, False, 30.0, (5.0,)),
        (2.5, False, False, 0.0, (0.5,)),
        (13.0, True, False, 0.0, (11.0,)),
        (13.0, False, True, 30.0, (1.0,)),
        (20.0, False, True, 30.0, (5.0,)),
    ],
)
def test_result_budget_advances_only_live_task_renewals(
    monkeypatch,
    remaining,
    preparation_only,
    stops_while_waiting,
    deadline_extension,
    expected_offsets,
):
    now = 100.0
    deadline = now + remaining
    renewals = []
    attempt = SimpleNamespace(
        _parent=SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext),
        local_deadline=lambda: deadline,
        renew=Mock(),
    )
    staged = SimpleNamespace(
        preparation_only=preparation_only,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    owner = supervision.SupervisedExecution(staged, None, None, None, Event(), deadline)

    def wait(delay):
        nonlocal now
        now += delay
        if stops_while_waiting:
            owner._physical_done.set()
        return False

    def renew(session, **_):
        nonlocal deadline
        assert session is attempt
        renewals.append(now)
        deadline += deadline_extension
        if len(renewals) == len(expected_offsets):
            owner._done.set()

    attempt.renew.side_effect = lambda: renew(attempt)
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", wait)
    monkeypatch.setattr(owner, "_renew_supervisor", renew)

    owner._renew()

    assert renewals == pytest.approx([100.0 + offset for offset in expected_offsets])
    assert not owner._stop.is_set()


@pytest.mark.parametrize(("remaining", "cancelled"), [(2.5, False), (2.5001, True)])
def test_result_budget_checks_progress_only_beyond_the_cancel_margin(
    monkeypatch, remaining, cancelled
):
    now = 100.0
    deadline = now + 13.0
    progress_calls = []
    attempt = SimpleNamespace(
        local_deadline=lambda: deadline,
        progress=lambda chunk: progress_calls.append(chunk) or cancelled,
    )
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    supervisor = SimpleNamespace(request_stop=Mock())
    owner = supervision.SupervisedExecution(
        staged,
        supervisor,
        None,
        SimpleNamespace(take_progress=lambda: "progress"),
        Event(),
        deadline,
    )

    def wait(delay):
        nonlocal now
        now += delay
        return False

    def renew(session, **_):
        assert session is attempt
        owner._done.set()
        return now + remaining

    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", wait)
    monkeypatch.setattr(owner, "_renew_supervisor", renew)

    owner._renew()

    assert progress_calls == (["progress"] if cancelled else [])
    assert owner._watchdog_failed.is_set() is cancelled
    assert owner._stop.is_set() is cancelled
    assert supervisor.request_stop.call_count == int(cancelled)


def test_physical_done_waits_for_the_result_start_margin_before_renewing_both_proofs(
    monkeypatch,
):
    now = 100.0
    deadline = 130.0
    renewals = []
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    owner = supervision.SupervisedExecution(staged, Mock(), None, None, Event(), deadline)
    owner._physical_done.set()

    def wait(delay):
        nonlocal now
        now += delay
        return False

    def renew():
        nonlocal deadline
        parent.heartbeat.assert_called_once_with(stop=owner._stop)
        renewals.append(now)
        deadline = now + 30.0
        owner._done.set()

    attempt.renew = Mock(side_effect=renew)
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", wait)

    owner._renew()

    assert renewals == [106.0]
    assert not owner._stop.is_set()


def test_physical_done_inside_the_result_start_margin_renews_before_build(monkeypatch):
    now = 100.0
    deadline = 120.0
    renewals = []
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    owner = supervision.SupervisedExecution(staged, Mock(), None, None, Event(), deadline)
    owner._physical_done.set()

    def renew():
        nonlocal deadline
        renewals.append(now)
        deadline = now + 30.0
        owner._done.set()

    attempt.renew = Mock(side_effect=renew)
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", lambda _delay: False)

    owner._renew()

    assert renewals == [100.0]
    assert not owner._stop.is_set()


def test_stop_watchdog_renews_inside_the_result_start_margin(monkeypatch):
    now = 100.0
    deadline = 120.0
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    streams = SimpleNamespace(close=Mock())
    owner = supervision.SupervisedExecution(staged, Mock(), streams, None, Event(), deadline)
    owner._physical_done.set()
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    monkeypatch.setattr(owner._watchdog, "is_alive", Mock(return_value=False))

    def renew():
        nonlocal deadline
        deadline = now + 30.0

    attempt.renew = Mock(side_effect=renew)

    assert owner.stop_watchdog()
    parent.heartbeat.assert_called_once_with(stop=owner._stop)
    attempt.renew.assert_called_once_with()
    streams.close.assert_called_once_with()


def test_physical_done_below_the_result_margin_renews_instance_before_attempt(monkeypatch):
    now = 100.0
    deadline = 107.0
    calls = []
    parent = SimpleNamespace(
        heartbeat=Mock(side_effect=lambda **_: calls.append("instance")),
        renewal_guard=nullcontext,
    )
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    owner = supervision.SupervisedExecution(staged, Mock(), None, None, Event(), deadline)
    owner._physical_done.set()

    def renew():
        nonlocal deadline
        calls.append("attempt")
        deadline = now + 30.0
        owner._done.set()

    def wait(delay):
        nonlocal now
        now += delay
        return False

    attempt.renew = Mock(side_effect=renew)
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", wait)

    owner._renew()

    assert calls == ["instance", "attempt"]
    parent.heartbeat.assert_called_once_with(stop=owner._stop)
    assert not owner._stop.is_set()


def test_stop_watchdog_refreshes_result_authority_before_submitting(monkeypatch):
    now = 100.0
    deadline = 107.0
    calls = []
    parent = SimpleNamespace(
        heartbeat=Mock(side_effect=lambda **_: calls.append("instance")),
        renewal_guard=nullcontext,
    )
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    streams = SimpleNamespace(close=Mock())
    owner = supervision.SupervisedExecution(staged, Mock(), streams, None, Event(), deadline)
    owner._physical_done.set()
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    monkeypatch.setattr(owner._watchdog, "is_alive", Mock(return_value=False))

    def renew():
        nonlocal deadline
        calls.append("attempt")
        deadline = now + 30.0

    attempt.renew = Mock(side_effect=renew)

    assert owner.stop_watchdog()
    assert calls == ["instance", "attempt"]
    parent.heartbeat.assert_called_once_with(stop=owner._stop)
    assert owner._done.is_set()
    streams.close.assert_called_once_with()


def test_stop_watchdog_renews_until_the_attempt_guard_has_result_margin(monkeypatch):
    now = 100.0
    deadline = 107.0
    calls = []
    parent = SimpleNamespace(
        heartbeat=Mock(side_effect=lambda **_: calls.append("instance")),
        renewal_guard=nullcontext,
    )
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    streams = SimpleNamespace(close=Mock())
    owner = supervision.SupervisedExecution(staged, Mock(), streams, None, Event(), deadline)
    owner._physical_done.set()
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    monkeypatch.setattr(owner._watchdog, "is_alive", Mock(return_value=False))

    def renew():
        nonlocal deadline
        calls.append("attempt")
        deadline = now + (12.0 if calls.count("attempt") == 1 else 30.0)

    attempt.renew = Mock(side_effect=renew)

    assert owner.stop_watchdog()
    assert calls == ["instance", "attempt", "instance", "attempt"]
    assert not owner._stop.is_set()
    streams.close.assert_called_once_with()


def test_stop_watchdog_accepts_a_live_short_attempt_after_refresh(monkeypatch):
    now = 100.0
    deadline = 107.0
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline, renew=Mock())
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    streams = SimpleNamespace(close=Mock())
    owner = supervision.SupervisedExecution(staged, Mock(), streams, None, Event(), deadline)
    owner._physical_done.set()
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    monkeypatch.setattr(owner._watchdog, "is_alive", Mock(return_value=False))

    assert owner.stop_watchdog()
    assert not owner._stop.is_set()
    assert not owner._watchdog_failed.is_set()
    streams.close.assert_called_once_with()


@pytest.mark.parametrize(
    "phase",
    [
        "handoff_live",
        "instance_heartbeat",
        "after_instance_heartbeat",
        "attempt_renewal",
        "after_attempt_renewal",
        "handoff_final_live",
    ],
)
def test_result_handoff_reports_the_failing_authority_phase(monkeypatch, caplog, phase):
    now = 100.0
    deadline = 107.0
    error = WorkerLeaseError("private diagnostic detail")
    deadlines = {
        "handoff_live": [error],
        "instance_heartbeat": [deadline],
        "after_instance_heartbeat": [deadline, error],
        "attempt_renewal": [deadline, deadline],
        "after_attempt_renewal": [deadline, deadline, error],
        # A 15 s sample is inside the 24 s renewal threshold. Reach the
        # final check only after returning a genuinely sufficient margin.
        "handoff_final_live": [deadline, now + 25.0, error],
    }
    parent = SimpleNamespace(
        heartbeat=Mock(side_effect=error if phase == "instance_heartbeat" else None),
        renewal_guard=nullcontext,
    )
    attempt = SimpleNamespace(
        _parent=parent,
        local_deadline=Mock(side_effect=deadlines[phase]),
        renew=Mock(side_effect=error if phase == "attempt_renewal" else None),
    )
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    streams = SimpleNamespace(close=Mock())
    owner = supervision.SupervisedExecution(staged, Mock(), streams, None, Event(), deadline)
    owner._physical_done.set()
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    monkeypatch.setattr(owner._watchdog, "is_alive", Mock(return_value=False))

    assert not owner.stop_watchdog()
    if phase == "instance_heartbeat":
        parent.heartbeat.assert_called_once_with(stop=owner._stop)
        attempt.renew.assert_not_called()
    assert caplog.messages == [
        f"fixed Worker result authority unavailable: phase={phase} error=WorkerLeaseError"
    ]
    assert owner._stop.is_set()
    assert owner._watchdog_failed.is_set()
    streams.close.assert_called_once_with()


def test_stop_watchdog_skips_attempt_renewal_when_instance_refresh_is_enough(monkeypatch):
    now = 100.0
    deadline = 107.0
    parent = SimpleNamespace(heartbeat=Mock(), renewal_guard=nullcontext)
    attempt = SimpleNamespace(_parent=parent, local_deadline=lambda: deadline, renew=Mock())
    staged = SimpleNamespace(
        preparation_only=False,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    streams = SimpleNamespace(close=Mock())
    owner = supervision.SupervisedExecution(staged, Mock(), streams, None, Event(), deadline)
    owner._physical_done.set()

    def heartbeat(**_):
        nonlocal deadline
        deadline = now + 30.0

    parent.heartbeat.side_effect = heartbeat
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    monkeypatch.setattr(owner._watchdog, "is_alive", Mock(return_value=False))

    assert owner.stop_watchdog()
    parent.heartbeat.assert_called_once_with(stop=owner._stop)
    attempt.renew.assert_not_called()
    assert not owner._stop.is_set()
    streams.close.assert_called_once_with()


def _renewal_fixture(monkeypatch, first_error):
    old = SimpleNamespace(
        cluster_id=uuid4(),
        authority_epoch=uuid4(),
        worker_id=1,
        worker_identity_id=uuid4(),
        instance_id=uuid4(),
        generation=1,
        attempt_id=2,
        fencing_token=3,
        revision=1,
        candidate_id=uuid4(),
        nominal_us=1_000,
        guard_us=900,
        proof_before_us=800,
        observed_us=1,
    )
    successor = SimpleNamespace(
        **{
            **vars(old),
            "revision": 2,
            "candidate_id": uuid4(),
            "nominal_us": 2_000,
            "guard_us": old.nominal_us,
            "observed_us": 2,
        }
    )
    parent = SimpleNamespace(
        renewal_guard=nullcontext,
        _same_process=lambda: True,
        _lock=Lock(),
        _lost=Event(),
        _claims=SimpleNamespace(
            nominal_us=2**62,
            guard_us=2**62,
            observed_us=1,
        ),
        _active_deadline=Mock(return_value=130.0),
        _require_before=Mock(return_value=100.0),
        _now=Mock(return_value=100.0),
        _check_observation_clock=Mock(),
        _body=Mock(return_value={"attempt_proof": "successor"}),
        _verification_key=b"k" * 32,
        _observation=None,
    )
    attempt = attempt_session_v4.AttemptLeaseSession.__new__(attempt_session_v4.AttemptLeaseSession)
    attempt._initialize(parent)
    attempt._claims, attempt._proof, attempt._deadline = old, "old", 130.0
    monkeypatch.setattr(attempt_session_v4, "_proof_deadline", lambda *args: 140.0)
    monkeypatch.setattr(
        attempt_session_v4,
        "verify_attempt_proof_signature",
        lambda *_: successor,
    )
    request = Mock(side_effect=[first_error, (b"{}", 100.0, 101.0)])
    monkeypatch.setattr(attempt, "_request_locked", request)
    monkeypatch.setattr(attempt._lost, "wait", Mock(return_value=False))
    return attempt, parent, request


@pytest.mark.parametrize(
    "first_error",
    [WorkerLeaseError("unavailable", status=503), WorkerLeaseError("unavailable", unknown=True)],
)
def test_attempt_renewal_retries_one_recoverable_outcome(monkeypatch, first_error):
    attempt, parent, request = _renewal_fixture(monkeypatch, first_error)

    attempt.renew()

    assert request.call_count == 2
    assert attempt._proof == "successor"
    assert attempt._claims.revision == 2
    assert attempt._deadline == 140.0
    assert not attempt._lost.is_set()
    parent._check_observation_clock.assert_called_once_with(2, 100.0, 101.0)


def test_attempt_renewal_recovers_from_consecutive_transient_failures(monkeypatch):
    error = WorkerLeaseError("unavailable", status=503)
    attempt, parent, request = _renewal_fixture(monkeypatch, error)
    request.side_effect = [error, error, (b"{}", 100.0, 101.0)]

    attempt.renew()

    assert request.call_count == 3
    assert attempt._proof == "successor"
    parent._check_observation_clock.assert_called_once_with(2, 100.0, 101.0)


def test_attempt_renewal_stops_retrying_at_the_original_deadline(monkeypatch):
    error = WorkerLeaseError("unavailable", status=503)
    attempt, parent, request = _renewal_fixture(monkeypatch, error)
    request.side_effect = error
    parent._now.side_effect = [100.0, 131.0]

    with pytest.raises(attempt_session_v4.AttemptLeaseError):
        attempt.renew()

    assert request.call_count == 2
    assert attempt._lost.is_set()


@pytest.mark.parametrize("status", [400, None])
def test_attempt_renewal_does_not_retry_permanent_failures(monkeypatch, status):
    error = WorkerLeaseError("unavailable", status=status, unknown=status is None)
    attempt, parent, request = _renewal_fixture(monkeypatch, error)
    if status is None:
        parent._lost.set()

    with pytest.raises(attempt_session_v4.AttemptLeaseError):
        attempt.renew()

    request.assert_called_once_with("renew", cutoff=130.0)
    assert attempt._lost.is_set()


def _heartbeat_fixture(monkeypatch, first_error):
    old = SimpleNamespace(
        cluster_id=uuid4(),
        authority_epoch=uuid4(),
        worker_id=1,
        worker_identity_id=uuid4(),
        instance_id=uuid4(),
        generation=1,
        revision=1,
        candidate_id=uuid4(),
        nominal_us=1_000,
        guard_us=900,
        proof_before_us=800,
        observed_us=1,
    )
    successor = SimpleNamespace(
        **{
            **vars(old),
            "revision": 2,
            "candidate_id": uuid4(),
            "nominal_us": 2_000,
            "guard_us": old.nominal_us,
            "proof_before_us": 900,
            "observed_us": 2,
        }
    )
    session = WorkerLeaseSession.__new__(WorkerLeaseSession)
    session._pid = os.getpid()
    session._lock = Lock()
    session._renewal_lock = RLock()
    session._lost = Event()
    session._state = "active"
    session._claims = old
    session._proof = "old"
    session._nominal_deadline = 130.0
    session._guard_deadline = 130.0
    session._observation = (1, 99.8, 100.0)
    session._last_claim_heartbeat_start = None
    session._timeout = 5.0
    session._verification_key = b"k" * 32
    session._cluster_id = old.cluster_id
    session._authority_epoch = old.authority_epoch
    session._worker_id = old.worker_id
    session._identity_id = old.worker_identity_id
    session._instance_id = old.instance_id
    session._last_clock = None
    session._clock = lambda: 100.0
    session._clock_samples = {}
    session._clock_sample_latest = None
    session._trust_source = None
    monkeypatch.setattr(
        "dlr.worker.lease_session_v4.verify_worker_proof_signature",
        lambda *_: successor,
    )
    monkeypatch.setattr("dlr.worker.lease_session_v4._proof_deadline", lambda *args: 140.0)
    monkeypatch.setattr("dlr.worker.lease_session_v4.local_lease_deadline", lambda _: 140.0)
    monkeypatch.setattr(session, "_check_observation_clock", Mock())
    monkeypatch.setattr(
        session,
        "_request",
        Mock(side_effect=[first_error, b'{"instance_proof":"new"}']),
    )
    monkeypatch.setattr(session._lost, "wait", Mock(return_value=False))
    return session, successor


@pytest.mark.parametrize(
    "first_error",
    [WorkerLeaseError("unavailable", status=503), WorkerLeaseError("unavailable", unknown=True)],
)
def test_heartbeat_retries_one_recoverable_outcome(monkeypatch, first_error):
    session, successor = _heartbeat_fixture(monkeypatch, first_error)

    session.heartbeat()

    assert session._proof == "new"
    assert session._claims is successor
    assert session._request.call_count == 2


@pytest.mark.parametrize(
    ("nominal", "predecessor", "signed_guard", "earliest"),
    [
        (122, 125, 126, ("nominal",)),
        (126, 122, 125, ("predecessor",)),
        (125, 126, 122, ("signed_guard",)),
        (122, 122, 122, ("nominal", "predecessor", "signed_guard")),
    ],
)
def test_claim_heartbeat_diagnostics_use_the_actual_installed_bounds(
    monkeypatch, nominal, predecessor, signed_guard, earliest
):
    session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._nominal_deadline = predecessor
    session._guard_deadline = 119.0  # A real Claim requests renewal only on insufficient margin.
    session._request.side_effect = [b'{"instance_proof":"new"}']
    monkeypatch.setattr(
        "dlr.worker.lease_session_v4._proof_deadline",
        lambda _start, until, _observed: nominal if until == successor.nominal_us else signed_guard,
    )
    trace = claim_preparation_v4._ClaimMarginObservation()
    claim_preparation_v4._refresh_claim_margin(session, Event(), trace)
    assert current_claim_heartbeat.get() is None
    (sample,) = trace.heartbeat_observations
    assert sample.earliest == earliest
    assert sample.cutoff_ms == tuple((t - 100) * 1000 for t in (nominal, predecessor, signed_guard))
    assert sample.transport_calls == 0 and sample.transport_ms == []
    assert session._active_deadline() == min(nominal, predecessor, signed_guard)
    assert session._claims is successor and len(trace.heartbeat_calls_ms) == 1


def test_claim_heartbeat_phases_use_real_lock_boundaries_and_verified_revision(monkeypatch):
    from dlr.worker import claim_heartbeat_observation_v4 as timing

    session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._guard_deadline = 115.0
    session._request.side_effect = [b'{"instance_proof":"new"}']
    # Inject only diagnostics, never the different local authority clock.
    stamps = iter((0, 100, 400, 407, 1920, 1973, 1983))
    states = []

    def sample():
        states.append((session._renewal_lock._is_owned(), session._lock.locked(), session._proof))
        return next(stamps) * 1_000_000

    monkeypatch.setattr(timing, "_boottime_ns", sample)
    monkeypatch.setattr("dlr.worker.lease_session_v4._boottime_ns", sample)
    trace = claim_preparation_v4._ClaimMarginObservation()
    claim_preparation_v4._refresh_claim_margin(session, Event(), trace)
    assert states == [
        (False, False, "old"),
        (True, False, "old"),
        (True, True, "old"),
        (True, True, "old"),
        (True, True, "old"),
        (True, True, "new"),
        (False, False, "new"),
    ]
    assert trace.heartbeat_observations[0].log_fields()["exchanges"] == [
        {
            "prior_revision": 1,
            "installed_revision": 2,
            "candidate_age_us": successor.observed_us - (successor.nominal_us - 30_000_000),
            "phase_ms": [100, 300, 7, 1513, 53, 10],
        }
    ]


def test_claim_heartbeat_sampling_failure_and_invalid_successor(monkeypatch):
    from dlr.worker import claim_heartbeat_observation_v4 as timing

    class NoClock:
        CLOCK_BOOTTIME = 7

        @staticmethod
        def clock_gettime_ns(clock):
            raise OSError("diagnostic clock unavailable")

    monkeypatch.setattr(timing, "time", NoClock)
    for revision in (2, 55):
        session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
        session._guard_deadline = 115.0
        successor.revision = revision
        session._request.side_effect = [b'{"instance_proof":"new"}']
        trace = claim_preparation_v4._ClaimMarginObservation()
        if revision == 2:
            claim_preparation_v4._refresh_claim_margin(session, Event(), trace)
            assert session._claims is successor
        else:
            with pytest.raises(WorkerLeaseError):
                claim_preparation_v4._refresh_claim_margin(session, Event(), trace)
            assert session._lost.is_set()
        (info,) = trace.heartbeat_observations[0].log_fields()["exchanges"]
        assert info["phase_ms"] == [None] * 6
        assert info["prior_revision"] == 1
        assert info["installed_revision"] == (2 if revision == 2 else None)
        assert (info["candidate_age_us"] is None) == (revision != 2)


def test_ordinary_and_coupled_heartbeat_do_not_sample_claim_clock(monkeypatch):
    from dlr.worker import claim_heartbeat_observation_v4 as timing

    session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._request.side_effect = [b'{"instance_proof":"new"}']
    unexpected = Mock(side_effect=AssertionError("unscoped heartbeat sampled"))
    monkeypatch.setattr(timing, "_boottime_ns", unexpected)
    monkeypatch.setattr("dlr.worker.lease_session_v4._boottime_ns", unexpected)
    with session.renewal_guard():
        session.heartbeat()
    assert session._claims is successor
    unexpected.assert_not_called()


def test_claim_heartbeat_preserves_only_last_three_actual_lock_entries(monkeypatch):
    session, _ = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._guard_deadline = 115.0
    session._request.side_effect = [WorkerLeaseError("busy", status=503)] * 3 + [
        b'{"instance_proof":"new"}'
    ]
    trace = claim_preparation_v4._ClaimMarginObservation()
    claim_preparation_v4._refresh_claim_margin(session, Event(), trace)
    entries = trace.heartbeat_observations[0].log_fields()["exchanges"]
    assert session._request.call_count == 4 and len(entries) == 3
    assert [e["prior_revision"] for e in entries] == [1, 1, 1]
    assert [e["installed_revision"] for e in entries] == [None, None, 2]


def test_claim_heartbeat_child_intervals_are_bounded_and_optional():
    sample = ClaimHeartbeatObservation()
    for _ in range(4):
        sample.start_transport()
        sample.observe_transport(10, 10_125_000_000, 11_625_000_000, 11.75)
    sample.finish_call(12.0)
    assert sample.post_reap_ms == 250
    assert set(sample.log_fields()) == {
        "exchanges",
        "transport_calls",
        "transport_ms",
        "post_reap_ms",
        "cutoff_ms",
        "earliest",
    }
    sample.start_transport()
    sample.observe_transport(10, 9_000_000_000, 11_000_000_000, 12)
    assert sample.transport_calls == 5
    assert sample.transport_ms == [(125, 1500, 125), (125, 1500, 125), None]


def test_claim_heartbeat_diagnostics_do_not_reopen_an_expired_retry(monkeypatch):
    error = WorkerLeaseError("unavailable", status=503)
    session, _ = _heartbeat_fixture(monkeypatch, error)
    session._guard_deadline = 115.0
    session._request.side_effect = error
    session._clock = Mock(side_effect=[100.0, 100.0, 100.0, 131.0])
    trace = claim_preparation_v4._ClaimMarginObservation()
    with pytest.raises(WorkerLeaseError):
        claim_preparation_v4._refresh_claim_margin(session, Event(), trace)
    assert session._lost.is_set() and session._request.call_count == 2
    assert current_claim_heartbeat.get() is None
    assert len(trace.heartbeat_calls_ms) == 1 and trace.heartbeat_observations[0].cutoff_ms is None


def test_heartbeat_recovers_from_consecutive_transient_failures(monkeypatch):
    error = WorkerLeaseError("unavailable", status=503)
    session, successor = _heartbeat_fixture(monkeypatch, error)
    session._request.side_effect = [error, error, b'{"instance_proof":"new"}']

    session.heartbeat()

    assert session._request.call_count == 3
    assert session._proof == "new"
    assert session._claims is successor


def test_heartbeat_stops_retrying_at_the_original_deadline(monkeypatch):
    error = WorkerLeaseError("unavailable", status=503)
    session, _successor = _heartbeat_fixture(monkeypatch, error)
    session._request.side_effect = error
    session._clock = Mock(side_effect=[100.0, 100.0, 100.0, 131.0])

    with pytest.raises(WorkerLeaseError):
        session.heartbeat()

    assert session._request.call_count == 2
    assert session._lost.is_set()


@pytest.mark.parametrize("status", [400, None])
def test_heartbeat_does_not_retry_permanent_failures(monkeypatch, status):
    error = WorkerLeaseError("unavailable", status=status, unknown=status is None)
    session, _successor = _heartbeat_fixture(monkeypatch, error)
    if status is None:
        session._lost.set()

    with pytest.raises(WorkerLeaseError):
        session.heartbeat()

    if status is None:
        session._request.assert_not_called()
    else:
        session._request.assert_called_once_with(
            "heartbeat",
            proof="old",
            expected=200,
            deadline=130.0,
            payload=None,
            _cancellation_events=(),
        )
    assert session._lost.is_set()


def _finalize_claim(lease, stop):
    return claim_preparation_v4._finalize_attempt(
        lease,
        stop=stop,
        proposal="proposal",
        attempt_id=1,
        fencing_token=2,
        claim_token="claim",
    )


def _margin_lease(read_deadline, heartbeat):
    renewal = RLock()
    lease = SimpleNamespace(
        _same_process=lambda: True, _lock=Lock(), renewal_guard=lambda: renewal, heartbeat=heartbeat
    )

    def checked(deadline):
        now = claim_preparation_v4.claim_http_v4._clock()
        if now >= deadline:
            raise WorkerLeaseError("expired")
        return now

    def read_current():
        lease.deadline = read_deadline()
        checked(lease.deadline)
        return lease.deadline

    lease._verified_deadline_locked = read_current
    lease._active_deadline = lambda: lease.deadline
    lease._require_before = checked
    return lease


def _margin(lease, stop, trace=None, reserve=lambda: True):
    trace = trace or claim_preparation_v4._ClaimMarginObservation()
    return claim_preparation_v4._locked_claim_authority(lease, stop, trace, reserve)


@pytest.mark.parametrize(
    "scenario",
    [
        "fresh",
        "suspend",
        "too_old",
        "before_baseline",
        "insufficient_budget",
        "slow_local_check",
        "scheduler_unavailable",
        "scheduler_reversed",
        "credential_rotation",
        "retried_claim",
        "ordinary_or_coupled",
        "stopped",
        "expired",
    ],
)
def test_due_tick_uses_only_the_current_complete_claim_once(monkeypatch, scenario):
    from dlr.worker import runtime_credential_v4

    session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._credential_record_id = 1
    session._credential = "dlrw4_" + "a" * 64
    boot, scheduler = [100.0], [1000.0]
    session._clock = lambda: boot[0]
    monkeypatch.setattr("dlr.worker.lease_session_v4.monotonic", lambda: scheduler[0])
    session._guard_deadline = 115.0
    replies = [b'{"instance_proof":"new"}']
    if scenario == "retried_claim":
        replies.insert(0, WorkerLeaseError("unconfirmed", unknown=True))
    session._request.side_effect = replies
    session.heartbeat(_claim_minimum_remaining=None if scenario == "ordinary_or_coupled" else 20.0)
    assert session._claims is successor
    exchanges = session._request.call_count
    previous_due = 1001.0
    scheduler[0] += 2
    boot[0] += 2
    if scenario == "suspend":
        boot[0] += 1  # The lease's BOOTTIME advanced further than the scheduler.
    elif scenario == "too_old":
        boot[0] += 3  # Equality at the original five seconds requires a real request.
    elif scenario == "before_baseline":
        previous_due = 1005.0
        scheduler[0] = previous_due
    elif scenario == "insufficient_budget":
        session._guard_deadline = boot[0] + 10
    elif scenario == "scheduler_unavailable":
        monkeypatch.setattr("dlr.worker.lease_session_v4.monotonic", Mock(side_effect=OSError))
    elif scenario == "scheduler_reversed":
        monkeypatch.setattr(
            "dlr.worker.lease_session_v4.monotonic", Mock(side_effect=[1002.0, 1001.0])
        )
    elif scenario == "slow_local_check":
        original_check = session._require_before

        def checked(deadline):
            scheduler[0] = 1005.0
            return original_check(deadline)

        monkeypatch.setattr(session, "_require_before", checked)
    elif scenario == "credential_rotation":
        replacement = runtime_credential_v4.RuntimeCredential(
            worker_id=session._worker_id,
            worker_identity_id=session._identity_id,
            credential_record_id=2,
            secret="dlrw4_" + "b" * 64,
        )
        session.replace_runtime_credential(replacement)
    elif scenario == "expired":
        boot[0] = session._active_deadline()
    stop = Event()
    if scenario == "stopped":
        stop.set()
    tick = (previous_due, 5.0)
    session._request.side_effect = WorkerLeaseError("rejected", status=403)
    if scenario in {"fresh", "suspend"}:
        cutoff = session._active_deadline()
        assert session.heartbeat(stop=stop, _scheduled_tick=tick) == (
            1004.0 if scenario == "suspend" else 1005.0
        )
        assert session._claims is successor and session._active_deadline() == cutoff
        assert session._request.call_count == exchanges
    # All refusals, and re-use of a consumed tick, run the original exchange
    # unless the original stop/expiry guard already prohibits even that.
    with pytest.raises(WorkerLeaseError):
        session.heartbeat(stop=stop, _scheduled_tick=tick)
    assert session._request.call_count == exchanges + (scenario not in {"stopped", "expired"})
    assert session._lost.is_set()


def test_an_uncertain_intervening_heartbeat_clears_the_claim_credit(monkeypatch):
    session, _ = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    ticks = [400.0]
    monkeypatch.setattr("dlr.worker.lease_session_v4.monotonic", lambda: ticks[0])
    session._guard_deadline = 115.0
    session._request.side_effect = [b'{"instance_proof":"new"}']
    session.heartbeat(_claim_minimum_remaining=20.0)
    ticks[0] = 402.0

    def before_retry(*_):
        session._request.side_effect = WorkerLeaseError("closed", status=403)
        with pytest.raises(WorkerLeaseError):
            session.heartbeat(_scheduled_tick=(401.0, 5.0))
        return False

    session._lost.wait.side_effect = before_retry
    session._request.side_effect = WorkerLeaseError("unconfirmed", unknown=True)
    with pytest.raises(WorkerLeaseError):
        session.heartbeat()
    assert session._lost.is_set() and session._request.call_count == 3


def test_due_tick_waits_for_the_claim_exchange_and_reuses_its_successor(monkeypatch):
    from contextlib import contextmanager
    from threading import current_thread

    session, _ = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._guard_deadline = 115.0
    scheduler = [400.0]
    monkeypatch.setattr("dlr.worker.lease_session_v4.monotonic", lambda: scheduler[0])
    entered, waiting, finish = Event(), Event(), Event()
    results = []
    original_guard = session.renewal_guard

    @contextmanager
    def monitored():
        if current_thread() is periodic:
            waiting.set()
        with original_guard():
            yield

    def request(*args, **kwargs):
        entered.set()
        assert finish.wait(2)
        return b'{"instance_proof":"new"}'

    session.renewal_guard = monitored
    session._request.side_effect = request
    claimant = Thread(target=lambda: session.heartbeat(_claim_minimum_remaining=20.0))
    periodic = Thread(target=lambda: results.append(session.heartbeat(_scheduled_tick=(401, 5))))
    claimant.start()
    try:
        assert entered.wait(2)
        scheduler[0] = 402.0
        periodic.start()
        assert waiting.wait(2) and not results
    finally:
        finish.set()
        claimant.join(2)
        if periodic.ident is not None:
            periodic.join(2)
    assert not claimant.is_alive() and not periodic.is_alive()
    assert results == [405.0] and session._request.call_count == 1


def test_competing_claim_renewal_reuses_qualifying_successor_before_network(monkeypatch):
    session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._request.side_effect = [b'{"instance_proof":"new"}']
    session._guard_deadline = 115.0
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", session._clock)
    original_refresh = claim_preparation_v4._refresh_claim_margin
    exchanges = []

    def competing(lease, stop, trace):
        # Represents a queued normal heartbeat winning the renewal lock after
        # Claim released its insufficient proof. Its successor now has 30 s.
        assert not lease._lock.locked()
        lease.heartbeat(stop=stop)
        original_refresh(lease, stop, trace)
        exchanges.append(lease._request.call_count)

    monkeypatch.setattr(claim_preparation_v4, "_refresh_claim_margin", competing)
    with _margin(session, Event()) as authority:
        assert authority == (130.0, 100.0) and session._claims is successor
    assert exchanges == [1]


def test_claim_handoff_waits_for_both_legs_of_held_attempt_renewal(monkeypatch):
    from contextlib import contextmanager
    from threading import current_thread

    session, successor = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    session._request.side_effect = [b'{"instance_proof":"new"}']
    session._guard_deadline = 115.0
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", session._clock)
    waiting = Event()
    timeline = []
    original_guard = session.renewal_guard

    @contextmanager
    def monitored():
        if current_thread() is claimant:
            waiting.set()
        with original_guard():
            yield

    def claim():
        with _margin(session, Event()) as role:
            timeline.append(("claimed", role, session._claims is successor))

    claimant = Thread(target=claim)
    session.renewal_guard = monitored
    with original_guard():
        session.heartbeat()
        claimant.start()
        assert waiting.wait(1)
        assert not timeline and not session._lock.locked()
        # This is the Attempt leg; it can acquire the instance lock inside the
        # already-held renewal_guard even though a Claim is ready and waiting.
        with session._lock:
            timeline.append("attempt")
    claimant.join(1)
    assert not claimant.is_alive()
    assert timeline == ["attempt", ("claimed", (130.0, 100.0), True)]
    assert session._request.call_count == 1


def test_claim_margin_refreshes_an_expiring_instance_before_child_spawn(monkeypatch):
    stop = Event()
    calls = []
    now = [100.0]
    remaining = iter([18.0, 18.0, 14.0, 25.0])
    durations = iter([0.125, 0.25, 0.5])

    def heartbeat(**_kwargs):
        calls.append("heartbeat")
        now[0] += next(durations)

    lease = _margin_lease(lambda: now[0] + next(remaining), Mock(side_effect=heartbeat))
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: now[0])
    trace = claim_preparation_v4._ClaimMarginObservation()

    with _margin(lease, stop, trace) as authority:
        assert authority is not None

    assert calls == ["heartbeat", "heartbeat", "heartbeat"]
    assert trace.heartbeat_calls_ms == [125, 250, 500]
    lease.heartbeat.assert_called_with(stop=stop, _claim_minimum_remaining=20.0)


@pytest.mark.parametrize(
    ("first", "second"),
    [(15.370, 18.545), (15.921, 16.305), (15.562, 18.940), (20.0, 20.0)],
)
def test_short_successor_borrows_only_unused_prepare_time(monkeypatch, first, second):
    # Two g10 deliveries, g9 and the exact full-budget boundary.
    now = [100.0]
    deadlines = iter([114.0, 100 + first, 100 + second])
    lease = _margin_lease(lambda: next(deadlines), Mock())
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: now[0])

    def reserve():
        now[0] += 0.25
        return True

    with _margin(lease, Event(), reserve=reserve) as authority:
        assert authority == (100 + second, 100.25)
        deadline, start = authority
        cutoff = claim_preparation_v4._prepare_cutoff(deadline, start, 5.0)
        assert cutoff == deadline - 15.0
        assert 0 < cutoff - start < 5.0
    assert lease.heartbeat.call_count == 2


def test_prepare_cutoff_keeps_the_shorter_request_and_rejects_no_window():
    cutoff = claim_preparation_v4._prepare_cutoff
    assert cutoff(125.0, 100.0, 5.0) == 105.0
    assert cutoff(118.0, 100.0, 1.0) == 101.0
    with pytest.raises(WorkerLeaseError):
        cutoff(115.0, 100.0, 5.0)


def test_claim_margin_reuses_an_instance_with_sufficient_local_margin(monkeypatch):
    lease = _margin_lease(lambda: 125.0, Mock())
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: 100.0)

    with _margin(lease, Event()) as authority:
        assert authority is not None

    lease.heartbeat.assert_not_called()


@pytest.mark.parametrize(
    ("outcome", "expected_heartbeats"),
    [("fresh", 2), ("exhausted", 3), ("stop", 1), ("lost", 1), ("late", 2)],
)
def test_claim_margin_uses_remaining_heartbeats_after_receive_reservation(
    monkeypatch, outcome, expected_heartbeats
):
    now = [100.0]
    deadline = [115.0]
    stop, lost = Event(), Event()
    trace = claim_preparation_v4._ClaimMarginObservation()

    def active_deadline():
        if lost.is_set():
            raise WorkerLeaseError("instance lost")
        if outcome == "late" and trace.heartbeat_returns == 2:
            now[0] = deadline[0] + 0.001  # Scheduling resumed after the renewed lease expired.
        return deadline[0]

    def heartbeat(*, stop, _claim_minimum_remaining):
        assert not stop.is_set()
        assert lease._lock.acquire(timeout=0.1), "heartbeat called under the proof lock"
        try:
            if trace.heartbeat_attempts == 1:
                deadline[0] = now[0] + 20.603
                lease._proof = "outer"
            else:
                if trace.heartbeat_attempts == 2:
                    assert trace.locked_remaining_ms == 19_917 and trace.deadline_changed is False
                deadline[0] = now[0] + (15 if outcome == "exhausted" else 25)
                lease._proof = "fresh"
        finally:
            lease._lock.release()

    lease = _margin_lease(active_deadline, heartbeat)
    lease._active_deadline = active_deadline
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: now[0])
    charges = []

    def reserve():
        assert trace.heartbeat_returns == 1 and trace.last_remaining_ms == 20_603
        assert lease._lock.locked()
        charges.append(True)
        now[0] += 0.686
        if outcome == "stop":
            stop.set()
        if outcome == "lost":
            lost.set()
        return True

    authority = _margin(lease, stop, trace, reserve)
    if outcome == "fresh":
        with authority as valid_until:
            assert (
                valid_until == (deadline[0], now[0])
                and lease._lock.locked()
                and lease._proof == "fresh"
            )
    else:
        with pytest.raises(WorkerLeaseError), authority:
            pytest.fail("short, stopped, lost or expired proof reached the prepare exchange")
    assert trace.heartbeat_attempts == trace.heartbeat_returns == expected_heartbeats
    assert charges == [True] and not lease._lock.locked()


def test_claim_margin_rejects_an_instance_that_still_lacks_margin(monkeypatch):
    # A full or shortened exchange must leave the entire post-Prepare budget.
    remaining = iter([113.0, 120.0, 115.0, 115.0])
    lease = _margin_lease(lambda: next(remaining), Mock())
    trace = claim_preparation_v4._ClaimMarginObservation()
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: 100.0)

    with pytest.raises(WorkerLeaseError), _margin(lease, Event(), trace):
        pytest.fail("short authority")

    assert lease.heartbeat.call_count == trace.heartbeat_attempts == trace.heartbeat_returns == 3
    assert trace.step == "margin_after_heartbeats"
    assert (trace.first_remaining_ms, trace.last_remaining_ms) == (13_000, 15_000)


@pytest.mark.parametrize("step", ["local_deadline", "heartbeat", "stopped"])
def test_claim_margin_observes_pre_renewal_failure(monkeypatch, step):
    error = WorkerLeaseError("unavailable")
    stop = Event()
    if step == "stopped":
        stop.set()
    lease = _margin_lease(
        Mock(return_value=113.0, side_effect=error if step == "local_deadline" else None),
        Mock(side_effect=error),
    )
    trace = claim_preparation_v4._ClaimMarginObservation()
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: 100.0)

    with pytest.raises(WorkerLeaseError), _margin(lease, stop, trace):
        pytest.fail("unavailable authority")

    assert trace.step == step
    assert trace.heartbeat_attempts == lease.heartbeat.call_count == int(step == "heartbeat")
    assert trace.heartbeat_returns == 0
    assert trace.heartbeat_calls_ms == ([0] if step == "heartbeat" else [])
    assert trace.last_remaining_ms == (None if step == "local_deadline" else 13_000)


def test_claim_finalize_does_not_renew_the_instance_after_child_spawn(monkeypatch):
    lease = SimpleNamespace(local_deadline=lambda: 113.0, heartbeat=Mock())
    finalize = Mock(return_value="attempt")
    monkeypatch.setattr(claim_preparation_v4.AttemptLeaseSession, "finalize_prepared", finalize)
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", lambda: 100.0)

    assert _finalize_claim(lease, Event()) == "attempt"
    lease.heartbeat.assert_not_called()
    finalize.assert_called_once()


def test_claim_finalize_reuses_proposal_across_consecutive_transient_failures(monkeypatch, caplog):
    error = WorkerLeaseError("unavailable", status=503)
    parent, _successor = _heartbeat_fixture(monkeypatch, error)
    parent._base_url = "https://control"
    parent._credential = "credential"
    parent._timeout = 5.0
    db_us = 1_800_000_000_000_000
    parent._observation = (db_us, 99.0, 99.5)
    monkeypatch.setattr("time.time_ns", lambda: db_us * 1_000 + 1_500_000_000)
    parent._post = Mock(side_effect=[error, error, b'{"attempt_proof":"attempt-proof"}'])
    parent._body = Mock(return_value={"attempt_proof": "attempt-proof"})
    monkeypatch.setattr(
        attempt_session_v4.AttemptLeaseSession,
        "_bind_locked",
        lambda *_args: None,
    )

    attempt = attempt_session_v4.AttemptLeaseSession.finalize_prepared(
        parent,
        proposal="p" * 43,
        attempt_id=2,
        fencing_token=3,
        claim_token="claim",
    )

    assert isinstance(attempt, attempt_session_v4.AttemptLeaseSession)
    assert parent._post.call_count == 3
    assert all(
        call.args[0].headers["X-dlr-claim-proposal"] == "p" * 43
        for call in parent._post.call_args_list
    )
    confirmation_headers = {
        call.args[0].headers["X-dlr-claim-confirm-until-ns"] for call in parent._post.call_args_list
    }
    assert confirmation_headers == {str(db_us * 1_000 + 5_500_000_000)}
    request_ids = [
        call.args[0].headers["X-dlr-claim-request-id"] for call in parent._post.call_args_list
    ]
    assert len(set(request_ids)) == 3
    for index, request_id in enumerate(request_ids):
        assert UUID(hex=request_id).version == 4
        status = 503 if index < 2 else 200
        assert (
            f"worker_id=1 attempt_id=2 try={index + 1} request_id={request_id} status={status}"
            in caplog.text
        )
    assert "p" * 43 not in caplog.text
    assert all(
        call.kwargs["deadline"] <= parent._post.call_args_list[0].kwargs["deadline"]
        for call in parent._post.call_args_list
    )


@pytest.mark.parametrize("when", ["backoff", "response"])
def test_stopping_worker_cannot_resume_claim_finalize(monkeypatch, when):
    parent, _ = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    parent._base_url = "https://control"
    parent._credential = "credential"
    parent._timeout = 5.0
    stop = Event()
    stop.wait = Mock(side_effect=lambda _delay: stop.set() or True)

    def post(_request, **_kwargs):
        if when == "backoff" and parent._post.call_count == 1:
            raise WorkerLeaseError("temporary", status=503)
        if when == "response":
            stop.set()
        return b'{"attempt_proof":"proof"}'

    parent._post = Mock(side_effect=post)
    bind = Mock()
    monkeypatch.setattr(attempt_session_v4.AttemptLeaseSession, "_bind_locked", bind)
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", parent._clock)
    with pytest.raises(attempt_session_v4.AttemptLeaseError):
        claim_preparation_v4._finalize_attempt(
            parent, stop=stop, proposal="p" * 43, attempt_id=2, fencing_token=3, claim_token="claim"
        )

    parent._post.assert_called_once()
    assert stop in parent._post.call_args.kwargs["_cancellation_events"]
    bind.assert_not_called()
    assert parent.is_usable()


def test_closed_supervisor_gate_does_not_invalidate_attempt_proof(monkeypatch):
    attempt, _parent, _request = _renewal_fixture(monkeypatch, WorkerLeaseError("unused"))
    attempt._start_confirmed = True

    def closed_gate():
        raise OSError("supervisor exited")

    assert attempt.send_with_authority(closed_gate) is False
    assert not attempt._lost.is_set()
    assert attempt._proof == "old"
    assert attempt.is_usable()


def test_competing_heartbeat_during_backoff_uses_the_confirmed_successor(monkeypatch):
    first = WorkerLeaseError("unavailable", status=503)
    session, successor = _heartbeat_fixture(monkeypatch, first)
    session._lost.wait.side_effect = lambda _delay: session.heartbeat() or False

    session.heartbeat()

    assert session._request.call_count == 2
    assert session._claims is successor
    assert session.is_usable()


def test_expired_claim_after_concurrent_parent_renewal_keeps_worker_live(monkeypatch):
    first = WorkerLeaseError("unavailable", status=503)
    parent, _ = _heartbeat_fixture(monkeypatch, first)
    parent._base_url = "https://control"
    parent._credential = "credential"
    parent._timeout = 5.0
    parent._nominal_deadline = 135.0
    parent._post = Mock(side_effect=first)
    parent._request.side_effect = [b'{"instance_proof":"new"}']
    now = [100.0]
    parent._clock = lambda: now[0]
    original = attempt_session_v4.AttemptLeaseSession._initialize

    def initialize(attempt, lease):
        original(attempt, lease)

        def wait(_delay):
            parent.heartbeat()
            now[0] = 131.0
            return False

        attempt._lost.wait = wait

    monkeypatch.setattr(attempt_session_v4.AttemptLeaseSession, "_initialize", initialize)
    with pytest.raises(attempt_session_v4.AttemptLeaseError):
        attempt_session_v4.AttemptLeaseSession.finalize_prepared(
            parent, proposal="p" * 43, attempt_id=2, fencing_token=3, claim_token="claim"
        )

    parent._post.assert_called_once()
    assert parent.is_usable()
    assert parent._credential == "credential"


def test_concurrent_attempt_renewal_reuses_the_same_confirmed_successor(monkeypatch):
    attempt, parent, request = _renewal_fixture(monkeypatch, WorkerLeaseError("503", status=503))
    attempt._lost.wait.side_effect = lambda _delay: attempt.renew() or False

    attempt.renew()

    assert request.call_count == 2
    assert attempt._claims.revision == 2
    assert attempt.is_usable()
    assert not parent._lost.is_set()


@pytest.mark.parametrize("second_call_fits", [True, False])
def test_managed_input_cutoff_starts_at_first_finalize_after_pre_spawn_heartbeat(
    monkeypatch, second_call_fits
):
    parent, _ = _heartbeat_fixture(monkeypatch, WorkerLeaseError("unused"))
    now = [100.0]
    parent._clock = lambda: now[0]
    parent._base_url = "https://control"
    parent._credential = "credential"
    parent._timeout = 5.0
    parent._nominal_deadline = parent._guard_deadline = 115.0

    def pre_renew(**_kwargs):
        now[0] += 6.0
        parent._nominal_deadline = parent._guard_deadline = 140.0

    parent.heartbeat = pre_renew
    deadlines = []

    def post(_request, **kwargs):
        deadlines.append(kwargs["deadline"])
        if len(deadlines) == 1:
            now[0] = 108.0 if second_call_fits else 111.0
            raise WorkerLeaseError("unavailable", status=503)
        return b'{"attempt_proof":"initial"}'

    parent._post = post
    monkeypatch.setattr(claim_preparation_v4.claim_http_v4, "_clock", parent._clock)
    monkeypatch.setattr(attempt_session_v4.AttemptLeaseSession, "_bind_locked", lambda *_args: None)

    def finalize():
        return claim_preparation_v4._finalize_attempt(
            parent,
            stop=Event(),
            proposal="a" * 43,
            attempt_id=1,
            fencing_token=1,
            claim_token="claim",
            managed_files=True,
            claim_deadline=115.0,
        )

    with _margin(parent, Event()) as authority:
        assert authority is not None
    if second_call_fits:
        attempt = finalize()
        assert len(deadlines) == 2
        assert deadlines[0] == deadlines[1] == attempt._input_deadline
    else:
        with pytest.raises(attempt_session_v4.AttemptLeaseError):
            finalize()
        assert len(deadlines) == 1
    assert 110.99 < deadlines[0] < 111.0
    assert parent.is_usable()


@pytest.mark.parametrize("late_order", [True, False])
def test_force_stop_is_checkpointed_before_short_result_authority(monkeypatch, late_order):
    from dlr.worker import recovery_checkpoint_v4

    attempt, parent, request = _renewal_fixture(monkeypatch, WorkerLeaseError("unused"))
    attempt._start_confirmed = True
    operation = uuid4()
    parent._body = WorkerLeaseSession._body
    parent.heartbeat = Mock()
    request.side_effect = [
        (b'{"stop_requested":true,"operation_id":"' + str(operation).encode() + b'"}', 100.0, 100.2)
    ]
    attempt._deadline = 107.0
    supervisor = Mock()
    supervisor.collect.return_value = SimpleNamespace(
        state="observed", code="cgroup_empty_supervisor_reaped", exit_code=0, stop_reason=None
    )
    collector = Mock()
    collector.finish.return_value = (b"", False, b"", b"")
    staged = SimpleNamespace(
        prepared=SimpleNamespace(attempt=attempt), cgroup=Mock(), workspace=Mock()
    )
    owner = supervision.SupervisedExecution(
        staged,
        supervisor,
        Mock(),
        collector,
        Event(),
        107.0,
    )
    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: 100.0)
    monkeypatch.setattr(owner._watchdog, "join", Mock())
    if not late_order:
        owner._request_force_stop(operation)
        # The ticket may expire after the task was stopped.
        attempt.local_deadline = Mock(side_effect=attempt_session_v4.AttemptLeaseError("expired"))
    checkpoint = Mock(side_effect=KeyboardInterrupt())
    monkeypatch.setattr(recovery_checkpoint_v4, "persist_force_stopped", checkpoint)

    with pytest.raises(KeyboardInterrupt):
        owner.build_result()

    checkpoint.assert_called_once_with(owner)
    assert owner._force_stop_operation == operation
    assert owner._physical_done.is_set() and owner._force_stopping.is_set()
    assert owner._observation.code == "cgroup_empty_supervisor_reaped"
    assert owner._done.is_set() and not owner._watchdog.is_alive()
    staged.cgroup._budget._mark_claim_receive_accounting_unknown.assert_called_once_with()
    assert owner._stop.is_set()
    assert request.call_count == int(late_order)
