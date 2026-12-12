"""One bounded, read-only lookup for a previously uncommitted fixed-Worker delivery."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from threading import Event
from uuid import UUID

from dlr.common.dispatch_protocol import DispatchMessage
from dlr.worker import claim_http_v4
from dlr.worker.lease_session_v4 import WorkerLeaseError, WorkerLeaseSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StaleDispatchReceipt:
    worker_id: int
    worker_identity_id: UUID
    instance_id: UUID
    generation: int
    cutoff: float  # Injected lease clock.
    transport_cutoff: float  # Linux BOOTTIME, fixed at entry.

    def is_current(self, lease: WorkerLeaseSession, stop: Event) -> bool:
        # Never hold up an instance renewal to settle this optional readback.
        if stop.is_set() or not lease._same_process() or not lease._lock.acquire(blocking=False):
            return False
        try:
            claims = lease._claims
            if (
                claims is None
                or claims.worker_id != self.worker_id
                or claims.worker_identity_id != self.worker_identity_id
                or claims.instance_id != self.instance_id
                or claims.generation != self.generation
            ):
                return False
            lease._require_before(min(self.cutoff, lease._active_deadline()))
            return claim_http_v4._clock() < self.transport_cutoff and not stop.is_set()
        except WorkerLeaseError:
            return False
        finally:
            lease._lock.release()


def lookup(
    lease: WorkerLeaseSession, message: DispatchMessage, stop: Event
) -> StaleDispatchReceipt | None:
    entered = claim_http_v4._clock()
    if stop.is_set() or message.target_worker_id != lease._worker_id or not lease._same_process():
        return None
    # A capacity report or heartbeat already in flight can hold the lock for
    # an entire exchange. Charge waiting to the original read-only IO budget.
    end = math.nextafter(entered + min(5.0, lease._timeout), -math.inf)
    acquired = lease._lock.acquire(blocking=False)
    while not acquired:
        remaining = end - claim_http_v4._clock()
        if remaining <= 0 or stop.is_set() or lease._lost.is_set():
            logger.info(
                "fixed Worker stale lookup not sent: message_id=%s execution_id=%s "
                "dispatch_generation=%s reason=snapshot_unavailable",
                message.message_id,
                message.execution_id,
                message.dispatch_generation,
            )
            return None
        acquired = lease._lock.acquire(timeout=min(0.05, remaining))
    try:
        if stop.is_set() or lease._lost.is_set() or not entered <= claim_http_v4._clock() < end:
            return None
        active = lease._active_deadline()
        # BOOTTIME brackets the lease sample. Map remaining durations only:
        # use the earlier BOOTTIME start for the child and the earlier lease
        # sample for the receipt. Validation time consumes the original window.
        local_now = lease._require_before(active)
        window = min(5.0, lease._timeout, active - local_now)
        transport_cutoff = math.nextafter(entered + window, -math.inf)
        measured = claim_http_v4._clock()
        remaining = transport_cutoff - measured
        if measured < entered or remaining <= 0 or stop.is_set():
            return None
        cutoff = min(active, math.nextafter(local_now + remaining, -math.inf))
        if cutoff <= local_now:
            return None
        claims, proof = lease._claims, lease._proof
        if claims is None or proof is None:
            return None
        receipt = StaleDispatchReceipt(
            lease._worker_id,
            lease._identity_id,
            lease._instance_id,
            claims.generation,
            cutoff,
            transport_cutoff,
        )
        # The supervised proof transport authenticates both ends and keeps its original cutoff.
        # Snapshot under the same lock as heartbeat/retire, release it throughout the HTTP call.
        credential = lease._credential
    finally:
        lease._lock.release()
    result = claim_http_v4.request_proof(
        url=f"{lease._base_url}/api/workers/{receipt.worker_id}/v4/claim/disposition",
        credential=credential,
        instance=str(receipt.instance_id),
        generation=receipt.generation,
        body=message.model_dump_json(),
        instance_proof=proof,
        attempt_proof=None,
        timeout_seconds=remaining,
        response_limit_bytes=1024,
        _absolute_deadline=transport_cutoff,
        _cancellation_events=(lease._lost, stop),
        _test_only_plaintext_loopback=lease._test_only_plaintext_loopback,
    )
    if result.state == "io_unknown":
        lease._lost.set()
        with lease._lock:
            lease._die()
        raise WorkerLeaseError("disposition IO unconfirmed", unknown=True)
    if result.state != "response" or result.status != 200 or stop.is_set():
        logger.info(
            "fixed Worker stale lookup response: message_id=%s execution_id=%s "
            "dispatch_generation=%s state=%s status=%s",
            message.message_id,
            message.execution_id,
            message.dispatch_generation,
            result.state,
            result.status,
        )
        return None
    try:
        body = lease._body(
            result.body, {"message_id", "execution_id", "dispatch_generation", "decision", "reason"}
        )
    except WorkerLeaseError:
        return None
    if (
        body["message_id"] != str(message.message_id)
        or type(body["execution_id"]) is not int
        or body["execution_id"] != message.execution_id
        or type(body["dispatch_generation"]) is not int
        or body["dispatch_generation"] != message.dispatch_generation
        or body["decision"] != "ACK_NOOP"
        or body["reason"] != "stale_generation"
    ):
        return None
    return receipt
