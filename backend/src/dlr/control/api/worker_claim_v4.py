"""Two-phase fixed Worker Claim with bounded Control-side preparation."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text

from dlr.common.config import settings
from dlr.control.api.worker_cleanup_v4 import _read_json
from dlr.control.api.worker_instance_v4 import (
    _HEADERS,
    DbSession,
    _one_header,
    _process,
    _proved_identity,
)
from dlr.control.services import claim_disposition_v4, worker_lease_candidates_v4
from dlr.control.services.claim_child_v4 import _clock
from dlr.control.services.claim_coordinator_v4 import (
    ClaimCapacityBusy,
    ClaimCoordinator,
    ClaimFinalizeTrace,
)
from dlr.control.services.dispatch import deserialize_dispatch_message

logger = logging.getLogger(__name__)
router = APIRouter()
_MAX_DISPATCH_BYTES = 16_384


def _error(status: int) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": "worker_claim_unavailable", "message": "Worker Claim unavailable"},
        headers=_HEADERS,
    )


def _coordinator(request: Request) -> ClaimCoordinator:
    value = getattr(request.app.state, "claim_coordinator_v4", None)
    if not isinstance(value, ClaimCoordinator):
        raise _error(503)
    return value


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _invalid_constant(_value: str) -> None:
    raise ValueError("invalid constant")


def _confirmation_request_cutoff(request: Request) -> tuple[float, int]:
    raw = _one_header(request, "x-dlr-claim-confirm-until-ns")
    if re.fullmatch(r"[1-9][0-9]{18}", raw) is None:
        raise _error(422)
    now = _clock()
    until_ns = int(raw)
    remaining = (until_ns - time.time_ns()) / 1_000_000_000
    if not math.isfinite(remaining) or not 0 < remaining <= 5.5:
        raise _error(422)
    return min(now + 5.5, now + remaining), until_ns


def _confirmation_request_deadline(request: Request) -> float:
    return _confirmation_request_cutoff(request)[0]


@router.post("/api/workers/{worker_id}/v4/claim/disposition")
async def disposition(request: Request, worker_id: int, session: DbSession) -> Response:
    credential, instance, generation, proof = _proved_identity(request, worker_id)
    if any(
        request.headers.getlist(name)
        for name in (
            "x-dlr-worker-claim-wire-bytes",
            "x-dlr-claim-proposal",
            "x-dlr-claim-request-id",
            "x-dlr-worker-attempt-proof",
            "x-dlr-claim-confirm-until-ns",
        )
    ):
        raise _error(422)
    try:
        message = deserialize_dispatch_message(await _read_json(request))
        if (
            message.target_worker_id != worker_id
            or message.message_id.int == 0
            or max(message.execution_id, message.adapter_id, message.dispatch_generation) >= 2**63
        ):
            raise ValueError
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _error(422) from None

    def observe() -> bool:
        process = _process(request)
        deadline = _clock() + 5.0
        try:
            session.execute(text("SET LOCAL lock_timeout = '1s'"))
            session.execute(text("SET LOCAL statement_timeout = '2s'"))
            fence = process.worker_fence(session, request_deadline=deadline)
            authority = process.worker_proof_authority(session, request_deadline=deadline)

            def verified_identity() -> UUID:
                return worker_lease_candidates_v4.validate_current_proof(
                    session,
                    worker_id=worker_id,
                    credential=credential,
                    instance_id=instance,
                    generation=generation,
                    token=proof,
                    authority=authority,
                ).worker_identity_id

            identity = verified_identity()
            known = claim_disposition_v4.discarded_delivery(
                session,
                message,
                worker_id=worker_id,
                identity=identity,
            )
            fence.check()
            if known and verified_identity() != identity:
                raise worker_lease_candidates_v4.LeaseCandidateError("Worker identity changed")
        finally:
            # Including lock release: an uncertain read cannot acknowledge anything.
            session.rollback()
        process.check_authority(request_deadline=deadline)
        return known

    try:
        known = await run_in_threadpool(observe)
    except worker_lease_candidates_v4.LeaseCandidateError:
        raise _error(409) from None
    except Exception:
        raise _error(503) from None
    if not known:
        return Response(status_code=204, headers=_HEADERS)
    return JSONResponse(
        {
            "message_id": str(message.message_id),
            "execution_id": message.execution_id,
            "dispatch_generation": message.dispatch_generation,
            "decision": "ACK_NOOP",
            "reason": "stale_generation",
        },
        headers=_HEADERS,
    )


@router.post("/api/workers/{worker_id}/v4/claim/prepare")
async def prepare(request: Request, worker_id: int) -> Response:
    credential, instance, generation, instance_proof = _proved_identity(request, worker_id)
    raw_budget = _one_header(request, "x-dlr-worker-claim-wire-bytes")
    if (
        re.fullmatch(r"[1-9][0-9]{0,18}", raw_budget) is None
        or not 4096 <= int(raw_budget) < 2**63
        or any(key in request.query_params for key in ("claim_token", "proposal", "instance_proof"))
    ):
        raise _error(422)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_DISPATCH_BYTES:
            raise _error(422)
        raw.extend(chunk)
    try:
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
        message = deserialize_dispatch_message(value)
        if message.target_worker_id != worker_id:
            raise ValueError
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _error(422) from None
    coordinator = _coordinator(request)
    try:
        entry = await run_in_threadpool(
            coordinator.prepare,
            _process(request),
            worker_id=worker_id,
            instance_id=instance,
            generation=generation,
            credential=credential,
            instance_proof=instance_proof,
            message=message,
            wire_budget=int(raw_budget),
        )
    except ClaimCapacityBusy:
        return JSONResponse(
            {
                "decision": "DEFER",
                "reason": "control_transport_busy",
                "retry_after_seconds": 1,
                "attempt_id": None,
                "cancel_requested": False,
                "payload": None,
            },
            headers=_HEADERS,
        )
    except Exception:  # noqa: BLE001 - child and transaction status may be unknown
        raise _error(503) from None
    headers = {**_HEADERS, "Content-Length": str(entry.size)}
    if entry.decision == "EXECUTE":
        headers["X-DLR-Claim-Proposal"] = entry.token
    return StreamingResponse(
        coordinator.stream(entry), media_type="application/json", headers=headers
    )


@router.post("/api/workers/{worker_id}/v4/claim/finalize")
async def finalize(request: Request, worker_id: int) -> JSONResponse:
    trace = ClaimFinalizeTrace()
    values = request.headers.getlist("x-dlr-claim-request-id")
    if len(values) == 1 and re.fullmatch(r"[0-9a-f]{32}", values[0]):
        trace.request_id = values[0]
    status = 500
    try:
        response = await _finalize(request, worker_id, trace)
        status = response.status_code
        return response
    except HTTPException as error:
        status = error.status_code
        raise
    finally:
        logger.log(
            logging.INFO if status == 200 else logging.WARNING,
            "Control Claim finalize HTTP: request_id=%s worker_id=%d slot=%s path=%s "
            "status=%d phase=%s decision=%s reason=%s detail=%s execution_id=%s "
            "dispatch_generation=%s current_dispatch_generation=%s pg_pid=%s",
            trace.request_id,
            worker_id,
            settings.control_ha_slot or "single",
            trace.path,
            status,
            trace.phase,
            trace.decision,
            trace.reason,
            trace.detail,
            trace.execution_id,
            trace.dispatch_generation,
            trace.current_dispatch_generation,
            trace.pg_pid,
        )


async def _finalize(request: Request, worker_id: int, trace: ClaimFinalizeTrace) -> JSONResponse:
    credential, instance, generation, instance_proof = _proved_identity(request, worker_id)
    trace.phase = "proposal_header"
    token = _one_header(request, "x-dlr-claim-proposal")
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None or any(
        key in request.query_params for key in ("claim_token", "proposal", "instance_proof")
    ):
        raise _error(422)
    trace.phase = "request_body"
    async for chunk in request.stream():
        if chunk:
            raise _error(422)
    trace.phase = "confirmation_cutoff"
    request_deadline, confirm_until_ns = _confirmation_request_cutoff(request)
    trace.phase = "coordinator"
    try:
        proof = await run_in_threadpool(
            _coordinator(request).finalize,
            token=token,
            worker_id=worker_id,
            instance_id=instance,
            generation=generation,
            credential=credential,
            instance_proof=instance_proof,
            process=_process(request),
            request_deadline=request_deadline,
            confirm_until_ns=confirm_until_ns,
            trace=trace,
        )
    except Exception:  # noqa: BLE001 - final commit may already have completed
        raise _error(503) from None
    trace.phase = "confirmed"
    return JSONResponse({"attempt_proof": proof}, headers=_HEADERS)
