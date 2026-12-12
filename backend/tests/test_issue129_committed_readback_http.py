"""Target native Stage and committed-result readback using isolated PostgreSQL."""

import json
import logging
import os
import secrets
import sys
import time
from contextlib import ExitStack
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from dlr.common.attempt_lease_proof_wire_v4 import verify_attempt_proof_signature
from dlr.common.config import settings
from dlr.common.result_intent_proof_wire_v4 import verify_result_intent_binding
from dlr.common.result_receipt_proof_v4 import verify_result_receipt
from dlr.common.worker_protocol_v4 import V4_LEASE_CLOCK_MARGIN_NS, V4_RESULT_REQUEST_SECONDS
from dlr.control.api import worker_result_v4
from dlr.control.control_identity_init_v4 import initialize
from dlr.control.schemas.reliable_runtime import AttemptResultBody
from dlr.control.services import attempt_result_finalize_v4 as finalizer
from dlr.control.services import attempt_result_intent_v4 as intents
from dlr.control.services.claim_coordinator_v4 import ClaimCoordinator
from dlr.control.services.control_declaration_v4 import read_declaration
from dlr.control.services.control_process_v4 import ControlProcess
from dlr.worker import claim_http_v4, sandbox
from test_issue129_attempt_commit_v4 import _setup
from test_issue129_identity_reservation_integration import _grant_runtime_tables, _local_tls_control

log = logging.getLogger(__name__)
# Equal request budget for both arms, taken from the first real B retry.
REQUEST_US = 4_587_000


def _terminal_row(factory, attempt_id):
    with factory() as session:
        return session.execute(
            text("""
                SELECT r.intent_id, r.finalization_id, r.finalization_xid, r.proof_before,
                       a.status AS attempt_status, e.status AS execution_status,
                       a.xmin::text AS attempt_xid, e.xmin::text AS execution_xid
                FROM attempt_result_intents_v4 r
                JOIN execution_attempts a ON a.id = r.attempt_id
                JOIN executions e ON e.id = a.execution_id
                WHERE r.attempt_id = :attempt
            """),
            {"attempt": attempt_id},
        ).one()


