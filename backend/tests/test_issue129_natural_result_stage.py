"""Observe the real HA renewal, capacity and Stage path against isolated PostgreSQL."""

import json
import logging
import math
import os
import secrets
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI

import test_issue129_attempt_commit_v4 as seed
import test_issue129_committed_readback_http as native
from dlr.common.attempt_lease_proof_wire_v4 import verify_attempt_proof_signature
from dlr.common.config import settings
from dlr.common.lease_proof_wire_v4 import verify_worker_proof_signature
from dlr.common.result_intent_proof_wire_v4 import verify_result_intent_binding
from dlr.common.worker_capacity_report import CapacityObservation, Resources, sign_observation
from dlr.common.worker_protocol_v4 import V4_RESULT_REQUEST_SECONDS
from dlr.control import db
from dlr.control.api import worker_attempt_authority_v4, worker_instance_v4, worker_result_v4
from dlr.control.models import Worker, WorkerEnvironmentClass
from dlr.control.schemas.worker import isolation_capabilities_ready
from dlr.control.services import attempt_result_intent_v4 as intents
from dlr.control.services import claim_coordinator_v4 as pool
from dlr.control.services import worker_capacity
from dlr.control.services.worker_lease_proof_v4 import public_key_bytes
from dlr.worker import claim_http_v4, sandbox
from dlr.worker.attempt_session_v4 import AttemptLeaseSession
from dlr.worker.lease_session_v4 import WorkerLeaseSession, _proof_deadline
from test_issue129_committed_readback_http import (
    _terminal_row,
    native_result_controls,  # noqa: F401
    native_result_test,
)
from test_issue129_identity_reservation_integration import _local_tls_control

log = logging.getLogger(__name__)


def _now():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _wait_until(when):
    time.sleep(max(0, when - _now()))


# Observed Control A response times relative to its start 200, in seconds.
_OFFICIAL = (
    (1.689, "heartbeat"),
    (2.625, "capacity"),
    (4.104, "heartbeat"),
    (4.590, "renew"),
    (5.260, "heartbeat"),
    (6.038, "renew"),
    (6.485, "heartbeat"),
    (7.427, "heartbeat"),
    (8.479, "capacity"),
    (10.109, "renew"),
    (10.828, "heartbeat"),
    (11.580, "capacity"),
    (12.119, "heartbeat"),
    (13.351, "renew"),
    (13.815, "heartbeat"),
    (15.353, "renew"),
)


def _capacity_verifier(sessions, worker_id):
    key = secrets.token_bytes(32)
    with sessions.begin() as session:
        worker = session.get(Worker, worker_id)
        assert worker.isolation_preflight_status == "passed"
        assert isolation_capabilities_ready(worker.isolation_capabilities)
        previous = worker.scheduling_state
        worker.identity_lifecycle = "reserved"
        worker.scheduling_state = "disabled"
        session.add(
            WorkerEnvironmentClass(
                name="stage-probe",
                image_digest="sha256:" + "a" * 64,
                architecture="amd64",
                toolchains={"python": "b" * 64},
                builtin_materials=[],
            )
        )
        session.flush()
        worker_capacity.approve_host_verifier(
            session, worker_id, "stage-probe", public_key_bytes(key)
        )
        worker.scheduling_state = previous

    def sample(identity, instance, generation):
        observation = CapacityObservation(
            worker_identity_id=identity,
            instance_id=instance,
            instance_generation=generation,
            sampled_at=datetime.now(UTC),
            envelope_fingerprint="e" * 64,
            total=Resources(
                cpu_millis=2000, memory_bytes=1 << 30, pids=128, tmp_bytes=1 << 28, slots=1
            ),
            headroom=Resources(
                cpu_millis=250, memory_bytes=1 << 26, pids=8, tmp_bytes=1 << 20, slots=0
            ),
            task_ceiling=Resources(
                cpu_millis=500, memory_bytes=1 << 28, pids=32, tmp_bytes=1 << 25, slots=1
            ),
            task_cpu_cores=0.5,
            nofile=256,
            storage_ready=True,
        )
        return sign_observation(observation, key)

    return sample


