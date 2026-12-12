"""Confirm one stopped Worker's sealed result with signed Control receipts."""

from __future__ import annotations

import fcntl
import hmac
import logging
import math
import os
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID, uuid4

from dlr.common.result_intent_proof_wire_v4 import verify_result_intent_binding
from dlr.common.result_receipt_proof_v4 import verify_result_receipt
from dlr.common.worker_protocol_v4 import V4_RESULT_REQUEST_SECONDS
from dlr.worker import (
    claim_http_v4,
    claim_preparation_v4,
    journal_v4,
    recovery_checkpoint_v4,
    sandbox,
    workspace_fs_v4,
)
from dlr.worker.execution_supervision_v4 import ResultSnapshot, SupervisedExecution
from dlr.worker.lease_session_v4 import WorkerLeaseError, _proof_deadline

logger = logging.getLogger("dlr.worker.v4.result")


def _remaining_ms(deadline: float | None, observed: float | None) -> int | None:
    if deadline is None or observed is None:
        return None
    return round((deadline - observed) * 1000)


@dataclass(frozen=True)
class ResultAuthority:
    nonce: UUID
    deadline: float
    instance_proof: str = field(repr=False)
    attempt_proof: str = field(repr=False)


@dataclass(frozen=True)
class ResultIntent:
    intent_id: UUID
    nonce: UUID
    proof: str = field(repr=False)
    deadline: float
    journal_name: str
    body_mac: bytes = field(repr=False)


def _valid_snapshot(snapshot: ResultSnapshot, owner: SupervisedExecution) -> bool:
    try:
        info = os.fstat(snapshot.fd)
        seals = sandbox._launch_seals()
        return bool(
            snapshot.owner is owner
            and type(snapshot.body_mac) is bytes
            and len(snapshot.body_mac) == 32
            and stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 0
            and (info.st_dev, info.st_ino, info.st_size) == snapshot.identity
            and info.st_size == snapshot.size
            and fcntl.fcntl(snapshot.fd, fcntl.F_GET_SEALS) & seals == seals  # type: ignore[attr-defined, unused-ignore]
        )
    except (AttributeError, OSError, ValueError):
        return False