@pytest.fixture
def native_result_controls(api_client, test_engine, session_factory, tmp_path, monkeypatch):
    # The shared fixture seeds a v4 Attempt, issues its original proofs and
    # binds an isolated Worker. No production Worker or business key is used.
    facts, issuer, instance, ref, action, attempt = _setup(
        api_client, session_factory, short_seconds=25
    )
    body = AttemptResultBody(**action.model_dump(), status="succeeded", output={"ok": True})
    ctx = intents.ResultIntentContext(
        facts["worker_id"],
        ref.attempt_id,
        facts["credential"],
        facts["instance_id"],
        1,
        instance,
        attempt,
        body,
        issuer,
    )
    database, admin = test_engine.url.database, test_engine.url.username
    assert database and database.isidentifier() and admin
    role, password = "dlr_readback_" + uuid4().hex[:12], secrets.token_hex(24)
    # The native cold child checks its cgroup before receiving its snapshot.
    monkeypatch.setenv("DLR_WORKER_V4_CONTROL_SLOTS", "2")
    monkeypatch.setattr(settings, "worker_remote_v4_enabled", True)
    monkeypatch.setattr(settings, "worker_v4_deployment_mode", "C")
    monkeypatch.setattr(settings, "worker_v4_control_slots", 2)
    monkeypatch.setattr(settings, "control_ha_slot", "b")
    monkeypatch.setattr(settings, "worker_v4_database_role", role)
    monkeypatch.setattr(settings, "worker_v4_database_admin_roles", [admin])
    key = tmp_path / "key"
    key.write_text(issuer.key.hex())
    key.chmod(0o600)
    declaration = tmp_path / "control.json"
    declaration.write_text(
        json.dumps(
            {
                "cluster_id": str(issuer.cluster_id),
                "authority_epoch": str(issuer.authority_epoch),
                "image_digest": "sha256:" + "1" * 64,
                "managed_fingerprint": "2" * 64,
                "builtin_fingerprint": "3" * 64,
                "attachment_fingerprint": "4" * 64,
                "capacity_fingerprint": "5" * 64,
                "worker_proof_public_key": issuer.public_key.hex(),
            }
        )
    )
    declaration.chmod(0o600)
    monkeypatch.setattr(settings, "worker_proof_signing_key_file", str(key))
    monkeypatch.setattr(settings, "control_identity_file", str(declaration))
    deployment = read_declaration(settings)
    with session_factory.begin() as session:
        initialize(session, deployment)
        session.execute(
            text("""
            INSERT INTO control_ha_capacity (id, fingerprint, storage_domain_id, topology_epoch)
            VALUES (1, :fingerprint, 'isolated-test', 1)
        """),
            {"fingerprint": deployment.authority.capacity_fingerprint},
        )
    with test_engine.begin() as conn:
        with conn.connection.driver_connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
        conn.execute(text(f'REVOKE CONNECT, TEMPORARY ON DATABASE "{database}" FROM PUBLIC'))
        conn.execute(text(f'GRANT CONNECT ON DATABASE "{database}" TO "{role}"'))
        _grant_runtime_tables(conn, role)
    test_engine.dispose()  # The production fence rejects any retained admin session.
    try:
        with ExitStack() as stack:
            runtime = create_engine(test_engine.url.set(username=role, password=password))
            stack.callback(runtime.dispose)
            sessions = sessionmaker(bind=runtime, expire_on_commit=False)
            processes = []
            for slot in ("a", "b"):
                config = settings.model_copy(update={"control_ha_slot": slot})
                process = ControlProcess(config, sessions, deployment)
                process.start()
                stack.callback(process.stop)
                deadline = time.monotonic() + 5
                while process._state != "registered" and time.monotonic() < deadline:
                    time.sleep(0.01)
                process.check_authority()
                processes.append(process)
            yield sessions, *processes, ctx
    finally:
        with test_engine.begin() as conn:
            conn.execute(text(f'GRANT CONNECT, TEMPORARY ON DATABASE "{database}" TO PUBLIC'))
            conn.execute(text(f'DROP OWNED BY "{role}"'))
            conn.execute(text(f'DROP ROLE "{role}"'))


native_result_test = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("DLR_TEST_NATIVE_RESULT_READBACK") != "1",
    reason="requires the native Control cgroup and an isolated PostgreSQL test database",
)


@pytest.fixture
def committed_readback(native_result_controls):
    sessions, a, b, ctx = native_result_controls
    with sessions.begin() as session:
        intent = intents.stage_result_intent(session, ctx, max_body_bytes=100_000)
    nonce = uuid4()
    proof = intents.observe_result_intent(
        sessions, ctx, intent, max_body_bytes=100_000, observation_nonce=nonce
    )
    fence = finalizer.ResultControlFence(a._deployment, a.instance_id, a._token, a.check_authority)
    with pytest.raises(finalizer.ResultFinalizeUnknown):
        finalizer.finalize_unconfirmed_result_from_token(
            sessions,
            ctx,
            intent,
            proof.token,
            observation_nonce=nonce,
            control=fence,
            max_body_bytes=100_000,
        )
    row = _terminal_row(sessions, ctx.attempt_id)
    assert row.finalization_id and row.intent_id == intent.intent_id
    assert (row.attempt_status, row.execution_status) == ("succeeded", "succeeded")
    assert int(row.attempt_xid) == int(row.execution_xid) == row.finalization_xid % 2**32
    return sessions, b, ctx, proof.token, nonce, row