@pytest.fixture
def timed_controls(monkeypatch, request):
    # The reused fixture signs the two initial proofs directly. Bound those
    # exact DB observations, not a later timestamp taken after the TLS startup.
    intervals = {}
    for name in ("issue_committed_candidate_proof", "issue_attempt_candidate_proof"):
        issue = getattr(seed, name)

        def timed(*args, _issue=issue, _name=name, **kwargs):
            start = _now()
            value = _issue(*args, **kwargs)
            intervals[_name] = start, _now()
            return value

        monkeypatch.setattr(seed, name, timed)
    setup = native._setup
    signer = None

    def setup_capacity(client, factory, **kwargs):
        nonlocal signer
        values = setup(client, factory, **kwargs)
        signer = _capacity_verifier(factory, values[0]["worker_id"])
        return values

    monkeypatch.setattr(native, "_setup", setup_capacity)
    controls = request.getfixturevalue("native_result_controls")
    assert signer is not None
    return controls, intervals, signer


def _worker(url, ctx, intervals):
    authority = ctx.authority
    instance = verify_worker_proof_signature(ctx.instance_proof, authority.public_key)
    assert instance is not None
    worker = WorkerLeaseSession(
        base_url=url,
        worker_id=ctx.worker_id,
        worker_identity_id=instance.worker_identity_id,
        credential=ctx.credential,
        instance_id=ctx.instance_id,
        verification_key=authority.public_key,
        cluster_id=authority.cluster_id,
        authority_epoch=authority.authority_epoch,
    )
    start, finish = intervals["issue_committed_candidate_proof"]
    worker._state = "active"
    worker._proof, worker._claims = ctx.instance_proof, instance
    worker._nominal_deadline = worker._guard_deadline = _proof_deadline(
        start, instance.nominal_us, instance.observed_us
    )
    worker._observation = (instance.observed_us, start, finish)
    worker._remember_observation_clock(instance.observed_us, start, finish)
    start, finish = intervals["issue_attempt_candidate_proof"]
    attempt = AttemptLeaseSession(
        worker,
        attempt_id=ctx.attempt_id,
        fencing_token=ctx.action.fencing_token,
        claim_token=ctx.action.claim_token,
        initial_proof=ctx.attempt_proof,
        request_started=start,
        request_finished=finish,
    )
    return worker, attempt


def _observe_pool(monkeypatch, coordinator, started):
    def record(event, **fields):
        log.info(
            "natural-stage %s",
            json.dumps(
                {"event": event, "t_ms": round((_now() - started) * 1000), **fields}, sort_keys=True
            ),
        )

    def slot_id(slot):
        return coordinator._slots.index(slot)

    def warm_state(warm):
        if warm is None:
            return None
        with warm.condition:
            child = warm.transport
            return {
                "slot": slot_id(warm.slot),
                "pid": child.process.pid if child else None,
                "ready": child is not None,
                "transferred": warm.transferred,
                "reaped": warm.reaped,
                "ttl_ms": round((warm.idle_until - _now()) * 1000) if warm.idle_until else None,
            }

    def snapshot(event, metadata=None, **fields):
        with coordinator._lock:
            result, claim, demand = (
                coordinator._warm,
                coordinator._claim_warm,
                coordinator._result_demand,
            )
            occupied = [slot._worker_id for slot in coordinator._slots]
        record(
            event,
            result=warm_state(result),
            claim=warm_state(claim),
            owners=occupied,
            matching_demand=pool._matches_result_demand(demand, metadata) if metadata else None,
            **fields,
        )

    spawn = pool._ClaimSlot._spawn_child

    def spawn_observed(slot, *args, **kwargs):
        when = _now()
        ticket, child = spawn(slot, *args, **kwargs)
        record(
            "spawn",
            module=kwargs["module"].rsplit(".", 1)[-1],
            slot=slot_id(slot),
            pid=child.pid,
            started_ms=round((when - started) * 1000),
        )
        return ticket, child

    monkeypatch.setattr(pool._ClaimSlot, "_spawn_child", spawn_observed)

    take = pool._WarmChild.take

    def take_observed(warm, deadline, **kwargs):
        when = _now()
        record("take_begin", kind=warm.kind, **warm_state(warm))
        transport = take(warm, deadline, **kwargs)
        record(
            "take_end",
            kind=warm.kind,
            slot=slot_id(warm.slot),
            duration_ms=round((_now() - when) * 1000),
            pid=transport.process.pid if transport else None,
        )
        return transport

    monkeypatch.setattr(pool._WarmChild, "take", take_observed)

    run = pool._WarmChild.run

    def run_observed(warm, process):
        record("preload_begin", kind=warm.kind, slot=slot_id(warm.slot))
        try:
            return run(warm, process)
        finally:
            record("preload_end", kind=warm.kind, **warm_state(warm))

    monkeypatch.setattr(pool._WarmChild, "run", run_observed)

    retire = pool._WarmChild.retire

    def retire_observed(warm, deadline):
        when = _now()
        record("retire_begin", kind=warm.kind, **warm_state(warm))
        try:
            return retire(warm, deadline)
        finally:
            record(
                "retire_end",
                kind=warm.kind,
                duration_ms=round((_now() - when) * 1000),
                **warm_state(warm),
            )

    monkeypatch.setattr(pool._WarmChild, "retire", retire_observed)

    begin = coordinator.begin_result

    def begin_observed(process, **kwargs):
        metadata = kwargs["metadata"]
        snapshot(
            "begin_result", metadata, worker=metadata["worker_id"], attempt=metadata["attempt_id"]
        )
        result = begin(process, **kwargs)
        snapshot(
            "stage_child",
            metadata,
            pid=result.process.pid,
            slot=slot_id(result.owner),
            path=result.preparation_path,
        )
        return result

    monkeypatch.setattr(coordinator, "begin_result", begin_observed)
    return snapshot