def submit_result(
    owner: SupervisedExecution,
    snapshot: ResultSnapshot,
    *,
    root_lock: object,
    runtime_root: Path,
    attempt_journal_root: Path,
) -> bool:
    """Obtain a signed result receipt; cleanup and Broker ACK remain separate.

    Unknown network or commit outcomes keep the original snapshot and journal.
    A previously observed intent can be retried only within its original local
    deadline; a restart still requires physical and durable reconciliation.
    """
    from dlr.worker.cgroup_namespace import RootLockHandle

    if (
        type(owner) is not SupervisedExecution
        or type(snapshot) is not ResultSnapshot
        or owner._pid != os.getpid()
        or type(root_lock) is not RootLockHandle
        or owner._staged.prepared.stage_state != "supervising"
        or not owner._physical_done.is_set()
        or owner._stop.is_set()
    ):
        return False
    with snapshot.lock:
        if not _valid_snapshot(snapshot, owner):
            return False
        if snapshot.receipt is not None:
            return True
        if snapshot.authority is None and not owner.stop_watchdog():
            return False
        prepared = owner._staged.prepared
        attempt, parent = prepared.attempt, prepared.attempt._parent
        identity = prepared.identity
        budget = owner._staged.cgroup._budget
        journal_uncertain = False
        intent = snapshot.intent
        phase = "authority"
        request_number = 0
        request_step = "not_started"
        retry_exit = "none"
        backoff_started: float | None = None
        try:
            with attempt._lock, parent._lock:
                _, attempt_proof, deadline = attempt._live_locked()
                parent._require_before(deadline)
                instance_claims, instance_proof = parent._claims, parent._proof
                if (
                    not attempt._start_confirmed
                    or instance_claims is None
                    or instance_proof is None
                    or owner._stop.is_set()
                    or not _valid_snapshot(snapshot, owner)
                ):
                    raise ValueError("result authority unavailable")

                if snapshot.authority is None:
                    snapshot.authority = ResultAuthority(
                        uuid4(), deadline, instance_proof, attempt_proof
                    )
                authority = snapshot.authority
                if (
                    authority.instance_proof != instance_proof
                    or authority.attempt_proof != attempt_proof
                ):
                    raise ValueError("result authority changed")
                deadline = min(deadline, authority.deadline)
                nonce = authority.nonce

                def check_clock(observed_us: int, started: float, finished: float) -> None:
                    try:
                        parent._check_observation_clock(observed_us, started, finished)
                    except WorkerLeaseError:
                        parent._die()
                        raise

                def send(
                    operation: str, value: claim_http_v4._Upload, cutoff: float
                ) -> tuple[bytes, float, float]:
                    nonlocal phase, request_step
                    phase = operation + "_request"
                    request_step = "check_start_cutoff"
                    started = parent._require_before(cutoff)
                    io_deadline = min(cutoff, started + V4_RESULT_REQUEST_SECONDS)
                    logger.info(
                        "fixed Worker result request: operation=%s attempt_id=%s "
                        "cutoff_remaining_ms=%s io_budget_ms=%s",
                        operation,
                        identity.attempt_id,
                        round((cutoff - started) * 1000),
                        round((io_deadline - started) * 1000),
                    )

                    def authorize(send: object) -> bool:
                        if not callable(send) or owner._stop.is_set():
                            return False
                        attempt._live_locked()
                        parent._require_before(io_deadline)
                        if not _valid_snapshot(snapshot, owner):
                            return False
                        send()
                        attempt._live_locked()
                        return True

                    request_step = "transport"
                    result = claim_http_v4.request_claim(
                        url=f"{parent._base_url}/api/workers/{parent._worker_id}/v4/attempts/"
                        f"{identity.attempt_id}/result/{operation}",
                        credential=parent._credential,
                        instance=str(parent._instance_id),
                        generation=instance_claims.generation,
                        body="",
                        timeout_seconds=min(V4_RESULT_REQUEST_SECONDS, io_deadline - started),
                        _response_limit_bytes=8192,
                        _child_address_space_bytes=128 * 1024 * 1024,
                        _instance_proof=instance_proof,
                        _proof_request=True,
                        _collect_request_timing=True,
                        _attempt_proof=attempt_proof,
                        _absolute_deadline=io_deadline,
                        _upload=value,
                        _upload_authorize=authorize,
                        _cancellation_events=(owner._stop, attempt._lost, parent._lost),
                    )
                    finished = parent._now()
                    status = result.status
                    unknown = result.state == "unknown"
                    transient = unknown or (status is not None and 500 <= status <= 599)
                    # Expose the actual lease-clock samples on the failure path. Taking
                    # another lease-clock sample here can change the authorization state.
                    diagnostic = (
                        request_number > 1
                        or result.state != "response"
                        or status != 200
                        or finished >= cutoff
                    )
                    logger.log(
                        logging.WARNING if diagnostic else logging.INFO,
                        "fixed Worker result outcome: operation=%s worker_id=%s attempt_id=%s "
                        "try=%s state=%s status=%s unknown=%s transient=%s elapsed_ms=%d "
                        "cutoff_remaining_ms=%d io_budget_ms=%s start_instance_nominal_ms=%s "
                        "start_instance_guard_ms=%s start_attempt_ms=%s start_authority_ms=%s "
                        "start_intent_ms=%s since_backoff_decision_at_start_ms=%s",
                        operation,
                        parent._worker_id,
                        identity.attempt_id,
                        request_number,
                        result.state,
                        status,
                        unknown,
                        transient,
                        round((finished - started) * 1000),
                        round((cutoff - finished) * 1000),
                        _remaining_ms(io_deadline, started),
                        _remaining_ms(getattr(parent, "_nominal_deadline", None), started),
                        _remaining_ms(getattr(parent, "_guard_deadline", None), started),
                        _remaining_ms(getattr(attempt, "_deadline", None), started),
                        _remaining_ms(authority.deadline, started),
                        _remaining_ms(
                            intent.deadline if isinstance(intent, ResultIntent) else None, started
                        ),
                        round((started - backoff_started) * 1000)
                        if backoff_started is not None
                        else None,
                    )
                    if result.state == "io_unknown":
                        parent._die()
                        budget._mark_claim_receive_accounting_unknown()
                    request_step = "check_response_cutoff"
                    finished = parent._require_before(cutoff)
                    request_step = "check_response"
                    if result.state != "response" or result.status != 200:
                        raise WorkerLeaseError(
                            "result outcome unknown",
                            status=result.status,
                            unknown=result.state == "unknown",
                        )
                    if result.request_interval_ns is None:
                        raise ValueError("result request timing unavailable")
                    sent_ns, received_ns = result.request_interval_ns
                    sent = math.nextafter(sent_ns / 1_000_000_000, -math.inf)
                    received = math.nextafter(received_ns / 1_000_000_000, math.inf)
                    if not started <= sent <= received <= min(finished, io_deadline):
                        raise ValueError("result request timing unavailable")
                    logger.info(
                        "fixed Worker result response: operation=%s elapsed_ms=%d",
                        operation,
                        round((finished - started) * 1000),
                    )
                    return result.body, sent, received

                def upload(
                    operation: str, value: claim_http_v4._Upload, cutoff: float
                ) -> tuple[bytes, float, float, str | None]:
                    nonlocal request_number, request_step, retry_exit, backoff_started
                    request_number = 0
                    backoff_started = None
                    # The intent binds both candidate revisions. Hold the proof locks across
                    # phase retries, keeping the original cutoff and a fresh receipt challenge.
                    while True:
                        request_number += 1
                        request_step = "check_cancel"
                        if owner._stop.is_set() or attempt._lost.is_set() or parent._lost.is_set():
                            retry_exit = "cancelled_before_send"
                            raise WorkerLeaseError("result authority unavailable")
                        if operation == "finalize":
                            value = replace(value, receipt_nonce=str(uuid4()))
                        try:
                            raw, sent, received = send(operation, value, cutoff)
                            return raw, sent, received, value.receipt_nonce
                        except WorkerLeaseError as error:
                            if not error.transient or parent._lost.is_set():
                                retry_exit = (
                                    "not_transient" if not error.transient else "instance_lost"
                                )
                                logger.warning(
                                    "fixed Worker result retry ended: operation=%s worker_id=%s "
                                    "attempt_id=%s try=%s step=%s cutoff_at_last_sample_ms=%s",
                                    operation,
                                    parent._worker_id,
                                    identity.attempt_id,
                                    request_number,
                                    request_step,
                                    _remaining_ms(cutoff, getattr(parent, "_last_clock", None)),
                                )
                                raise
                            backoff_started = parent._now()
                            remaining = cutoff - backoff_started
                            if remaining <= 0:
                                retry_exit = "cutoff_before_backoff"
                                raise
                            wait = min(1.5, remaining)
                            logger.warning(
                                "fixed Worker result retry backoff: operation=%s worker_id=%s "
                                "attempt_id=%s try=%s remaining_ms=%s planned_wait_ms=%s",
                                operation,
                                parent._worker_id,
                                identity.attempt_id,
                                request_number,
                                round(remaining * 1000),
                                round(wait * 1000),
                            )
                            if parent._lost.wait(wait):
                                retry_exit = "instance_lost_in_backoff"
                                raise

                if intent is None:
                    raw, started, finished, _ = upload(
                        "stage",
                        claim_http_v4._Upload(
                            snapshot.fd, snapshot.size, observation_nonce=str(nonce)
                        ),
                        deadline,
                    )
                    phase = "stage_proof"
                    body = parent._body(raw, {"intent_id", "result_proof"})
                    if type(body["intent_id"]) is not str:
                        raise ValueError("result intent unavailable")
                    intent_id = UUID(body["intent_id"])
                    proof_token = body["result_proof"]
                    claims = verify_result_intent_binding(
                        proof_token,
                        public_key=parent._verification_key,
                        instance_token=instance_proof,
                        attempt_token=attempt_proof,
                        cluster_id=parent._cluster_id,
                        authority_epoch=parent._authority_epoch,
                        worker_id=parent._worker_id,
                        worker_identity_id=parent._identity_id,
                        instance_id=parent._instance_id,
                        generation=instance_claims.generation,
                        attempt_id=identity.attempt_id,
                        fencing_token=identity.fencing_token,
                        intent_id=intent_id,
                        observation_nonce=nonce,
                        body_mac=snapshot.body_mac,
                    )
                    if claims is None or type(proof_token) is not str:
                        raise ValueError("result proof unavailable")
                    phase = "stage_clock"
                    check_clock(claims.observed_us, started, finished)
                    intent_deadline = _proof_deadline(
                        finished, claims.proof_before_us, claims.observed_us
                    )
                    logger.info(
                        "fixed Worker result intent: stage_elapsed_ms=%d "
                        "proof_remaining_ms=%d finalize_remaining_ms=%d",
                        round((finished - started) * 1000),
                        round((intent_deadline - started) * 1000),
                        round((intent_deadline - parent._now()) * 1000),
                    )
                    parent._require_before(min(deadline, intent_deadline))
                    name = f"result-{identity.attempt_id}-{nonce.hex}.intent.json"
                    record = {
                        "version": 1,
                        "worker_identity_id": str(identity.worker_identity_id),
                        "instance_id": str(identity.instance_id),
                        "instance_generation": identity.instance_generation,
                        "attempt_id": identity.attempt_id,
                        "fencing_token": identity.fencing_token,
                        "intent_id": str(intent_id),
                        "observation_nonce": str(nonce),
                        "result_proof": proof_token,
                        "body_mac": snapshot.body_mac.hex(),
                    }
                    phase = "stage_journal"
                    with root_lock.borrow(runtime_root, [attempt_journal_root]):
                        root_lock.require_v4_journal(runtime_root, attempt_journal_root)
                        if (
                            journal_v4.load(
                                attempt_journal_root,
                                runtime_root,
                                execution_id=identity.execution_id,
                                attempt_id=identity.attempt_id,
                                kind="attempt",
                            )
                            != prepared.journal
                        ):
                            raise ValueError("result journal unavailable")
                        directory = claim_preparation_v4.ClaimPreparer._entry(
                            root_lock, attempt_journal_root
                        )
                        journal_uncertain = True
                        workspace_fs_v4._write_new(directory, name, record)
                        if journal_v4._read(directory, name) != record:
                            raise ValueError("result journal unavailable")
                    parent._require_before(min(deadline, intent_deadline))
                    parent._observation = (claims.observed_us, started, finished)
                    intent = ResultIntent(
                        intent_id, nonce, proof_token, intent_deadline, name, snapshot.body_mac
                    )
                    snapshot.intent = intent
                    journal_uncertain = False
                if type(intent) is not ResultIntent or not hmac.compare_digest(
                    snapshot.body_mac, intent.body_mac
                ):
                    raise ValueError("result intent unavailable")
                expected_record = {
                    "version": 1,
                    "worker_identity_id": str(identity.worker_identity_id),
                    "instance_id": str(identity.instance_id),
                    "instance_generation": identity.instance_generation,
                    "attempt_id": identity.attempt_id,
                    "fencing_token": identity.fencing_token,
                    "intent_id": str(intent.intent_id),
                    "observation_nonce": str(intent.nonce),
                    "result_proof": intent.proof,
                    "body_mac": intent.body_mac.hex(),
                }
                journal_uncertain = True
                with root_lock.borrow(runtime_root, [attempt_journal_root]):
                    root_lock.require_v4_journal(runtime_root, attempt_journal_root)
                    directory = claim_preparation_v4.ClaimPreparer._entry(
                        root_lock, attempt_journal_root
                    )
                    if journal_v4._read(directory, intent.journal_name) != expected_record:
                        raise ValueError("result journal unavailable")
                journal_uncertain = False
                phase = "stopped_checkpoint"
                journal_uncertain = True
                recovery_checkpoint_v4.persist_stopped(
                    owner, snapshot, expected_record, intent.journal_name
                )
                journal_uncertain = False
                cutoff = min(deadline, intent.deadline)
                parent._require_before(cutoff)
                raw, started, finished, receipt_nonce = upload(
                    "finalize",
                    claim_http_v4._Upload(
                        snapshot.fd,
                        snapshot.size,
                        str(intent.intent_id),
                        str(intent.nonce),
                        intent.proof,
                    ),
                    cutoff,
                )
                phase = "finalize_receipt"
                assert receipt_nonce is not None
                response = parent._body(raw, {"result_receipt"})
                receipt = verify_result_receipt(
                    response["result_receipt"],
                    public_key=parent._verification_key,
                    intent_token=intent.proof,
                    observation_nonce=UUID(receipt_nonce),
                )
                if receipt is None or type(response["result_receipt"]) is not str:
                    raise ValueError("result receipt unavailable")
                phase = "finalize_clock"
                check_clock(receipt.observed_us, started, finished)
                parent._require_before(cutoff)
                parent._observation = (receipt.observed_us, started, finished)
                snapshot.receipt = response["result_receipt"]
                snapshot.finalization_id = receipt.finalization_id
                if request_number > 1:
                    logger.warning(
                        "fixed Worker result retry receipt verified: worker_id=%s attempt_id=%s "
                        "try=%s finalization_id=%s",
                        parent._worker_id,
                        identity.attempt_id,
                        request_number,
                        receipt.finalization_id,
                    )
                return True
        except BaseException as error:
            logger.warning(
                "fixed Worker result unconfirmed: phase=%s error=%s worker_id=%s attempt_id=%s "
                "try=%s step=%s retry_exit=%s stop=%s attempt_lost=%s instance_lost=%s",
                phase,
                type(error).__name__,
                parent._worker_id,
                identity.attempt_id,
                request_number,
                request_step,
                retry_exit,
                owner._stop.is_set(),
                attempt._lost.is_set(),
                parent._lost.is_set(),
            )
            if journal_uncertain:
                budget._mark_claim_receive_accounting_unknown()
                owner._stop.set()
            if not isinstance(error, Exception):
                raise
            return False