@native_result_test
@pytest.mark.parametrize("prewarm", [False, True], ids=["cold", "warm"])
def test_b_reads_committed_receipt(committed_readback, prewarm):
    sessions, b, ctx, proof, nonce, before = committed_readback
    coordinator = ClaimCoordinator()
    app = FastAPI()
    app.include_router(worker_result_v4.router)
    app.state.claim_coordinator_v4 = coordinator
    app.state.control_process_v4 = b
    challenge = uuid4()
    headers = {
        "Authorization": "Bearer " + ctx.credential,
        "X-DLR-Worker-Instance": str(ctx.instance_id),
        "X-DLR-Worker-Generation": str(ctx.generation),
        "X-DLR-Worker-Lease-Proof": ctx.instance_proof,
        "X-DLR-Worker-Attempt-Proof": ctx.attempt_proof,
        "X-DLR-Result-Observation-Nonce": str(nonce),
        "X-DLR-Result-Intent": str(before.intent_id),
        "X-DLR-Result-Proof": proof,
        "X-DLR-Result-Receipt-Nonce": str(challenge),
        "X-DLR-Result-Timeout-Us": str(REQUEST_US),
    }
    warm = None
    try:
        if prewarm:
            coordinator.anticipate_result(b)
            warm = coordinator._warm
            assert warm is not None
            with warm.condition:
                assert warm.condition.wait_for(
                    lambda: warm.transport is not None or warm.finished.is_set(), timeout=10
                )
                assert warm.transport is not None
        with TestClient(app, base_url="https://testserver") as client:
            with sessions() as session:
                now = session.scalar(text("SELECT clock_timestamp()"))
            left = (before.proof_before - now).total_seconds()
            assert left > REQUEST_US / 1e6 + V4_LEASE_CLOCK_MARGIN_NS / 1e9
            started = time.monotonic()
            response = client.post(
                f"/api/workers/{ctx.worker_id}/v4/attempts/{ctx.attempt_id}/result/finalize",
                headers=headers,
                json=ctx.action.model_dump(mode="json"),
            )
            elapsed = time.monotonic() - started
        log.info(
            "B committed readback prewarm=%s transferred=%s status=%d "
            "request_budget_us=%d db_remaining_ms=%d elapsed_ms=%d",
            prewarm,
            warm is not None and warm.transferred,
            response.status_code,
            REQUEST_US,
            round(left * 1000),
            round(elapsed * 1000),
        )
        assert _terminal_row(sessions, ctx.attempt_id) == before
        if prewarm:
            assert warm.transferred
        assert response.status_code == 200, response.text
        receipt = verify_result_receipt(
            response.json()["result_receipt"],
            public_key=ctx.authority.public_key,
            intent_token=proof,
            observation_nonce=challenge,
        )
        assert receipt is not None and receipt.finalization_id == before.finalization_id
        assert (receipt.attempt_status, receipt.execution_status) == ("succeeded", "succeeded")
        assert elapsed < REQUEST_US / 1e6, "the original Worker would have timed out"
    finally:
        coordinator.close()


