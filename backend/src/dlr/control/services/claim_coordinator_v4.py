"""One Control coordinator with at most two owned Claim/Result child slots."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import Engine

from dlr.common.config import settings
from dlr.common.worker_protocol_v4 import V4_RESULT_REQUEST_SECONDS
from dlr.control.schemas.reliable_runtime import AttemptActionBody
from dlr.control.services import business_credentials_v4 as business_credentials
from dlr.control.services.attempt_lease_candidates_v4 import AttemptCandidateRef
from dlr.control.services.claim_child_v4 import _clock, _read_exact, _read_frame, _send_frame
from dlr.control.services.claim_envelope_v4 import ClaimEnvelope, ClaimEnvelopeUnavailable
from dlr.control.services.claim_refusal_detail_v4 import CLAIM_FINALIZE_DIAGNOSTIC_DETAILS
from dlr.control.services.control_process_v4 import ControlProcess
from dlr.control.services.dispatch import DispatchMessage
from dlr.control.services.result_preload_v4 import IDLE_SECONDS
from dlr.control.services.worker_lease_candidates_v4 import validate_current_proof

logger = logging.getLogger(__name__)


def _child_settings() -> dict[str, object]:
    snapshot = settings.model_dump(mode="json")
    snapshot["postgres_capacity_token"] = None
    return snapshot


def _demand_digest(credential: str, attempt_proof: str) -> bytes:
    return hashlib.sha256(credential.encode() + b"\0" + attempt_proof.encode()).digest()


def _matches_result_demand(
    demand: tuple[int, int, bytes] | None, metadata: dict[str, object]
) -> bool:
    worker_id, attempt_id = metadata.get("worker_id"), metadata.get("attempt_id")
    credential, proof = metadata.get("credential"), metadata.get("attempt_proof")
    return (
        demand is not None
        and type(worker_id) is int
        and type(attempt_id) is int
        and (worker_id, attempt_id) == demand[:2]
        and type(credential) is str
        and type(proof) is str
        and hmac.compare_digest(demand[2], _demand_digest(credential, proof))
    )


class ClaimUnavailable(Exception):
    """No committed execution authority can be returned for this operation."""


# Cross-process diagnostics never include arbitrary child text, proof material or payload.
_CLAIM_REFUSAL_REASONS = frozenset(
    {
        "adapter_slot_busy",
        "admission_state_invalid",
        "attempt_slot_invalid",
        "cache_guard_unavailable",
        "cache_reclamation_in_progress",
        "cancel_requested",
        "claim_response_budget_exceeded",
        "claim_snapshot_changed",
        "credentials_budget",
        "credentials_mode",
        "credentials_policy",
        "credentials_snapshot",
        "credentials_unavailable",
        "dispatch_generation_not_active",
        "dispatch_identity_invalid",
        "execution_not_queued",
        "execution_unavailable",
        "future_generation",
        "placement_cutover_paused",
        "retry_exhausted",
        "stale_generation",
        "terminal",
        "worker_instance_history_invalid",
        "worker_not_ready",
        "worker_recovery_unverified",
        "worker_reservation_unavailable",
        "worker_task_capability_unavailable",
    }
)


@dataclass
class ClaimFinalizeTrace:
    request_id: str = field(default_factory=lambda: uuid4().hex)
    path: str = "unselected"
    phase: str = "identity"
    decision: str = "-"
    reason: str = "-"
    detail: str = "-"
    execution_id: int | None = None
    dispatch_generation: int | None = None
    current_dispatch_generation: int | None = None
    pg_pid: int | None = None

    def record_rollback(self, response: dict[str, object]) -> None:
        decision, reason, detail = (
            response.get("decision"),
            response.get("reason"),
            response.get("detail"),
        )
        self.decision = (
            decision
            if isinstance(decision, str)
            and decision in ("ACK_NOOP", "DEFER", "REJECT_DLQ", "PAUSE_CONSUMER")
            else "unreported"
        )
        self.reason = (
            reason if isinstance(reason, str) and reason in _CLAIM_REFUSAL_REASONS else "unreported"
        )
        self.detail = (
            detail
            if isinstance(detail, str) and detail in CLAIM_FINALIZE_DIAGNOSTIC_DETAILS
            else "-"
        )
        self.execution_id = _diagnostic_int(response.get("execution_id"))
        self.dispatch_generation = _diagnostic_int(response.get("dispatch_generation"))
        self.current_dispatch_generation = _diagnostic_int(
            response.get("current_dispatch_generation")
        )
        self.pg_pid = _diagnostic_int(response.get("pg_pid"))


def _diagnostic_int(value: object) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


def _claim_completion(
    response: dict[str, object],
    *,
    state: Literal["candidate", "committed"],
    worker_id: int,
    instance_id: UUID,
    generation: int,
) -> tuple[AttemptCandidateRef, AttemptActionBody, object, object, float]:
    if (
        set(response)
        != {
            "state",
            "candidate",
            "action",
            "execution_timeout_seconds",
            "result_idle_until",
            "confirmation_deadline",
        }
        or response["state"] != state
        or type(response["confirmation_deadline"]) is not float
        or not math.isfinite(response["confirmation_deadline"])
    ):
        raise ClaimUnavailable("Claim unavailable")
    raw = response["candidate"]
    if type(raw) is not dict or set(raw) != {
        "worker_id",
        "attempt_id",
        "instance_id",
        "generation",
        "fencing_token",
        "revision",
        "candidate_id",
    }:
        raise ClaimUnavailable("Claim unavailable")
    candidate = AttemptCandidateRef(
        raw["worker_id"],
        raw["attempt_id"],
        UUID(raw["instance_id"]),
        raw["generation"],
        raw["fencing_token"],
        raw["revision"],
        UUID(raw["candidate_id"]),
    )
    action = AttemptActionBody.model_validate(response["action"])
    if (
        candidate.worker_id != worker_id
        or candidate.instance_id != instance_id
        or candidate.generation != generation
        or candidate.attempt_id != action.attempt_id
        or candidate.fencing_token != action.fencing_token
        or candidate.revision != 1
    ):
        raise ClaimUnavailable("Claim unavailable")
    return (
        candidate,
        action,
        response["execution_timeout_seconds"],
        response["result_idle_until"],
        response["confirmation_deadline"],
    )


@dataclass(eq=False)
class _Spawn:
    """Keep the Linux creator thread alive until its child is reaped."""

    child: socket.socket | None = field(repr=False)
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    release: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    process: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)
    abandoned: bool = False


_CHILD_REAP_TIMEOUT_SECONDS = 2.0


@dataclass
class _ChildTransport:
    channel: socket.socket = field(repr=False)
    spawn: _Spawn = field(repr=False)
    process: subprocess.Popen[bytes] = field(repr=False)
    pidfd: int


class _WarmChild:
    """One charged slot, from before spawn through handoff or physical reap."""

    def __init__(
        self,
        coordinator: ClaimCoordinator,
        slot: _ClaimSlot,
        *,
        kind: Literal["claim", "result"],
    ) -> None:
        self.coordinator = coordinator
        self.slot = slot
        self.kind = kind
        self.process: ControlProcess | None = None
        self.module = f"dlr.control.services.{kind}_preload_v4"
        self.allocated = False  # protected by the coordinator allocation lock
        self.condition = threading.Condition()
        self.channel: socket.socket | None = None
        self.transport: _ChildTransport | None = None
        self.idle_until = 0.0
        self.expired_idle = False
        # A later verified Start/Renew may request one successor for this child.
        # The registry lock protects this single, coalesced request.
        self.refill: tuple[ControlProcess, float] | None = None
        self.transferred = False
        self.cancelled = False
        self.reaped = False
        self.finished = threading.Event()

    def run(self, process: ControlProcess) -> None:
        self.process = process
        startup_seconds = 5.0 if self.kind == "claim" else V4_RESULT_REQUEST_SECONDS
        deadline = _clock() + startup_seconds
        channel = None
        spawn = child = None
        pidfd = None
        try:
            # The launcher publishes or cancels its ticket under this same
            # lock, even when Thread.start raises after a native thread exists.
            with self.coordinator._lock:
                current = (
                    self.coordinator._claim_warm if self.kind == "claim" else self.coordinator._warm
                )
                if current is not self:
                    return
            self.coordinator._check_resources(process)
            space = self.coordinator._address_space
            with self.condition:
                if self.cancelled:
                    return
                channel, other = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                self.channel = channel
            spawn, child = self.slot._spawn_child(other, deadline, space, module=self.module)
            pidfd = os.pidfd_open(child.pid, 0)  # type: ignore[attr-defined, unused-ignore]
            channel.settimeout(deadline - _clock())
            if (
                _read_exact(channel, 1) != b"R"
                or spawn.thread is None
                or not spawn.thread.is_alive()
            ):
                raise ClaimUnavailable(f"{self.kind} preload unavailable")
            idle_until = struct.unpack("!d", _read_exact(channel, 8))[0]
            self.coordinator._check_resources(process)
            with self.condition:
                now = _clock()
                if self.cancelled or now >= deadline or not now < idle_until <= now + IDLE_SECONDS:
                    return
                self.transport = _ChildTransport(channel, spawn, child, pidfd)
                self.idle_until = idle_until
                self.condition.notify_all()
                while not self.transferred and not self.cancelled:
                    left = self.idle_until - _clock()
                    if left <= 0:
                        self.expired_idle = True
                        break
                    self.condition.wait(None if math.isinf(left) else left)
                self.cancelled = not self.transferred
        except Exception:
            pass  # the cold path remains available only after confirmed cleanup
        finally:
            with self.condition:
                self.cancelled = not self.transferred
                self.channel = self.transport = None
            try:
                if not self.transferred:
                    try:
                        if channel is not None:
                            channel.close()
                    finally:
                        clean = self.slot._discard_unpublished(child, pidfd, spawn)
                        with self.slot._lock:
                            self.reaped = clean and not self.slot._unresolved
            finally:
                self.finished.set()
                with self.condition:
                    self.condition.notify_all()
                self.coordinator._warm_finished(self)

    def take(self, deadline: float, *, handoff_after: float = 5.0) -> _ChildTransport | None:
        now = _clock()
        handoff_deadline = min(deadline, now + handoff_after)
        # Restarting an unready result child costs the same startup budget; only
        # a confirmed preload failure may fall back to a cold child.
        with self.condition:
            while not self.finished.is_set() and not self.cancelled:
                now = _clock()
                if self.transport is not None:
                    if now >= deadline or now >= self.idle_until or self.transferred:
                        break
                    self.transferred = True
                    self.coordinator._warm_finished(self)
                    self.condition.notify_all()
                    return self.transport
                if now >= handoff_deadline:
                    break
                self.condition.wait(handoff_deadline - now)
        self.retire(deadline)
        return None

    def cancel(self) -> None:
        with self.condition:
            if self.transferred:
                return
            self.cancelled = True
            if self.channel is not None:
                with suppress(OSError):
                    self.channel.shutdown(socket.SHUT_RDWR)
            self.condition.notify_all()

    def retire(self, deadline: float) -> None:
        self.cancel()
        with self.condition:
            if self.transferred:
                return
        if not self.finished.wait(max(0.0, deadline - _clock())):
            # A late spawn or unresolved reap still owns the original slot.
            raise ClaimUnavailable(f"{self.kind} preload cleanup unconfirmed")
        if not self.reaped:
            raise ClaimUnavailable(f"{self.kind} preload cleanup unconfirmed")


@dataclass(eq=False)
class _Claim:
    process: subprocess.Popen[bytes] = field(repr=False)
    spawn: _Spawn = field(repr=False)
    pidfd: int = field(repr=False)
    channel: socket.socket = field(repr=False)
    envelope: ClaimEnvelope = field(repr=False)
    authority: ControlProcess = field(repr=False)
    token: str = field(repr=False)
    credential: str = field(repr=False)
    worker_id: int
    instance_id: UUID
    generation: int
    deadline: float
    decision: str
    size: int
    configuration: dict[str, object] = field(default_factory=dict, repr=False)
    message: DispatchMessage | None = field(default=None, repr=False)
    state: Literal["streaming", "ready", "recycling", "finalizing", "closed"] = "streaming"
    timer: threading.Timer | None = field(default=None, repr=False)
    owner: _ClaimSlot | None = field(default=None, repr=False)
    allocation: int = 0
    input_cutoff: float | None = None


@dataclass(eq=False)
class _ResultPreparation:
    request_deadline: float
    started: float | None
    path: str = "unselected"
    phase: str = "authority"
    transport_started: float | None = None
    transport_ready: float | None = None
    ready_started: float | None = None
    ready_finished: float | None = None

    @staticmethod
    def sample_clock() -> float | None:
        # A missing observation must not change slot ownership or abort valid IO.
        try:
            return _clock()
        except (AttributeError, OSError, ValueError):
            return None

    def wait_ready(self, channel: socket.socket) -> None:
        self.phase = "child_ready"
        self.ready_started = self.sample_clock()
        if _read_frame(channel) != {"state": "ready"}:
            raise ValueError("result child unavailable")
        self.ready_finished = self.sample_clock()
        self.phase = "publish"

    def report(
        self,
        metadata: dict[str, object],
        deadline: float | None,
        ended: float | None,
        error: Exception | None = None,
    ) -> None:
        def ms_between(start: float | None, end: float | None) -> int | None:
            if start is None or end is None or not math.isfinite(end - start):
                return None
            return round((end - start) * 1000)

        ready_end = self.ready_finished if self.ready_finished is not None else ended
        transport_end = self.transport_ready if self.transport_ready is not None else ended
        logger.log(
            logging.WARNING if error is not None else logging.INFO,
            "result child preparation %s: operation=%s worker_id=%s attempt_id=%s "
            "phase=%s remaining_ms=%s elapsed_ms=%s error=%s path=%s request_budget_ms=%s "
            "effective_budget_ms=%s transport_ms=%s before_ready_ms=%s ready_wait_ms=%s",
            "failed" if error is not None else "completed",
            metadata.get("operation"),
            metadata.get("worker_id"),
            metadata.get("attempt_id"),
            self.phase,
            ms_between(ended, deadline),
            ms_between(self.started, ended),
            type(error).__name__ if error is not None else None,
            self.path,
            ms_between(self.started, self.request_deadline),
            ms_between(self.started, deadline),
            ms_between(self.transport_started, transport_end),
            ms_between(self.started, self.ready_started),
            ms_between(self.ready_started, ready_end),
        )


@dataclass(eq=False)
class _Result:
    process: subprocess.Popen[bytes] = field(repr=False)
    spawn: _Spawn = field(repr=False)
    pidfd: int = field(repr=False)
    channel: socket.socket = field(repr=False)
    envelope: ClaimEnvelope = field(repr=False)
    authority: ControlProcess = field(repr=False)
    deadline: float
    size: int
    metadata: dict[str, object] = field(default_factory=dict, repr=False)
    configuration: dict[str, object] = field(default_factory=dict, repr=False)
    pending_finalize: dict[str, object] | None = field(default=None, repr=False)
    pending_stage: dict[str, object] | None = field(default=None, repr=False)
    retention_deadline: float | None = None
    lifetime_deadline: float = math.inf
    sent: int = 0
    closed: bool = False
    timer: threading.Timer | None = field(default=None, repr=False)
    owner: _ClaimSlot | None = field(default=None, repr=False)
    allocation: int = 0
    input_active: bool = False
    input_cutoff: float | None = None
    preparation_path: str = "retained"
    claim_digest: bytes | None = field(default=None, repr=False)
    confirm_until_ns: int | None = None


@dataclass(eq=False)
class _Input:
    result: _Result = field(repr=False)
    deadline: float
    size: int
    received: int = 0
    closed: bool = False
    io_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class _ClaimSlot:
    """Serialize preparation, retain unknown children and never log secrets.

    This coordinator is process-local; Wave 1 requires one Control process so
    that the confirmation reaches the process holding the prepared snapshot.
    """

    def __init__(self, coordinator: ClaimCoordinator | None = None) -> None:
        self._coordinator = coordinator
        self._allocation = 0
        self._worker_id: int | None = None
        self._calls = 0
        self._closing = False
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._reap_finished = threading.Condition(self._lock)
        self._current: _Claim | None = None
        self._result: _Result | None = None
        self._spawning = False
        self._poisoned = False
        self._unresolved: list[object] = []

    def _live(self) -> None:
        if self._coordinator is not None:
            self._coordinator._live()
        if self._pid != os.getpid() or self._poisoned:
            raise ClaimUnavailable("Claim unavailable")

    def _poison(self) -> None:
        self._poisoned = True
        if self._coordinator is not None:
            self._coordinator._poisoned.set()

    def _open_envelope(self, *, child_address_space_bytes: int) -> ClaimEnvelope:
        try:
            return ClaimEnvelope.open(child_address_space_bytes=child_address_space_bytes)
        except ClaimEnvelopeUnavailable:
            self._poison()
            raise

    def _check_envelope(
        self, envelope: ClaimEnvelope, *, entry: _Claim | _Result | None = None
    ) -> None:
        with self._lock:
            self._live()
            # An ordinary timer/close may win after IO. Reject that old entry
            # before inspecting its already closed handle; it is not evidence
            # that the shared resource envelope failed.
            if entry is not None and (
                (
                    isinstance(entry, _Claim)
                    and (self._current is not entry or entry.state == "closed")
                )
                or (isinstance(entry, _Result) and (self._result is not entry or entry.closed))
            ):
                raise ClaimUnavailable("Claim unavailable")
            try:
                envelope.check()
            except ClaimEnvelopeUnavailable:
                # Latch every observed live boundary failure, including checks
                # during stream/finalize/result, even if limits later recover.
                self._poison()
                raise

    def _notify_idle(self) -> None:
        if self._coordinator is not None:
            # Never hold the slot lock while taking the registry lock. The
            # registry-side release rechecks the idle facts under the single
            # registry -> slot order used by _borrow.
            self._coordinator._release_idle(self, self._allocation)

    def _spawn_child(
        self,
        child: socket.socket,
        deadline: float,
        address_space_bytes: int,
        *,
        module: str = "dlr.control.services.claim_child_v4",
    ) -> tuple[_Spawn, subprocess.Popen[bytes]]:
        """Bound spawn and keep its creator alive while PDEATHSIG is active."""
        if module not in {
            "dlr.control.services.claim_child_v4",
            "dlr.control.services.claim_preload_v4",
            "dlr.control.services.result_child_v4",
            "dlr.control.services.result_preload_v4",
        }:
            raise ClaimUnavailable("Claim unavailable")
        preload = module in {
            "dlr.control.services.claim_preload_v4",
            "dlr.control.services.result_preload_v4",
        }
        ticket = _Spawn(child)

        def launch() -> None:
            process: subprocess.Popen[bytes] | None = None
            try:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        *(["-I"] if preload else []),
                        "-m",
                        module,
                        str(child.fileno()),
                        str(os.getpid()),
                        str(address_space_bytes),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=None
                    if module == "dlr.control.services.result_child_v4"
                    else subprocess.DEVNULL,
                    close_fds=True,
                    pass_fds=(child.fileno(),),
                    env={}
                    if preload
                    else {
                        name: value
                        for name, value in os.environ.items()
                        if name.casefold() != "dlr_postgres_capacity_token"
                    },
                )
            except BaseException:
                pass
            finally:
                child.close()
            with ticket.lock:
                ticket.child = None
                ticket.process = process
                abandoned = ticket.abandoned
                ticket.done.set()
            if process is not None and not abandoned:
                ticket.release.wait()
                with ticket.lock:
                    abandoned = ticket.abandoned
            if process is not None and abandoned:
                # No request or credentials were sent to an abandoned spawn.
                pidfd: int | None = None
                try:
                    pidfd = os.pidfd_open(process.pid, 0)  # type: ignore[attr-defined, unused-ignore]
                    if process.poll() is None:
                        signal.pidfd_send_signal(pidfd, signal.SIGKILL)  # type: ignore[attr-defined, unused-ignore]
                    process.wait(timeout=2)
                    os.close(pidfd)
                except Exception:
                    with self._lock:
                        self._poison()
                        self._unresolved.append((process, pidfd, ticket))

        try:
            ticket.thread = threading.Thread(target=launch, name="dlr-claim-child", daemon=True)
            ticket.thread.start()
        except BaseException as error:
            with ticket.lock:
                ticket.abandoned = True
            ticket.release.set()
            with self._lock:
                self._poison()
                self._unresolved.append(ticket)
            if not isinstance(error, Exception):
                raise
            raise ClaimUnavailable("Claim unavailable") from None
        try:
            while True:
                remaining = deadline - _clock()
                if remaining <= 0:
                    raise ClaimUnavailable("Claim unavailable")
                if ticket.done.wait(min(remaining, 0.1)):
                    break
        except BaseException as error:
            with ticket.lock:
                ticket.abandoned = True
            ticket.release.set()
            with self._lock:
                self._poison()
                self._unresolved.append(ticket)
            if not isinstance(error, Exception):
                raise
            raise ClaimUnavailable("Claim unavailable") from None
        with ticket.lock:
            process = ticket.process
        if process is None:
            ticket.release.set()
            if ticket.thread is not None:
                ticket.thread.join(timeout=2)
            raise ClaimUnavailable("Claim unavailable")
        return ticket, process

    def prepare(
        self,
        process: ControlProcess,
        *,
        worker_id: int,
        instance_id: UUID,
        generation: int,
        credential: str,
        instance_proof: str,
        message: DispatchMessage | None,
        wire_budget: int | None,
        request_deadline: float = math.inf,
        resume_token: str | None = None,
        warm: _WarmChild | None = None,
    ) -> _Claim:
        with self._lock:
            self._live()
            if (
                self._closing
                or self._spawning
                or self._current is not None
                or self._result is not None
            ):
                raise ClaimUnavailable("Claim unavailable")
            self._spawning = True
        channel: socket.socket | None = None
        child_channel: socket.socket | None = None
        child: subprocess.Popen[bytes] | None = None
        spawn: _Spawn | None = None
        pidfd: int | None = None
        envelope: ClaimEnvelope | None = None
        entry: _Claim | None = None
        published = False
        try:
            process.check_authority()
            address_space_bytes = settings.worker_v4_claim_child_address_space_bytes
            envelope = self._open_envelope(child_address_space_bytes=address_space_bytes)
            control_instance, control_token, confirmed_deadline = process.claim_child_identity()
            deadline = min(
                confirmed_deadline, request_deadline, math.nextafter(_clock() + 25.0, -math.inf)
            )
            if (
                deadline <= _clock()
                or (
                    resume_token is None
                    and (type(wire_budget) is not int or not 0 < wire_budget < 2**63)
                )
                or (resume_token is not None and (message is not None or wire_budget is not None))
            ):
                raise ValueError("Claim unavailable")
            bind = process._sessions.kw.get("bind")
            if not isinstance(bind, Engine):
                raise ValueError("Claim unavailable")
            snapshot = _child_settings()
            if snapshot["worker_v4_claim_child_address_space_bytes"] != address_space_bytes:
                raise ValueError("Claim unavailable")
            snapshot["database_url"] = bind.url.render_as_string(hide_password=False)
            prepared = warm.take(deadline) if warm is not None and warm.kind == "claim" else None
            if prepared is None:
                channel, child_channel = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                channel.settimeout(min(5.0, deadline - _clock()))
                owned_child = child_channel
                child_channel = None
                spawn, child = self._spawn_child(owned_child, deadline, address_space_bytes)
                pidfd = os.pidfd_open(child.pid, 0)  # type: ignore[attr-defined, unused-ignore]
                if _read_exact(channel, 1) != b"R":
                    raise ValueError("Claim child unavailable")
            else:
                channel, spawn, child, pidfd = (
                    prepared.channel,
                    prepared.spawn,
                    prepared.process,
                    prepared.pidfd,
                )
                channel.settimeout(min(5.0, deadline - _clock()))
                channel.sendall(b"T")
                if _read_exact(channel, 1) != b"G":
                    raise ValueError("Claim child handoff unavailable")
            if spawn.thread is None or not spawn.thread.is_alive() or child.poll() is not None:
                raise ValueError("Claim child unavailable")
            self._check_envelope(envelope)
            process.check_authority()
            token = secrets.token_urlsafe(32)
            if settings.control_ha_slot is not None:
                token = settings.control_ha_slot + token[1:]
            _send_frame(
                channel,
                {
                    "settings": snapshot,
                    "business_credential_policy": business_credentials.frozen(settings).snapshot(),
                    "control_instance": control_instance,
                    "control_token": control_token,
                    "control_deadline": deadline,
                    "worker_id": worker_id,
                    "instance_id": str(instance_id),
                    "generation": generation,
                    "credential": credential,
                    "instance_proof": instance_proof,
                    "dispatch": message.model_dump(mode="json") if message is not None else None,
                    "wire_budget": wire_budget,
                    "proposal_token": token,
                    "resume_token": resume_token,
                },
            )
            del control_token
            metadata = _read_frame(channel)
            if (
                set(metadata) != {"decision", "size", "proposal_token", "deadline"}
                or type(metadata["deadline"]) is not float
                or not _clock() < metadata["deadline"] <= deadline
                or metadata["decision"]
                not in {"EXECUTE", "ACK_NOOP", "DEFER", "REJECT_DLQ", "PAUSE_CONSUMER"}
                or type(metadata["size"]) is not int
                or (
                    resume_token is None
                    and (wire_budget is None or not 0 < metadata["size"] <= wire_budget)
                )
                or (
                    resume_token is not None
                    and (
                        metadata["size"] != 0
                        or metadata["decision"] != "EXECUTE"
                        or metadata["proposal_token"] != resume_token
                    )
                )
                or type(metadata["proposal_token"]) is not str
                or re.fullmatch(r"[A-Za-z0-9_-]{43}", metadata["proposal_token"]) is None
                or _clock() >= deadline
            ):
                raise ValueError("Claim unavailable")
            process.check_authority()
            self._check_envelope(envelope)
            deadline = metadata["deadline"]
            token = metadata["proposal_token"]
            entry = _Claim(
                child,
                spawn,
                pidfd,
                channel,
                envelope,
                process,
                token,
                credential,
                worker_id,
                instance_id,
                generation,
                deadline,
                metadata["decision"],
                metadata["size"],
                configuration=snapshot,
                message=message,
                state="ready" if resume_token is not None else "streaming",
                owner=self,
                allocation=self._allocation,
            )
            with self._lock:
                self._live()
                if self._current is not None:
                    raise ValueError("Claim unavailable")
                self._current = entry
                self._spawning = False
                timer = threading.Timer(max(0.0, deadline - _clock()), self._expire, args=(entry,))
                timer.daemon = True
                entry.timer = timer
                published = True
                try:
                    timer.start()
                except BaseException:
                    # start() can fail after creating the timer thread. Latch
                    # the coordinator until the original child is reaped.
                    self._poison()
                    self._expire(entry)
                    raise
            return entry
        except BaseException as error:
            if not isinstance(error, Exception):
                raise
            raise ClaimUnavailable("Claim unavailable") from None
        finally:
            if child_channel is not None:
                child_channel.close()
            if not published:
                if channel is not None:
                    channel.close()
                if envelope is not None:
                    envelope.close()
                self._discard_unpublished(child, pidfd, spawn)
                with self._lock:
                    self._spawning = False

    def stream(self, entry: _Claim) -> Iterator[bytes]:
        """Forward bounded chunks; only a fully read EXECUTE can be confirmed."""
        complete = False
        try:
            remaining = entry.size
            while remaining:
                with self._lock:
                    self._live()
                    if self._current is not entry or entry.state != "streaming":
                        raise ClaimUnavailable("Claim unavailable")
                    entry.authority.check_authority()
                    self._check_envelope(entry.envelope, entry=entry)
                    timeout = min(5.0, entry.deadline - _clock())
                    if timeout <= 0:
                        raise ClaimUnavailable("Claim unavailable")
                    entry.channel.settimeout(timeout)
                chunk = entry.channel.recv(min(65_536, remaining))
                if not chunk:
                    raise ClaimUnavailable("Claim unavailable")
                remaining -= len(chunk)
                if not remaining:
                    with self._lock:
                        self._live()
                        if self._current is not entry or entry.state != "streaming":
                            raise ClaimUnavailable("Claim unavailable")
                        entry.authority.check_authority()
                        self._check_envelope(entry.envelope, entry=entry)
                        if _clock() >= entry.deadline:
                            raise ClaimUnavailable("Claim unavailable")
                        if entry.decision == "EXECUTE":
                            entry.state = "ready"
                        complete = True
                yield chunk
        finally:
            if not complete or entry.decision != "EXECUTE":
                self._expire(entry)

    def finalize(
        self,
        *,
        token: str,
        worker_id: int,
        instance_id: UUID,
        generation: int,
        credential: str,
        instance_proof: str,
        request_deadline: float = math.inf,
        confirm_until_ns: int | None = None,
        trace: ClaimFinalizeTrace | None = None,
    ) -> str:
        trace = trace or ClaimFinalizeTrace()
        trace.phase = "slot_liveness"
        with self._lock:
            self._live()
            trace.phase = "prepared_slot_binding"
            entry = self._current
            if (
                entry is None
                or entry.state != "ready"
                or not hmac.compare_digest(entry.token, token)
                or entry.worker_id != worker_id
                or entry.instance_id != instance_id
                or entry.generation != generation
                or not hmac.compare_digest(entry.credential, credential)
            ):
                raise ClaimUnavailable("Claim unavailable")
            trace.phase = "prepared_authority"
            entry.authority.check_authority()
            trace.phase = "prepared_envelope"
            self._check_envelope(entry.envelope, entry=entry)
            now = _clock()
            trace.phase = "request_cutoff"
            input_cutoff = min(math.nextafter(now + 5.0, -math.inf), request_deadline)
            deadline = min(entry.deadline, input_cutoff)
            if (
                type(input_cutoff) is not float
                or not math.isfinite(input_cutoff)
                or input_cutoff <= now
            ):
                raise ClaimUnavailable("Claim unavailable")
            trace.phase = "prepared_deadline"
            timeout = deadline - now
            if timeout <= 0:
                raise ClaimUnavailable("Claim unavailable")
            entry.state = "finalizing"
            # Freeze before the child enters finalize, including its DB/IPC
            # work. Neither a later GET nor a renewal can restart this clock.
            entry.input_cutoff = input_cutoff
            entry.channel.settimeout(timeout)
        trace.phase = "child_commit_reply"
        try:
            command = {
                "op": "finalize",
                "instance_proof": instance_proof,
                "input_cutoff": input_cutoff,
            }
            if confirm_until_ns is not None:
                command["confirm_until_ns"] = confirm_until_ns
            _send_frame(entry.channel, command)
            response = _read_frame(entry.channel, deadline=deadline)
            if response.get("state") == "not_committed":
                # The child confirmed rollback. Record a bounded reason without
                # logging private frame fields or changing the Worker's proof contract.
                trace.record_rollback(response)
                trace.phase = (
                    "not_committed_stale_generation"
                    if response.get("reason") == "stale_generation"
                    else "not_committed"
                )
                raise ClaimUnavailable("Claim unavailable")
            saved: dict[str, object] | None = None
            recovered = False
            if response.get("state") == "candidate":
                saved = response
                completion = _claim_completion(
                    response,
                    state="candidate",
                    worker_id=worker_id,
                    instance_id=instance_id,
                    generation=generation,
                )
                deadline = min(deadline, completion[4])
                try:
                    response = _read_frame(entry.channel, deadline=deadline)
                except (OSError, ValueError):
                    recovered = True
                else:
                    committed = _claim_completion(
                        response,
                        state="committed",
                        worker_id=worker_id,
                        instance_id=instance_id,
                        generation=generation,
                    )
                    if any(
                        response[name] != saved[name]
                        for name in (
                            "candidate",
                            "action",
                            "execution_timeout_seconds",
                            "result_idle_until",
                            "confirmation_deadline",
                        )
                    ):
                        raise ClaimUnavailable("Claim unavailable")
                    completion = committed
            else:
                completion = _claim_completion(
                    response,
                    state="committed",
                    worker_id=worker_id,
                    instance_id=instance_id,
                    generation=generation,
                )
            candidate, action, execution_timeout, idle_until, confirmed_deadline = completion
            deadline = min(deadline, confirmed_deadline)
            entry.input_cutoff = min(input_cutoff, deadline)
            trace.phase = "observe_committed_candidate"
            if _clock() >= deadline:
                raise ClaimUnavailable("Claim unavailable")
            self._check_envelope(entry.envelope, entry=entry)
            proof = entry.authority.observe_attempt_candidate(
                candidate, credential, instance_proof, action, request_deadline=deadline
            )
            trace.phase = "authority_after_observation"
            entry.authority.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            if _clock() >= deadline:
                raise ClaimUnavailable("Claim unavailable")
            trace.phase = "child_handoff"
            if settings.control_ha_slot is None:
                if recovered:
                    raise ClaimUnavailable("Claim transport cleanup unconfirmed")
                self._retain_result_from_claim(
                    entry,
                    attempt_id=candidate.attempt_id,
                    execution_timeout=execution_timeout,
                    idle_until=idle_until,
                    confirm_until_ns=confirm_until_ns,
                )
            elif not self._expire(entry):
                raise ClaimUnavailable("Claim transport cleanup unconfirmed")
            trace.phase = "authority_before_response"
            entry.authority.check_authority()
            if _clock() >= deadline:
                raise ClaimUnavailable("Claim unavailable")
            return proof
        except BaseException as error:
            if not isinstance(error, Exception):
                raise
            logger.warning(
                "Control Claim finalize unavailable: phase=%s request_id=%s",
                trace.phase,
                trace.request_id,
            )
            raise ClaimUnavailable("Claim unavailable") from None
        finally:
            self._expire(entry)

    def _retain_result_from_claim(
        self,
        entry: _Claim,
        *,
        attempt_id: int,
        execution_timeout: object,
        idle_until: object,
        confirm_until_ns: int | None = None,
    ) -> None:
        """Transfer the exact child slot; idle retention grants no execution authority."""
        with self._lock:
            self._live()
            now = _clock()
            if (
                self._current is not entry
                or entry.state != "finalizing"
                or self._result is not None
                or type(attempt_id) is not int
                or not 0 < attempt_id < 2**63
                or now >= entry.deadline
                or type(execution_timeout) is not int
                or not 0 < execution_timeout <= 86_400
                or not isinstance(idle_until, (int, float))
                or not math.isfinite(idle_until)
                or not now < idle_until <= now + execution_timeout + 30
                or entry.process.poll() is not None
            ):
                raise ClaimUnavailable("result retention unavailable")
            entry.authority.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            entry.state = "closed"
            self._current = None
            if entry.timer is not None:
                entry.timer.cancel()
            retained = _Result(
                entry.process,
                entry.spawn,
                entry.pidfd,
                entry.channel,
                entry.envelope,
                entry.authority,
                float(idle_until),
                0,
                configuration=entry.configuration,
                pending_stage={
                    "operation": "stage",
                    "worker_id": entry.worker_id,
                    "attempt_id": attempt_id,
                    "credential": entry.credential,
                    "instance_id": str(entry.instance_id),
                    "generation": entry.generation,
                },
                retention_deadline=float(idle_until),
                owner=self,
                allocation=self._allocation,
                input_cutoff=entry.input_cutoff,
                claim_digest=hashlib.sha256(entry.token.encode()).digest(),
                confirm_until_ns=confirm_until_ns,
            )
            self._result = retained
            self._spawning = False
            timer = threading.Timer(
                max(0.0, float(idle_until) - _clock()), self.end_result, args=(retained,)
            )
            timer.daemon = True
            retained.timer = timer
            try:
                timer.start()
            except BaseException:
                self._poison()
                self.end_result(retained)
                raise

    def _discard_unpublished(
        self, process: subprocess.Popen[bytes] | None, pidfd: int | None, spawn: _Spawn | None
    ) -> bool:
        if process is None:
            if pidfd is not None:
                os.close(pidfd)
            return True
        try:
            if process.poll() is None:
                if pidfd is None:
                    raise ValueError("child identity unavailable")
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)  # type: ignore[attr-defined, unused-ignore]
            process.wait(timeout=_CHILD_REAP_TIMEOUT_SECONDS)
            if pidfd is not None:
                os.close(pidfd)
            if spawn is not None:
                spawn.release.set()
                if spawn.thread is None:
                    raise ValueError("child creator unavailable")
                spawn.thread.join(timeout=_CHILD_REAP_TIMEOUT_SECONDS)
                if spawn.thread.is_alive():
                    raise ValueError("child creator unavailable")
            return True
        except Exception:
            with self._lock:
                self._poison()
                self._unresolved.append((process, pidfd, spawn))
            return False

    def begin_input(
        self,
        process: ControlProcess,
        metadata: dict[str, object],
        *,
        request_deadline: float = math.inf,
    ) -> _Input:
        """Use the Claim child locally, or a bounded one-shot child on the receiving node."""
        if settings.control_ha_slot is not None:
            one_shot = self.begin_result(
                process,
                metadata={**metadata, "operation": "input"},
                body_bytes=0,
                request_deadline=request_deadline,
            )
            stream = _Input(one_shot, one_shot.deadline, 0)
            try:
                return self._input_reply(stream)
            except BaseException:
                if not stream.closed:
                    self.end_result(one_shot)
                raise
        with self._lock:
            self._live()
            entry = self._result
            if (
                self._closing
                or self._spawning
                or self._current is not None
                or entry is None
                or entry.closed
                or entry.input_active
                or entry.pending_stage is None
                or entry.pending_finalize is not None
                or entry.authority is not process
                or entry.retention_deadline is None
                or type(entry.input_cutoff) is not float
                or not math.isfinite(entry.input_cutoff)
                or _clock() >= entry.input_cutoff
                or any(
                    metadata.get(k) != v for k, v in entry.pending_stage.items() if k != "operation"
                )
            ):
                raise ClaimUnavailable("input unavailable")
            self._spawning = True
            entry.input_active = True
        stream_or_none: _Input | None = None
        try:
            process.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            bind = process._sessions.kw.get("bind")
            if not isinstance(bind, Engine) or entry.process.poll() is not None:
                raise ClaimUnavailable("input unavailable")
            configuration = _child_settings()
            configuration["database_url"] = bind.url.render_as_string(hide_password=False)
            if configuration != entry.configuration:
                raise ClaimUnavailable("input unavailable")
            control_instance, control_token, confirmed = process.claim_child_identity()
            deadline = min(
                entry.retention_deadline,
                confirmed,
                entry.input_cutoff,
                request_deadline,
                _clock() + 5.0,
            )
            stream_or_none = _Input(entry, deadline, 0)
            if deadline <= _clock():
                # No input command or file I/O has started. Preserve the
                # original Result owner for the known preparation failure.
                self._finish_input(stream_or_none)
                raise ClaimUnavailable("input unavailable")
            entry.channel.settimeout(max(0.001, deadline - _clock()))
            _send_frame(
                entry.channel,
                {
                    **metadata,
                    "operation": "input",
                    "settings": entry.configuration,
                    "control_instance": control_instance,
                    "control_token": control_token,
                    "control_deadline": deadline,
                },
            )
            return self._input_reply(stream_or_none)
        except BaseException:
            if stream_or_none is None or not stream_or_none.closed:
                self.end_result(entry)
            raise

    def _input_reply(self, stream: _Input) -> _Input:
        entry = stream.result
        reply = _read_frame(entry.channel)
        if reply == {"state": "input_rejected"}:
            self._finish_input(stream)
            raise ClaimUnavailable("input unavailable")
        size, child_deadline = reply.get("size"), reply.get("control_deadline")
        if (
            reply.get("state") != "input_ready"
            or set(reply)
            != (
                {"state", "size", "stream_id", "control_deadline"}
                | ({"closed"} if size == 0 else set())
            )
            or (size == 0 and reply.get("closed") is not True)
            or type(size) is not int
            or not 0 <= size <= 1024 * 1024
            or not isinstance(child_deadline, (int, float))
            or isinstance(child_deadline, bool)
            or not math.isfinite(child_deadline)
            or not _clock() < child_deadline <= stream.deadline
            or type(reply.get("stream_id")) is not str
            or str(UUID(reply["stream_id"])) != reply["stream_id"]
            or UUID(reply["stream_id"]).int == 0
        ):
            raise ClaimUnavailable("input unavailable")
        stream.size, stream.deadline = size, float(child_deadline)
        entry.authority.check_authority()
        self._check_envelope(entry.envelope, entry=entry)
        if _clock() >= stream.deadline:
            raise ClaimUnavailable("input unavailable")
        # An authenticated GET proves delivery of the Claim response. A late
        # retry must never reset this child's per-Attempt artifact history.
        with self._lock:
            entry.claim_digest = None
        if size == 0:
            self._finish_input(stream)
        return stream

    def _finish_input(self, stream: _Input) -> None:
        with self._lock:
            entry = stream.result
            if self._result is not entry or entry.closed or not entry.input_active:
                raise ClaimUnavailable("input unavailable")
            stream.closed = True
            entry.input_active = False
            self._spawning = False
        if entry.metadata.get("operation") == "input" and not self.end_result(entry):
            raise ClaimUnavailable("input close unverified")

    def read_input(self, stream: _Input) -> bytes:
        with stream.io_lock:
            if stream.closed:
                if stream.received == stream.size:
                    return b""
                raise ClaimUnavailable("input unavailable")
            entry = stream.result
            try:
                with self._lock:
                    self._live()
                    if (
                        self._result is not entry
                        or entry.closed
                        or stream.closed
                        or not entry.input_active
                    ):
                        raise ClaimUnavailable("input unavailable")
                    entry.authority.check_authority()
                    self._check_envelope(entry.envelope, entry=entry)
                    timeout = min(5.0, stream.deadline - _clock())
                    if timeout <= 0:
                        raise ClaimUnavailable("input unavailable")
                    entry.channel.settimeout(timeout)
                _send_frame(entry.channel, {"op": "read_input"})
                reply = _read_frame(entry.channel)
                if reply == {"state": "input_closed"}:
                    if stream.received != stream.size:
                        raise ClaimUnavailable("input unavailable")
                    self._finish_input(stream)
                    return b""
                if reply == {"state": "input_failed"}:
                    self._finish_input(stream)
                    raise ClaimUnavailable("input unavailable")
                count = reply.get("bytes")
                if (
                    set(reply)
                    != {"state", "bytes"} | ({"closed"} if reply.get("closed") is True else set())
                    or reply["state"] != "input_chunk"
                    or type(count) is not int
                    or not 0 < count <= 65_536
                    or stream.received + count > stream.size
                    or (stream.received + count == stream.size) != (reply.get("closed") is True)
                ):
                    raise ClaimUnavailable("input unavailable")
                data = _read_exact(entry.channel, count)
                stream.received += len(data)
                entry.authority.check_authority()
                self._check_envelope(entry.envelope, entry=entry)
                if reply.get("closed") is True:
                    self._finish_input(stream)
                return data
            except BaseException:
                if not stream.closed:
                    self.end_result(entry)
                raise

    def close_input(self, stream: _Input) -> None:
        if stream.closed:
            return
        if not stream.io_lock.acquire(timeout=max(0.0, min(5.0, stream.deadline - _clock()))):
            self.end_result(stream.result)
            return
        try:
            if stream.closed:
                return
            entry = stream.result
            entry.channel.settimeout(max(0.001, min(0.5, stream.deadline - _clock())))
            _send_frame(entry.channel, {"op": "cancel_input"})
            reply = _read_frame(entry.channel)
            if reply not in ({"state": "input_closed"}, {"state": "input_failed"}):
                raise ClaimUnavailable("input unavailable")
            self._finish_input(stream)
        except Exception:
            self.end_result(stream.result)
        finally:
            stream.io_lock.release()

    def begin_result(
        self,
        process: ControlProcess,
        *,
        metadata: dict[str, object],
        body_bytes: int,
        warm: _WarmChild | None = None,
        request_deadline: float = math.inf,
    ) -> _Result:
        """Reserve the same single child slot used by Claim and stream a result."""
        input_only = metadata.get("operation") == "input"
        with self._lock:
            self._live()
            existing = self._result
            if self._closing or self._spawning or self._current is not None:
                raise ClaimUnavailable("result unavailable")
            if existing is not None:
                incoming = dict(metadata)
                incoming.pop("receipt_nonce", None)
                expected = existing.pending_finalize
                if existing.pending_stage is not None:
                    expected = existing.pending_stage
                    incoming = {name: metadata.get(name) for name in expected}
                if (
                    input_only
                    or existing.closed
                    or existing.authority is not process
                    or expected is None
                    or type(body_bytes) is not int
                    or not 0 < body_bytes <= settings.worker_v4_claim_child_address_space_bytes
                    or (existing.pending_stage is None and body_bytes != existing.size)
                    or not hmac.compare_digest(
                        json.dumps(incoming, sort_keys=True, separators=(",", ":")).encode(),
                        json.dumps(expected, sort_keys=True, separators=(",", ":")).encode(),
                    )
                ):
                    raise ClaimUnavailable("result unavailable")
                existing.pending_finalize = None
                existing.pending_stage = None
                existing.claim_digest = None
                existing.metadata = dict(metadata)
                existing.size = body_bytes
                existing.sent = 0
            self._spawning = True
        if existing is not None:
            return self._resume_result(existing, metadata, request_deadline)
        channel = child_channel = None
        child = spawn = None
        pidfd = None
        envelope = None
        published = False
        preparation = _ResultPreparation(request_deadline, _ResultPreparation.sample_clock())
        deadline: float | None = None
        try:
            process.check_authority()
            address_space = settings.worker_v4_claim_child_address_space_bytes
            if type(body_bytes) is not int or (
                (body_bytes != 0 or settings.control_ha_slot is None)
                if input_only
                else not 0 < body_bytes <= address_space
            ):
                raise ValueError("result unavailable")
            envelope = self._open_envelope(child_address_space_bytes=address_space)
            control_instance, control_token, confirmed_deadline = process.claim_child_identity()
            lifetime_deadline = min(
                confirmed_deadline,
                math.nextafter(_clock() + (5.0 if input_only else 25.0), -math.inf),
            )
            deadline = min(lifetime_deadline, request_deadline)
            if deadline <= _clock():
                raise ValueError("result unavailable")
            bind = process._sessions.kw.get("bind")
            if not isinstance(bind, Engine):
                raise ValueError("result unavailable")
            snapshot = _child_settings()
            if snapshot["worker_v4_claim_child_address_space_bytes"] != address_space:
                raise ValueError("result unavailable")
            snapshot["database_url"] = bind.url.render_as_string(hide_password=False)
            preparation.phase = "preload_take"
            preparation.path = "preload_wait" if warm is not None else "cold"
            prepared = (
                warm.take(deadline, handoff_after=V4_RESULT_REQUEST_SECONDS)
                if warm is not None
                else None
            )
            preparation.transport_started = preparation.sample_clock()
            if prepared is None:
                preparation.phase = "cold_spawn"
                preparation.path = "cold" if warm is None else "cold_after_preload"
                self._live()
                channel, child_channel = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                channel.settimeout(min(V4_RESULT_REQUEST_SECONDS, deadline - _clock()))
                owned_child, child_channel = child_channel, None
                spawn, child = self._spawn_child(
                    owned_child,
                    deadline,
                    address_space,
                    module="dlr.control.services.result_child_v4",
                )
                pidfd = os.pidfd_open(child.pid, 0)  # type: ignore[attr-defined, unused-ignore]
                if _read_exact(channel, 1) != b"R":
                    raise ValueError("result child unavailable")
            else:
                preparation.phase = "preload_transfer"
                preparation.path = "preload"
                channel, spawn, child, pidfd = (
                    prepared.channel,
                    prepared.spawn,
                    prepared.process,
                    prepared.pidfd,
                )
                channel.settimeout(min(V4_RESULT_REQUEST_SECONDS, deadline - _clock()))
                channel.sendall(b"T")
                if _read_exact(channel, 1) != b"G":
                    raise ValueError("result child handoff unavailable")
            preparation.transport_ready = preparation.sample_clock()
            preparation.phase = "configure_child"
            channel.settimeout(min(V4_RESULT_REQUEST_SECONDS, deadline - _clock()))
            if spawn.thread is None or not spawn.thread.is_alive() or child.poll() is not None:
                raise ValueError("result child unavailable")
            self._check_envelope(envelope)
            process.check_authority()
            _send_frame(
                channel,
                {
                    **metadata,
                    "settings": snapshot,
                    "control_instance": control_instance,
                    "control_token": control_token,
                    "control_deadline": deadline,
                    "body_bytes": body_bytes,
                    **(
                        {"idle_until": lifetime_deadline}
                        if metadata.get("operation") == "stage"
                        else {}
                    ),
                },
            )
            del control_token
            preparation.wait_ready(channel)
            self._check_envelope(envelope)
            process.check_authority()
            entry = _Result(
                child,
                spawn,
                pidfd,
                channel,
                envelope,
                process,
                deadline,
                body_bytes,
                metadata=dict(metadata),
                configuration=snapshot,
                lifetime_deadline=lifetime_deadline,
                owner=self,
                allocation=self._allocation,
                input_active=input_only,
                preparation_path=preparation.path,
            )
            with self._lock:
                self._live()
                if self._result is not None or self._current is not None:
                    raise ValueError("result unavailable")
                self._result = entry
                timer = threading.Timer(
                    max(0.0, deadline - _clock()), self.end_result, args=(entry,)
                )
                timer.daemon = True
                entry.timer = timer
                published = True
                try:
                    timer.start()
                except BaseException:
                    self._poison()
                    self.end_result(entry)
                    raise
            preparation.report(metadata, deadline, preparation.sample_clock())
            return entry
        except BaseException as error:
            if not isinstance(error, Exception):
                raise
            preparation.report(metadata, deadline, preparation.sample_clock(), error)
            raise ClaimUnavailable("result unavailable") from None
        finally:
            if child_channel is not None:
                child_channel.close()
            if not published:
                if channel is not None:
                    channel.close()
                if envelope is not None:
                    envelope.close()
                self._discard_unpublished(child, pidfd, spawn)
                with self._lock:
                    self._spawning = False

    def _resume_result(
        self, entry: _Result, metadata: dict[str, object], request_deadline: float
    ) -> _Result:
        """End idle retention with fresh authority; never extend an intent deadline."""
        preparation = _ResultPreparation(
            request_deadline, _ResultPreparation.sample_clock(), path="retained"
        )
        deadline = None
        try:
            entry.authority.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            bind = entry.authority._sessions.kw.get("bind")
            if not isinstance(bind, Engine):
                raise ValueError("result unavailable")
            configuration = _child_settings()
            configuration["database_url"] = bind.url.render_as_string(hide_password=False)
            if configuration != entry.configuration or entry.process.poll() is not None:
                raise ValueError("result unavailable")
            control_instance, control_token, confirmed = entry.authority.claim_child_identity()
            entry.deadline = min(entry.deadline, request_deadline)
            if entry.retention_deadline is not None:
                # The child was only idle while business ran. This operation
                # gets a fresh, separately confirmed Control deadline, capped
                # by its original bounded resource lifetime.
                with self._lock:
                    if self._result is not entry or entry.closed:
                        raise ValueError("result unavailable")
                    entry.deadline = min(
                        entry.retention_deadline,
                        confirmed,
                        request_deadline,
                        math.nextafter(_clock() + 25, -math.inf),
                    )
                    if entry.timer is not None:
                        entry.timer.cancel()
                    timer = threading.Timer(
                        max(0.0, entry.deadline - _clock()), self.end_result, args=(entry,)
                    )
                    timer.daemon = True
                    entry.timer = timer
                    try:
                        timer.start()
                    except BaseException:
                        self._poison()
                        raise
            deadline = entry.deadline
            timeout = min(V4_RESULT_REQUEST_SECONDS, deadline - _clock())
            if timeout <= 0:
                raise ValueError("result unavailable")
            preparation.phase = "configure_child"
            entry.channel.settimeout(timeout)
            _send_frame(
                entry.channel,
                {
                    **metadata,
                    "settings": configuration,
                    "control_instance": control_instance,
                    "control_token": control_token,
                    "control_deadline": entry.deadline,
                    "body_bytes": entry.size,
                    **(
                        {
                            "idle_until": min(
                                entry.retention_deadline,
                                entry.lifetime_deadline,
                            )
                        }
                        if metadata.get("operation") == "stage"
                        and entry.retention_deadline is not None
                        else {}
                    ),
                },
            )
            preparation.wait_ready(entry.channel)
            entry.preparation_path = preparation.path
            with self._lock:
                self._live()
                if self._result is not entry or entry.closed or _clock() >= entry.deadline:
                    raise ValueError("result unavailable")
                entry.authority.check_authority()
                self._check_envelope(entry.envelope, entry=entry)
            preparation.report(metadata, deadline, preparation.sample_clock())
            return entry
        except BaseException as error:
            failed_at = preparation.sample_clock()
            self.end_result(entry)
            if not isinstance(error, Exception):
                raise
            preparation.report(metadata, deadline, failed_at, error)
            raise ClaimUnavailable("result unavailable") from None

    def send_result(self, entry: _Result, data: bytes) -> None:
        with self._lock:
            self._live()
            if (
                self._result is not entry
                or entry.closed
                or type(data) is not bytes
                or len(data) > 65_536
                or entry.sent + len(data) > entry.size
            ):
                raise ClaimUnavailable("result unavailable")
            entry.authority.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            timeout = min(V4_RESULT_REQUEST_SECONDS, entry.deadline - _clock())
            if timeout <= 0:
                raise ClaimUnavailable("result unavailable")
            entry.channel.settimeout(timeout)
        entry.channel.sendall(data)
        with self._lock:
            self._live()
            if self._result is not entry or entry.closed:
                raise ClaimUnavailable("result unavailable")
            entry.sent += len(data)

    def finish_result(self, entry: _Result) -> dict[str, object]:
        with self._lock:
            self._live()
            if self._result is not entry or entry.closed or entry.sent != entry.size:
                raise ClaimUnavailable("result unavailable")
            entry.authority.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            timeout = min(V4_RESULT_REQUEST_SECONDS, entry.deadline - _clock())
            if timeout <= 0:
                raise ClaimUnavailable("result unavailable")
            entry.channel.settimeout(timeout)
        retained = False
        try:
            response = _read_frame(entry.channel)
            logger.info(
                "result coordinator response received: operation=%s worker_id=%s attempt_id=%s "
                "remaining_ms=%s",
                entry.metadata.get("operation"),
                entry.metadata.get("worker_id"),
                entry.metadata.get("attempt_id"),
                round((entry.deadline - _clock()) * 1000),
            )
            entry.authority.check_authority()
            self._check_envelope(entry.envelope, entry=entry)
            if entry.metadata.get("operation") == "stage":
                if (
                    set(response) != {"intent_id", "result_proof"}
                    or type(response["intent_id"]) is not str
                    or type(response["result_proof"]) is not str
                    or (settings.control_ha_slot is None and entry.process.poll() is not None)
                ):
                    raise ClaimUnavailable("result unavailable")
                recycle = False
                with self._lock:
                    self._live()
                    if self._result is not entry or entry.closed or _clock() >= entry.deadline:
                        raise ClaimUnavailable("result unavailable")
                    if settings.control_ha_slot is not None:
                        recycle = True
                    else:
                        entry.pending_finalize = {
                            **entry.metadata,
                            "operation": "finalize",
                            "intent_id": response["intent_id"],
                            "result_proof": response["result_proof"],
                        }
                        entry.retention_deadline = min(
                            entry.lifetime_deadline,
                            entry.retention_deadline
                            if entry.retention_deadline is not None
                            else math.inf,
                        )
                        if (
                            not math.isfinite(entry.retention_deadline)
                            or _clock() >= entry.retention_deadline
                        ):
                            raise ClaimUnavailable("result unavailable")
                        if entry.timer is not None:
                            entry.timer.cancel()
                        timer = threading.Timer(
                            max(0.0, entry.retention_deadline - _clock()),
                            self.end_result,
                            args=(entry,),
                        )
                        timer.daemon = True
                        entry.timer = timer
                        try:
                            timer.start()
                        except BaseException:
                            self._poison()
                            raise
                        self._spawning = False
                if recycle and not self.end_result(entry):
                    raise ClaimUnavailable("result cleanup unavailable")
            elif _clock() >= entry.deadline or not self.end_result(entry):
                raise ClaimUnavailable("result unavailable")
            entry.authority.check_authority()
            if _clock() >= entry.deadline:
                raise ClaimUnavailable("result unavailable")
            retained = (
                entry.metadata.get("operation") == "stage" and settings.control_ha_slot is None
            )
            return response
        finally:
            if not retained:
                self.end_result(entry)

    def end_result(self, entry: _Result) -> bool:
        with self._lock:
            if self._result is not entry or entry.closed:
                return False
            if entry.input_active and entry.metadata.get("operation") != "input":
                # A lost read/HTTP scope is not proof that its actual I/O
                # ended. Keep this allocation unavailable, even after reap.
                self._poison()
                self._unresolved.append(entry)
            entry.closed = True
            self._result = None
            self._closing = True
            if entry.timer is not None:
                entry.timer.cancel()
        try:
            with suppress(OSError):
                entry.channel.shutdown(socket.SHUT_RDWR)
            entry.channel.close()
            entry.envelope.close()
            # A one-shot reader has no retained Attempt interpreter. Its
            # pidfd/reap boundary proves that its file descriptors are gone.
            reaped = self._discard_unpublished(entry.process, entry.pidfd, entry.spawn)
            logger.info(
                "result coordinator child reaped: operation=%s worker_id=%s "
                "attempt_id=%s reaped=%s",
                entry.metadata.get("operation"),
                entry.metadata.get("worker_id"),
                entry.metadata.get("attempt_id"),
                reaped,
            )
            return reaped
        except BaseException:
            self._poison()
            with self._lock:
                self._unresolved.append(entry)
            with suppress(Exception):
                self._discard_unpublished(entry.process, entry.pidfd, entry.spawn)
            raise
        finally:
            with self._reap_finished:
                self._spawning = False
                self._closing = False
                self._reap_finished.notify_all()
            self._notify_idle()

    def _expire(self, entry: _Claim) -> bool:
        with self._lock:
            if self._current is not entry or entry.state == "closed":
                return False
            entry.state = "closed"
            self._current = None
            self._closing = True
            if entry.timer is not None:
                entry.timer.cancel()
        try:
            with suppress(OSError):
                entry.channel.shutdown(socket.SHUT_RDWR)
            entry.channel.close()
            entry.envelope.close()
            return self._discard_unpublished(entry.process, entry.pidfd, entry.spawn)
        except BaseException:
            self._poison()
            with self._lock:
                self._unresolved.append(entry)
            with suppress(Exception):
                self._discard_unpublished(entry.process, entry.pidfd, entry.spawn)
            raise
        finally:
            with self._reap_finished:
                self._closing = False
                self._reap_finished.notify_all()
            self._notify_idle()

    def close(self) -> None:
        with self._lock:
            self._poison()
            entry = self._current
            result = self._result
        if entry is not None:
            self._expire(entry)
        if result is not None:
            self.end_result(result)


class ClaimCapacityBusy(ClaimUnavailable):
    """This prepare has not spawned or opened a Claim transaction."""


class ClaimCoordinator:
    """A fixed registry; no IO or child waits under its allocation lock.

    Slots include retained results and closing/unknown children. Slot objects
    are allocated once, independent of the Worker catalog or request count.
    """

    def __init__(self) -> None:
        limit = settings.worker_v4_control_slots
        if type(limit) is not int or limit not in {1, 2}:
            raise ClaimUnavailable("Control slot limit unavailable")
        self._pid = os.getpid()
        self._limit = limit
        self._address_space = settings.worker_v4_claim_child_address_space_bytes
        self._lock = threading.Lock()
        self._drained = threading.Condition(self._lock)
        self._resource_lock = threading.Lock()
        self._envelope: ClaimEnvelope | None = None
        self._poisoned = threading.Event()
        self._shutdown_failures: list[BaseException] = []
        self._slots = tuple(_ClaimSlot(self) for _ in range(limit))
        self._warm: _WarmChild | None = None
        self._claim_warm: _WarmChild | None = None
        self._result_demand: tuple[int, int, bytes] | None = None

    def anticipate_result(
        self, process: ControlProcess, *, observed: tuple[int, int, str, str] | None = None
    ) -> None:
        """Use at most one free slot in response to an observed, active Attempt."""
        demand = (
            (observed[0], observed[1], _demand_digest(observed[2], observed[3]))
            if observed is not None
            else None
        )
        with self._lock:
            if demand is not None:
                self._result_demand = demand
                if self._warm is not None and not self._warm.allocated:
                    self._warm.refill = (process, _clock() + IDLE_SECONDS)
            self._anticipate_locked(process, kind="result")

    def _anticipate_observed_result(
        self, process: ControlProcess, metadata: dict[str, object]
    ) -> None:
        with self._lock:
            if _matches_result_demand(self._result_demand, metadata):
                self._anticipate_locked(process, kind="result")

    def anticipate_claim(self, process: ControlProcess) -> None:
        with self._lock:
            self._anticipate_locked(process, kind="claim")

    def _anticipate_locked(
        self, process: ControlProcess, *, kind: Literal["claim", "result"]
    ) -> None:
        if (
            sys.platform != "linux"
            or self._limit != 2
            or settings.control_ha_slot not in {"a", "b"}
        ):
            return
        try:
            self._live()
        except ClaimUnavailable:
            return
        current = self._claim_warm if kind == "claim" else self._warm
        if current is not None:
            return
        reserved = {item.slot for item in (self._warm, self._claim_warm) if item is not None}
        slot = next(
            (item for item in self._slots if item._worker_id is None and item not in reserved),
            None,
        )
        if slot is None:
            return
        warm = _WarmChild(self, slot, kind=kind)
        if kind == "claim":
            self._claim_warm = warm
        else:
            self._warm = warm
        try:
            threading.Thread(
                target=warm.run,
                args=(process,),
                name=f"dlr-{kind}-preload",
                daemon=True,
            ).start()
        except BaseException as error:
            # run() cannot pass its initial allocation check until
            # this lock is released. An uncertain launch owns no PID.
            if kind == "claim":
                self._claim_warm = None
            else:
                self._warm = None
            if not isinstance(error, RuntimeError):
                raise

    def _warm_finished(self, warm: _WarmChild) -> None:
        process = None
        demand = None
        with self._lock:
            if warm.kind == "claim":
                if self._claim_warm is warm:
                    self._claim_warm = None
            elif self._warm is warm:
                self._warm = None
                refill = warm.refill
                if (
                    warm.expired_idle
                    and warm.reaped
                    and not warm.allocated
                    and refill is not None
                    and self._result_demand is not None
                    and _clock() < refill[1]
                ):
                    # Reserve only after physical reap, before another borrower can
                    # take the slot. The successor starts with no refill request.
                    self._anticipate_locked(refill[0], kind="result")
            if warm.process is not None and settings.control_ha_slot is not None:
                process = warm.process
                demand = self._result_demand
        warm.slot._notify_idle()
        if process is None or demand is None:
            return
        if not warm.transferred and (
            not warm.reaped or (warm.kind == "result" and not warm.expired_idle)
        ):
            return
        active = False
        for slot in self._slots:
            with slot._lock:
                result = slot._result
                active = (
                    result is not None
                    and not result.closed
                    and _clock() < result.deadline
                    and result.metadata.get("operation") == "stage"
                    and _matches_result_demand(demand, result.metadata)
                )
                if active:
                    break
        if active:
            with self._lock:
                if self._result_demand == demand:
                    self._anticipate_locked(process, kind="result")

    def _live(self) -> None:
        if (
            self._pid != os.getpid()
            or self._poisoned.is_set()
            or type(settings.worker_v4_control_slots) is not int
            or settings.worker_v4_control_slots != self._limit
            or settings.worker_v4_claim_child_address_space_bytes != self._address_space
        ):
            raise ClaimUnavailable("Claim unavailable")

    def _check_resources(self, process: ControlProcess) -> None:
        self._live()
        process.check_authority()
        try:
            with self._resource_lock:
                if self._envelope is None:
                    self._envelope = ClaimEnvelope.open(
                        child_address_space_bytes=self._address_space
                    )
                self._envelope.check()
        except Exception:
            self._poisoned.set()
            raise ClaimUnavailable("Control resources unavailable") from None
        process.check_authority()
        self._live()

    @contextmanager
    def _borrow(
        self,
        worker_id: object,
        *,
        existing: bool,
        result: bool = False,
        deadline: float = math.inf,
        replace: _Claim | None = None,
    ) -> Iterator[tuple[_ClaimSlot, _WarmChild | None]]:
        if type(worker_id) is not int or not 0 < worker_id < 2**63:
            raise ClaimUnavailable("Claim unavailable")
        recycle = None
        with self._lock:
            self._live()
            warm = self._claim_warm if not result else self._warm
            warms = tuple(item for item in (self._warm, self._claim_warm) if item is not None)
            attached = None
            slot = next((item for item in self._slots if item._worker_id == worker_id), None)
            if slot is not None:
                if existing:
                    if any(item.slot is slot and item.allocated for item in warms):
                        raise ClaimCapacityBusy("Control transport busy")
                else:
                    if (
                        replace is None
                        or slot._calls
                        or any(item.slot is slot and item.allocated for item in warms)
                    ):
                        raise ClaimCapacityBusy("Control transport busy")
                    with slot._lock:
                        if (
                            slot._closing
                            or slot._spawning
                            or slot._result is not None
                            or slot._current is not replace
                            or replace.state != "ready"
                        ):
                            raise ClaimCapacityBusy("Control transport busy")
                        # Claim finalize checks this state under the same lock.
                        replace.state = "recycling"
                        recycle = replace
            else:
                free = [item for item in self._slots if item._worker_id is None]
                if warm is not None and warm.slot in free and not warm.allocated:
                    attached = warm
                    warm.allocated = True
                    slot = warm.slot
                else:
                    reserved = {item.slot for item in warms}
                    slot = next((item for item in free if item not in reserved), None)
                    if slot is None:
                        other = next(
                            (
                                item
                                for item in warms
                                if item is not warm and not item.allocated and item.slot in free
                            ),
                            None,
                        )
                        if other is not None:
                            attached = other
                            other.allocated = True
                            slot = other.slot
                if slot is None:
                    raise ClaimCapacityBusy("Control transport busy")
                slot._worker_id = worker_id
                slot._allocation += 1
            slot._calls += 1
        try:
            if recycle is not None:
                if not slot._expire(recycle):
                    raise ClaimUnavailable("Claim unavailable")
                self._live()
            if attached is not None and attached.kind != ("result" if result else "claim"):
                attached.retire(min(deadline, _clock() + 5.0))
                attached = None
                self._live()
            yield slot, attached
        finally:
            try:
                if attached is not None:
                    attached.cancel()
            finally:
                self._return(slot)

    def _entry_slot(self, entry: _Claim | _Result) -> _ClaimSlot:
        with self._lock:
            slot = entry.owner
            if (
                slot not in self._slots
                or slot is None
                or slot._allocation != entry.allocation
                or slot._worker_id is None
            ):
                raise ClaimUnavailable("Claim unavailable")
            slot._calls += 1
            return slot

    def _return(self, slot: _ClaimSlot) -> None:
        with self._drained:
            slot._calls -= 1
            self._drained.notify_all()
        slot._notify_idle()

    def _release_idle(self, slot: _ClaimSlot, allocation: int) -> None:
        with self._lock, slot._lock:
            if any(
                item is not None and item.slot is slot and item.allocated
                for item in (self._warm, self._claim_warm)
            ):
                return
            if (
                slot._current
                or slot._result
                or slot._spawning
                or slot._closing
                or slot._unresolved
                or slot._poisoned
            ):
                return
            if slot._allocation == allocation and slot._calls == 0 and not self._poisoned.is_set():
                slot._worker_id = None

    def prepare(
        self,
        process: ControlProcess,
        *,
        worker_id: int,
        instance_id: UUID,
        generation: int,
        credential: str,
        instance_proof: str,
        message: DispatchMessage,
        wire_budget: int,
    ) -> _Claim:
        deadline = math.nextafter(_clock() + 25.0, -math.inf)
        self._check_resources(process)
        with self._lock:
            slot = next((item for item in self._slots if item._worker_id == worker_id), None)
            replace = None
            if slot is not None:
                with slot._lock:
                    entry = slot._current
                    if (
                        entry is None
                        or entry.state != "ready"
                        or entry.message != message
                        or entry.instance_id != instance_id
                        or entry.generation != generation
                        or not hmac.compare_digest(entry.credential, credential)
                    ):
                        raise ClaimCapacityBusy("Control transport busy")
                    replace = entry
        if replace is not None:
            # Authenticate before retiring any ready child. Re-check its identity
            # and atomically exclude finalize inside _borrow after releasing DB locks.
            with process._sessions() as session:
                fence = process.worker_fence(session)
                validate_current_proof(
                    session,
                    worker_id=worker_id,
                    credential=credential,
                    instance_id=instance_id,
                    generation=generation,
                    token=instance_proof,
                    authority=process.worker_proof_authority(session),
                )
                fence.check()
        with self._borrow(worker_id, existing=False, deadline=deadline, replace=replace) as (
            slot,
            warm,
        ):
            return slot.prepare(
                process,
                worker_id=worker_id,
                instance_id=instance_id,
                generation=generation,
                credential=credential,
                instance_proof=instance_proof,
                message=message,
                wire_budget=wire_budget,
                request_deadline=deadline,
                warm=warm,
            )

    def stream(self, entry: _Claim) -> Iterator[bytes]:
        slot = self._entry_slot(entry)
        try:
            yield from slot.stream(entry)
        finally:
            self._return(slot)

    def finalize(
        self,
        *,
        token: str,
        worker_id: int,
        instance_id: UUID,
        generation: int,
        credential: str,
        instance_proof: str,
        process: ControlProcess | None = None,
        request_deadline: float = math.inf,
        confirm_until_ns: int | None = None,
        trace: ClaimFinalizeTrace | None = None,
    ) -> str:
        trace = trace or ClaimFinalizeTrace()
        trace.phase = "select_slot"
        with self._lock:
            self._live()
            slot = next((item for item in self._slots if item._worker_id == worker_id), None)
            if slot is not None:
                slot._calls += 1
        if slot is not None:
            trace.path = "retained"
            try:
                with slot._lock:
                    retained = slot._result
                if retained is None:
                    return slot.finalize(
                        token=token,
                        worker_id=worker_id,
                        instance_id=instance_id,
                        generation=generation,
                        credential=credential,
                        instance_proof=instance_proof,
                        request_deadline=request_deadline,
                        confirm_until_ns=confirm_until_ns,
                        trace=trace,
                    )
                # The first response may have been lost after the single-node
                # handoff. Authenticate before exchanging its idle interpreter
                # for a DB resume. The DB rechecks the original committed offer,
                # including cancellation, capabilities, secrets and both cutoffs.
                trace.phase = "authenticate_readback"
                if (
                    process is None
                    or retained.authority is not process
                    or retained.confirm_until_ns != confirm_until_ns
                    or settings.control_ha_slot is not None
                    or retained.claim_digest is None
                    or not hmac.compare_digest(
                        retained.claim_digest, hashlib.sha256(token.encode()).digest()
                    )
                    or retained.input_cutoff is None
                ):
                    raise ClaimUnavailable("Claim unavailable")
                request_deadline = min(request_deadline, retained.input_cutoff)
                if _clock() >= request_deadline:
                    raise ClaimUnavailable("Claim unavailable")
                with process._sessions() as session:
                    fence = process.worker_fence(session, request_deadline=request_deadline)
                    validate_current_proof(
                        session,
                        worker_id=worker_id,
                        instance_id=instance_id,
                        generation=generation,
                        credential=credential,
                        token=instance_proof,
                        authority=process.worker_proof_authority(
                            session, request_deadline=request_deadline
                        ),
                    )
                    fence.check()
                with slot._lock:
                    binding = retained.pending_stage
                    if (
                        slot._result is not retained
                        or slot._closing
                        or slot._spawning
                        or retained.closed
                        or retained.input_active
                        or retained.claim_digest is None
                        or binding is None
                        or binding.get("worker_id") != worker_id
                        or binding.get("instance_id") != str(instance_id)
                        or binding.get("generation") != generation
                        or binding.get("credential") != credential
                        or _clock() >= request_deadline
                    ):
                        raise ClaimUnavailable("Claim unavailable")
                    slot._spawning = True
                if not slot.end_result(retained):
                    raise ClaimUnavailable("Claim transport cleanup unconfirmed")
            finally:
                self._return(slot)
        trace.path = "resume"
        trace.phase = "resume_process"
        if process is None:
            raise ClaimUnavailable("Claim unavailable")
        deadline = min(math.nextafter(_clock() + 5.0, -math.inf), request_deadline)
        trace.phase = "resume_resources"
        self._check_resources(process)
        trace.phase = "resume_borrow"
        with self._borrow(worker_id, existing=False, deadline=deadline) as (slot, warm):
            # The admitted child binds the token to its original Worker, message,
            # deadline and wire digest. No business payload crosses this channel.
            trace.phase = "resume_prepare"
            slot.prepare(
                process,
                worker_id=worker_id,
                instance_id=instance_id,
                generation=generation,
                credential=credential,
                instance_proof=instance_proof,
                message=None,
                wire_budget=None,
                request_deadline=deadline,
                resume_token=token,
                warm=warm,
            )
            return slot.finalize(
                token=token,
                worker_id=worker_id,
                instance_id=instance_id,
                generation=generation,
                credential=credential,
                instance_proof=instance_proof,
                request_deadline=request_deadline,
                confirm_until_ns=confirm_until_ns,
                trace=trace,
            )

    def begin_result(
        self,
        process: ControlProcess,
        *,
        metadata: dict[str, object],
        body_bytes: int,
        request_deadline: float = math.inf,
    ) -> _Result:
        deadline = min(
            math.nextafter(_clock() + 25.0, -math.inf),
            request_deadline,
        )
        self._check_resources(process)
        with self._borrow(
            metadata.get("worker_id"), existing=True, result=True, deadline=deadline
        ) as (slot, warm):
            entry = slot.begin_result(
                process,
                metadata=metadata,
                body_bytes=body_bytes,
                warm=warm,
                request_deadline=deadline,
            )
        if settings.control_ha_slot is not None and entry.metadata.get("operation") == "stage":
            with self._lock:
                observed = _matches_result_demand(self._result_demand, entry.metadata)
                claim_warm = self._claim_warm
                can_retire = observed and claim_warm is not None and not claim_warm.allocated
            if can_retire:
                assert claim_warm is not None
                claim_warm.retire(deadline)
            self._anticipate_observed_result(process, entry.metadata)
        return entry

    def begin_input(self, process: ControlProcess, *, metadata: dict[str, object]) -> _Input:
        deadline = math.nextafter(_clock() + 5.0, -math.inf)
        self._check_resources(process)
        with self._borrow(metadata.get("worker_id"), existing=True, deadline=deadline) as (
            slot,
            warm,
        ):
            # Input uses a one-shot child in HA. The borrowed slot must be
            # physically empty before that interpreter can start.
            if warm is not None:
                warm.retire(deadline)
                self._live()
            return slot.begin_input(process, metadata, request_deadline=deadline)

    def read_input(self, entry: _Input) -> bytes:
        if entry.closed and entry.received == entry.size:
            return b""
        slot = self._entry_slot(entry.result)
        try:
            return slot.read_input(entry)
        finally:
            self._return(slot)

    def close_input(self, entry: _Input) -> None:
        if entry.closed:
            return
        slot = self._entry_slot(entry.result)
        try:
            slot.close_input(entry)
        finally:
            self._return(slot)

    def send_result(self, entry: _Result, data: bytes) -> None:
        slot = self._entry_slot(entry)
        try:
            slot.send_result(entry, data)
        finally:
            self._return(slot)

    def finish_result(self, entry: _Result) -> dict[str, object]:
        slot = self._entry_slot(entry)
        try:
            response = slot.finish_result(entry)
        finally:
            self._return(slot)
        if entry.metadata.get("operation") == "finalize":
            with self._lock:
                if _matches_result_demand(self._result_demand, entry.metadata):
                    self._result_demand = None
        return response

    def end_result(self, entry: _Result) -> bool:
        try:
            slot = self._entry_slot(entry)
        except ClaimUnavailable:
            return False
        try:
            return slot.end_result(entry)
        finally:
            if entry.metadata.get("operation") == "finalize":
                with self._lock:
                    if _matches_result_demand(self._result_demand, entry.metadata):
                        self._result_demand = None
            self._return(slot)

    def close(self) -> None:
        self._poisoned.set()
        failures: list[BaseException] = []
        closed_slots = []
        with self._lock:
            warms = tuple(item for item in (self._warm, self._claim_warm) if item is not None)
        for warm in warms:
            try:
                warm.retire(_clock() + 5.0)
            except BaseException as error:
                failures.append(error)
        for slot in self._slots:
            try:
                slot.close()
            except BaseException as error:
                failures.append(error)
            else:
                closed_slots.append(slot)
        # A handoff may own a real pidfd between take() and publication in
        # _result. Its original request owns reap and wakes this waiter.
        drain_deadline = time.monotonic() + 5
        with self._drained:
            if not self._drained.wait_for(lambda: all(s._calls == 0 for s in self._slots), 5):
                failures.append(ClaimUnavailable("Control child handoff still in progress"))
        for slot in closed_slots:
            # Timers reap outside the registry's request count.
            with slot._reap_finished:
                while slot._closing:
                    remaining = drain_deadline - time.monotonic()
                    if remaining <= 0:
                        failures.append(ClaimUnavailable("Control child reap still in progress"))
                        break
                    slot._reap_finished.wait(remaining)
                if slot._unresolved:
                    failures.append(ClaimUnavailable("Control child cleanup unconfirmed"))
        with self._resource_lock:
            if self._envelope is not None:
                try:
                    self._envelope.close()
                except BaseException as error:
                    failures.append(error)
        self._shutdown_failures.extend(failures)
        if failures:
            # Retain the objects/errors and report an incomplete shutdown, but
            # let the app stop its Control authority and other resources too.
            logger.error("Control transport shutdown incomplete: failures=%d", len(failures))
            for failure in failures:
                if not isinstance(failure, Exception):
                    raise failure
