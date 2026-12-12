"""A stale-delivery observation cannot create an Attempt, offer, or reservation."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from dlr.control import db
from dlr.control.api import worker_claim_v4 as api
from dlr.control.models import (
    ClaimOperationV4,
    Execution,
    ExecutionAttempt,
    WorkerResourceReservation,
)
from dlr.control.services import (
    claim_operations_v4,
    outbox,
    worker_availability,
    worker_reservation,
)
from test_issue129_pool_routing import pool_setup  # noqa: F401
from test_issue129_worker_reservations import (
    _finish,
    _intent,
    _ordinary,
    _prepare,
    _worker,
    placement,  # noqa: F401
)


def _client(session_factory, process, monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    monkeypatch.setattr(api, "_process", lambda _request: process)

    def session():
        with session_factory() as value:
            yield value

    app.dependency_overrides[db.get_session] = session
    return TestClient(app, base_url="https://control.example")


def _headers(worker):
    _, authority, proof = worker
    return {
        "Authorization": f"Bearer {authority.credential}",
        "X-DLR-Worker-Instance": str(authority.instance_id),
        "X-DLR-Worker-Generation": str(authority.instance_generation),
        "X-DLR-Worker-Lease-Proof": proof.instance_proof,
    }


@pytest.fixture
def delivery(placement, monkeypatch):  # noqa: F811
    # The production BOOTTIME clock is Linux-only. Keep the transaction checks real.
    monkeypatch.setattr(api, "_clock", time.monotonic)
    factory, _, route, _, authority = placement
    worker = _worker(placement)
    with factory.begin() as session:
        execution = _ordinary(session, route, "disposition")
        held = worker_reservation.reserve_execution(session, execution.id)
        assert held is not None
        message = outbox.deserialize_outbox_payload(_intent(session, execution.id).payload_json)
    process = Mock()
    process.worker_proof_authority.return_value = authority
    with _client(factory, process, monkeypatch) as client:
        yield factory, worker, message, held, client, process


def _release(delivery):
    factory, _, message, held, _, _ = delivery
    with factory.begin() as session:
        reservation = session.get(WorkerResourceReservation, held)
        reservation.held_until = worker_availability.current_time(session) - timedelta(seconds=1)
        assert worker_reservation.invalidate_held(session, message.execution_id)


def _post(delivery, message=None, headers=None):
    _, worker, original, _, client, _ = delivery
    return client.post(
        f"/api/workers/{worker[0]}/v4/claim/disposition",
        json=(message or original).model_dump(mode="json"),
        headers=_headers(worker) if headers is None else headers,
    )


def _store(delivery, prepared, *, check_authority=lambda: None):
    factory, worker, message, _, _, _ = delivery
    decision, proposal = prepared
    assert decision.decision == "EXECUTE" and proposal is not None
    with factory() as session:
        now = worker_availability.current_time(session)
        return claim_operations_v4.prepare_operation(
            session,
            worker_id=worker[0],
            instance_id=worker[1].instance_id,
            generation=worker[1].instance_generation,
            message=message,
            proposal_token=uuid4().hex + "a" * 11,
            decision=decision.decision,
            response_wire=decision._wire_bytes,
            proposal=proposal,
            prepare_until=now + timedelta(seconds=25),
            retain_until=now + timedelta(days=1),
            check_authority=check_authority,
        )


def test_released_generation_returns_only_bound_disposition(delivery):
    factory, worker, original, held, _, process = delivery
    fresh = _post(delivery)
    assert (fresh.status_code, fresh.content) == (204, b"")
    _release(delivery)
    for _ in range(2):
        reply = _post(delivery)
        assert reply.status_code == 200, reply.text
        assert reply.json() == {
            "decision": "ACK_NOOP",
            "reason": "stale_generation",
            "execution_id": original.execution_id,
            "message_id": str(original.message_id),
            "dispatch_generation": original.dispatch_generation,
        }
    assert process.worker_fence.return_value.check.call_count == 3
    assert process.check_authority.call_count == 3
    with factory() as session:
        assert session.get(Execution, original.execution_id).attempt_count == 0
        assert session.get(WorkerResourceReservation, held).status == "released"
        assert _intent(session, original.execution_id).status == "superseded"
        assert _intent(session, original.execution_id, 2).status == "awaiting_target"
        for table in (ClaimOperationV4, ExecutionAttempt):
            assert session.scalar(select(func.count()).select_from(table)) == 0
    for change in (
        {"message_id": uuid4()},
        {"dispatch_generation": 2},
        {"adapter_id": original.adapter_id + 1},
        {"language": "go"},
        {"resource_class": "other"},
    ):
        assert _post(delivery, original.model_copy(update=change)).status_code == 204
    for change in (
        {"X-DLR-Worker-Lease-Proof": "invalid"},
        {"Authorization": "Bearer dlrw4_" + "b" * 64},
        {"X-DLR-Worker-Instance": str(uuid4())},
        {"X-DLR-Worker-Generation": "2"},
    ):
        assert _post(delivery, headers={**_headers(worker), **change}).status_code in (401, 409)
    process.check_authority.side_effect = RuntimeError("authority lost")
    assert _post(delivery).status_code == 503


def test_live_prepared_operation_blocks_even_after_placement_advanced(delivery):
    factory, worker, message, _, _, _ = delivery
    prepared = _prepare(factory, worker, message)
    assert _store(delivery, prepared).state == "prepared"
    assert _store(delivery, prepared) is None
    _release(delivery)
    assert _post(delivery).status_code == 204
    with factory() as session:
        assert session.scalar(select(ClaimOperationV4.state)) == "prepared"
        assert session.scalar(select(func.count()).select_from(ExecutionAttempt)) == 0


def test_stale_disposition_requires_exact_stored_route_payload_and_release(delivery):
    from dlr.control.models import Worker
    from dlr.control.services.claim_disposition_v4 import discarded_delivery

    factory, worker, message, reservation, _, _ = delivery
    _release(delivery)
    for change in ("wrong_route", "wrong_wire", "wrong_wire_size", "not_superseded", "still_held"):
        with factory() as session:
            row = _intent(session, message.execution_id)
            held = session.get(WorkerResourceReservation, reservation)
            if change == "wrong_route":
                row.routing_key = "worker.99999"
            elif change == "wrong_wire":
                row.payload_json = dict(row.payload_json, language="go")
            elif change == "wrong_wire_size":
                row.payload_bytes += 1
            elif change == "not_superseded":
                row.status = "published"
            else:
                held.status, held.released_at = "held", None
            session.flush()
            identity = session.get(Worker, worker[0]).identity_id
            assert not discarded_delivery(session, message, worker_id=worker[0], identity=identity)
            session.rollback()
    assert _post(delivery).status_code == 200


def test_previous_instance_proof_cannot_observe_a_newly_stale_delivery(delivery):
    from dlr.control.services.worker_lease_candidates_v4 import stage_renewal_candidate

    factory, worker, _, _, _, _ = delivery
    _release(delivery)
    authority, context = worker[1:]
    with factory.begin() as session:
        stage_renewal_candidate(
            session,
            worker_id=worker[0],
            credential=authority.credential,
            instance_id=authority.instance_id,
            generation=authority.instance_generation,
            token=context.instance_proof,
            authority=context.authority,
        )
    assert _post(delivery).status_code == 409


def test_unsettled_attempt_prevents_disposition_on_same_worker(delivery):
    factory, worker, old, _, _, _ = delivery
    _release(delivery)
    with factory.begin() as session:
        assert worker_reservation.reserve_execution(session, old.execution_id) is not None
        current = outbox.deserialize_outbox_payload(
            _intent(session, old.execution_id, 2).payload_json
        )
    _, proposal = _prepare(factory, worker, current)
    assert proposal is not None
    decision = _finish(factory, worker, current, proposal)
    assert decision.decision == "EXECUTE"
    assert _post(delivery).status_code == 204
    with factory() as session:
        actual = session.get(ExecutionAttempt, decision.attempt_id)
        assert actual.status == "claimed" and actual.cleanup_settled_at is None
        assert session.get(Execution, old.execution_id).attempt_count == 1


def test_new_offer_holds_execution_share_lock_through_commit(delivery):
    factory, worker, message, _, _, _ = delivery
    prepared = _prepare(factory, worker, message)
    at_commit, finish = Event(), Event()
    checks = 0

    def gate():
        nonlocal checks
        checks += 1
        if checks == 2:
            at_commit.set()
            assert finish.wait(10)

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(_store, delivery, prepared, check_authority=gate)
        try:
            assert at_commit.wait(10)
            with factory() as other, pytest.raises(OperationalError) as conflict:
                # A foreign-key KEY SHARE alone would let this lock through.
                other.execute(
                    text("SELECT id FROM executions WHERE id=:id FOR NO KEY UPDATE NOWAIT"),
                    {"id": message.execution_id},
                )
            assert conflict.value.orig.sqlstate == "55P03"
        finally:
            finish.set()
        assert writer.result(timeout=10).state == "prepared"
    _release(delivery)
    assert _post(delivery).status_code == 204


def test_tentative_offer_cannot_be_stored_after_placement_advanced(delivery):
    factory, worker, message, _, _, _ = delivery
    prepared = _prepare(factory, worker, message)
    _release(delivery)
    with pytest.raises(claim_operations_v4.ClaimOperationError, match="no longer current"):
        _store(delivery, prepared)
    assert _post(delivery).status_code == 200
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ClaimOperationV4)) == 0
        assert session.scalar(select(func.count()).select_from(ExecutionAttempt)) == 0


def test_disposition_and_prepare_shapes_do_not_overlap(monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[db.get_session] = lambda: None
    process = Mock(side_effect=AssertionError("unexpected business operation"))
    monkeypatch.setattr(api, "_process", process)
    client = TestClient(app, base_url="https://control.example")
    prefix = "/api/workers/1/v4/claim/"
    headers = {
        "Authorization": "Bearer dlrw4_" + "a" * 64,
        "X-DLR-Worker-Instance": str(uuid4()),
        "X-DLR-Worker-Generation": "1",
        "X-DLR-Worker-Lease-Proof": "synthetic",
    }
    message = dict(
        schema_version=1,
        message_id=str(uuid4()),
        execution_id=1,
        dispatch_generation=1,
        adapter_id=1,
        language="python",
        resource_class="default",
        target_worker_id=1,
    )
    for body, extra in (
        (dict(message, extra=True), {}),
        (dict(message, target_worker_id=2), {}),
        (message, {"X-DLR-Worker-Claim-Wire-Bytes": "65536"}),
        (message, {"X-DLR-Claim-Proposal": "a" * 43}),
    ):
        assert (
            client.post(prefix + "disposition", json=body, headers={**headers, **extra}).status_code
            == 422
        )
    assert client.post(prefix + "prepare", json=message, headers=headers).status_code == 401
    assert (
        client.post(prefix + "disposition?claim_token=x", json=message, headers=headers).status_code
        == 422
    )
    assert client.get(prefix + "disposition", headers=headers).status_code == 405
    process.assert_not_called()