@native_result_test
@pytest.mark.parametrize("prewarm", [False, True], ids=["cold", "warm"])
def test_a_stages_signed_intent(native_result_controls, prewarm, monkeypatch, tmp_path):
    sessions, a, _, ctx = native_result_controls
    monkeypatch.setattr(settings, "control_ha_slot", "a")
    coordinator = ClaimCoordinator()
    app = FastAPI()
    app.include_router(worker_result_v4.router)
    app.state.claim_coordinator_v4 = coordinator
    app.state.control_process_v4 = a
    attempt = verify_attempt_proof_signature(ctx.attempt_proof, ctx.authority.public_key)
    assert attempt is not None
    nonce = uuid4()
    raw = ctx.action.model_dump_json().encode()
    with ExitStack() as stack:
        stack.callback(coordinator.close)
        url = stack.enter_context(_local_tls_control(app, tmp_path, monkeypatch))
        body_fd = sandbox._seal_launch(raw)
        stack.callback(os.close, body_fd)
        # A saw the same active Attempt in both arms, as it would on renewal.
        # Retire the single preloaded child before the cold arm. This retains
        # observed demand and does not change the original signed deadlines.
        coordinator.anticipate_result(
            a, observed=(ctx.worker_id, ctx.attempt_id, ctx.credential, ctx.attempt_proof)
        )
        warm = coordinator._warm
        assert warm is not None
        with warm.condition:
            assert warm.condition.wait_for(
                lambda: warm.transport is not None or warm.finished.is_set(), timeout=10
            )
            assert warm.transport is not None
        if not prewarm:
            warm.retire(time.clock_gettime(time.CLOCK_BOOTTIME) + 3)
            assert warm.reaped
        # Use a conservative local cutoff from the original signed lease and a
        # real DB-clock sample. The native Worker HTTP child measures its own
        # send/receive interval over TLS. There is no preceding live heartbeat.
        sampled = time.clock_gettime(time.CLOCK_BOOTTIME)
        with sessions() as session:
            db_us = session.scalar(
                text("SELECT floor(extract(epoch FROM clock_timestamp()) * 1000000)::bigint")
            )
        until = sampled + (min(attempt.guard_us, attempt.nominal_us) - db_us) / 1e6
        cutoff = until - V4_LEASE_CLOCK_MARGIN_NS / 1e9
        budget = min(V4_RESULT_REQUEST_SECONDS, cutoff - time.clock_gettime(time.CLOCK_BOOTTIME))
        assert budget > 0

        def authorize(send):
            if time.clock_gettime(time.CLOCK_BOOTTIME) >= cutoff:
                return False
            send()
            return True

        response = claim_http_v4.request_claim(
            url=f"{url}/api/workers/{ctx.worker_id}/v4/attempts/{ctx.attempt_id}/result/stage",
            credential=ctx.credential,
            instance=str(ctx.instance_id),
            generation=ctx.generation,
            body="",
            timeout_seconds=budget,
            _response_limit_bytes=8192,
            _child_address_space_bytes=128 * 1024 * 1024,
            _instance_proof=ctx.instance_proof,
            _proof_request=True,
            _collect_request_timing=True,
            _attempt_proof=ctx.attempt_proof,
            _absolute_deadline=cutoff,
            _upload=claim_http_v4._Upload(body_fd, len(raw), observation_nonce=str(nonce)),
            _upload_authorize=authorize,
        )
        assert (response.state, response.status) == ("response", 200)
        assert response.request_interval_ns is not None
        sent, received = response.request_interval_ns
        assert sampled * 1e9 <= sent < received < cutoff * 1e9
        value = json.loads(response.body)
        intent = UUID(value["intent_id"])
        proof = verify_result_intent_binding(
            value["result_proof"],
            public_key=ctx.authority.public_key,
            instance_token=ctx.instance_proof,
            attempt_token=ctx.attempt_proof,
            cluster_id=ctx.authority.cluster_id,
            authority_epoch=ctx.authority.authority_epoch,
            worker_id=ctx.worker_id,
            worker_identity_id=attempt.worker_identity_id,
            instance_id=ctx.instance_id,
            generation=ctx.generation,
            attempt_id=ctx.attempt_id,
            fencing_token=ctx.action.fencing_token,
            intent_id=intent,
            observation_nonce=nonce,
            body_mac=intents._body_mac(ctx, 100_000),
        )
        assert proof is not None
        assert warm.transferred == prewarm
        staged = _terminal_row(sessions, ctx.attempt_id)
        assert staged.intent_id == intent and staged.finalization_id is None
        assert staged.finalization_xid is None and staged.attempt_status == "claimed"
        log.info(
            "A staged intent prewarm=%s transferred=%s status=%d request_budget_us=%d "
            "sent_boottime_ns=%d received_boottime_ns=%d elapsed_ms=%d signed_observed_us=%d",
            prewarm,
            warm.transferred,
            response.status,
            round(budget * 1e6),
            sent,
            received,
            round((received - sent) / 1e6),
            proof.observed_us,
        )