def _stage(sessions, worker, attempt, ctx, fd, size, nonce):
    claims, token, deadline = attempt._live_locked()
    started = _now()
    cutoff = min(deadline, started + V4_RESULT_REQUEST_SECONDS)

    def authorize(send):
        attempt._live_locked()
        worker._require_before(cutoff)
        send()
        return True

    response = claim_http_v4.request_claim(
        url=f"{worker._base_url}/api/workers/{ctx.worker_id}/v4/attempts/{ctx.attempt_id}/result/stage",
        credential=ctx.credential,
        instance=str(ctx.instance_id),
        generation=ctx.generation,
        body="",
        timeout_seconds=cutoff - started,
        _response_limit_bytes=8192,
        _child_address_space_bytes=128 * 1024 * 1024,
        _instance_proof=worker._proof,
        _proof_request=True,
        _collect_request_timing=True,
        _attempt_proof=token,
        _absolute_deadline=cutoff,
        _upload=claim_http_v4._Upload(fd, size, observation_nonce=str(nonce)),
        _upload_authorize=authorize,
    )
    assert (response.state, response.status) == ("response", 200)
    assert response.request_interval_ns
    sent_ns, received_ns = response.request_interval_ns
    sent = math.nextafter(sent_ns / 1e9, -math.inf)
    received = math.nextafter(received_ns / 1e9, math.inf)
    assert started <= sent < received < cutoff
    body = json.loads(response.body)
    intent_id = UUID(body["intent_id"])
    binding = verify_result_intent_binding(
        body["result_proof"],
        public_key=ctx.authority.public_key,
        instance_token=worker._proof,
        attempt_token=token,
        cluster_id=ctx.authority.cluster_id,
        authority_epoch=ctx.authority.authority_epoch,
        worker_id=ctx.worker_id,
        worker_identity_id=claims.worker_identity_id,
        instance_id=ctx.instance_id,
        generation=ctx.generation,
        attempt_id=ctx.attempt_id,
        fencing_token=ctx.action.fencing_token,
        intent_id=intent_id,
        observation_nonce=nonce,
        body_mac=intents._body_mac(ctx, 100_000),
    )
    assert binding is not None
    staged = _terminal_row(sessions, ctx.attempt_id)
    assert staged.intent_id == intent_id and staged.finalization_id is None
    assert staged.attempt_status == "running" and staged.finalization_xid is None
    previous_us, prev_start, prev_finish = worker._observation
    # Log the signed DB timestamps and both real local intervals before invoking
    # the production check, so a clock rejection preserves its exact inputs.
    log.info(
        "natural-stage clock attempt=%s instance_revision=%d attempt_revision=%d "
        "previous_observed_us=%d stage_observed_us=%d heartbeat_start=%.9f "
        "heartbeat_finish=%.9f stage_sent_ns=%d stage_received_ns=%d",
        ctx.attempt_id,
        worker._claims.revision,
        claims.revision,
        previous_us,
        binding.observed_us,
        prev_start,
        prev_finish,
        sent_ns,
        received_ns,
    )
    worker._check_observation_clock(binding.observed_us, sent, received)


@native_result_test
@pytest.mark.parametrize(
    "mode", ["official-cadence", "official-no-last-capacity", "expiring", "fresh"]
)
def test_renew_to_stage(timed_controls, mode, monkeypatch, tmp_path):
    (sessions, a, _, ctx), intervals, sample = timed_controls
    monkeypatch.setattr(settings, "control_ha_slot", "a")
    coordinator = pool.ClaimCoordinator()
    app = FastAPI()
    for api in (worker_instance_v4, worker_attempt_authority_v4, worker_result_v4):
        app.include_router(api.router)
    app.state.claim_coordinator_v4, app.state.control_process_v4 = coordinator, a

    def runtime_session():
        with sessions() as session:
            yield session

    app.dependency_overrides[db.get_session] = runtime_session
    with ExitStack() as stack:
        stack.callback(coordinator.close)
        url = stack.enter_context(_local_tls_control(app, tmp_path, monkeypatch))
        worker, attempt = _worker(url, ctx, intervals)
        body = ctx.action.model_dump_json().encode()
        fd = sandbox._seal_launch(body)
        stack.callback(os.close, fd)
        snapshot = _observe_pool(monkeypatch, coordinator, _now())
        attempt.start()
        start = _now()
        snapshot("start")
        operations = {
            "heartbeat": worker.heartbeat,
            "renew": attempt.renew,
            "capacity": lambda: worker.report_capacity(sample),
        }
        estimates = {"heartbeat": 0.5, "renew": 0.5, "capacity": 0.5}

        def run(operation, target=None):
            if target is not None:
                _wait_until(target - estimates[operation])
            before = _now()
            operations[operation]()
            finished = _now()
            estimates[operation] = finished - before
            snapshot(
                operation,
                elapsed_ms=round((finished - before) * 1000),
                target_error_ms=round((finished - target) * 1000) if target else None,
            )
            return finished

        if mode.startswith("official"):
            for offset, operation in _OFFICIAL:
                renewed = run(operation, start + offset)
        else:
            run("heartbeat")
            if mode == "expiring":
                warm = coordinator._warm
                assert warm is not None
                with warm.condition:
                    assert (
                        warm.condition.wait_for(
                            lambda: warm.transport is not None or warm.finished.is_set(), timeout=10
                        )
                        and warm.transport is not None
                    )
                    expires = warm.idle_until
                _wait_until(expires - 2.8)
            renewed = run("renew")

        old_revision = verify_attempt_proof_signature(ctx.attempt_proof, ctx.authority.public_key)
        assert old_revision is not None
        assert attempt._claims.revision == old_revision.revision + (
            5 if mode.startswith("official") else 1
        )
        with coordinator._lock:
            demand = coordinator._result_demand
        assert pool._matches_result_demand(
            demand,
            {
                "worker_id": ctx.worker_id,
                "attempt_id": ctx.attempt_id,
                "credential": ctx.credential,
                "attempt_proof": attempt._proof,
            },
        )
        run("heartbeat", renewed + 1.72)
        if mode == "official-cadence":
            run("capacity", renewed + 3.03)
        _wait_until(renewed + 3.50)
        snapshot("stage_dispatch", renew_to_dispatch_ms=round((_now() - renewed) * 1000))
        _stage(sessions, worker, attempt, ctx, fd, len(body), uuid4())
        snapshot("signed_stage_accepted")
