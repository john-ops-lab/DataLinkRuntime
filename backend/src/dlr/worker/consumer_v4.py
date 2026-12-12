"""Single-slot fixed-Worker RabbitMQ consumer with explicit settlement."""

from __future__ import annotations

import hashlib
import logging
import queue
import re
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

import pika

from dlr.common.dispatch_protocol import DispatchMessage, deserialize_dispatch_message
from dlr.common.worker_languages_v4 import valid_capabilities
from dlr.worker import (
    broker_config_v4,
    cgroup_namespace,
    claim_disposition_v4,
    claim_preparation_v4,
    cleanup_execution_v4,
    execution_supervision_v4,
    result_exchange_v4,
    sandbox,
)
from dlr.worker.lease_session_v4 import WorkerLeaseSession

_Outcome = Literal["ack", "reject", "retry", "unknown"]
_DeliveryResult = _Outcome | claim_disposition_v4.StaleDispatchReceipt
_MAX_DISPATCH_BYTES = 16_384
_MAX_DISPOSITION_HINTS = 32
logger = logging.getLogger("dlr.worker.v4.consumer")
_WAIT_REASONS = frozenset(
    {
        "worker_not_ready",
        "worker_recovery_unverified",
        "worker_task_capability_unavailable",
        "claim_response_budget_exceeded",
        "claim_snapshot_changed",
        "execution_not_queued",
        "cancel_requested",
        "dispatch_generation_not_active",
        "claim_configuration_invalid",
        "claim_responsibility_unresolved",
        "claim_receive_capacity_unavailable",
        "claim_output_capacity_unavailable",
        "claim_task_capacity_unavailable",
        "claim_preparation_unavailable",
    }
)


def _publish_attempt(properties: object) -> int | None:
    # Pika can decode an integer as its int subclass for a 64-bit AMQP field.
    headers = getattr(properties, "headers", None)
    if isinstance(headers, dict):
        value = headers.get("x-dlr-publish-attempt")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return int(value)
    return None


@dataclass(slots=True)
class _DeliveryWitness:
    worker_id: int
    instance_id: UUID
    connection_generation: int
    channel: int
    consumer_tag: str
    tag: int
    redelivered: bool
    message_id: UUID
    execution_id: int | None = None
    dispatch_generation: int | None = None
    publish_attempt: int | None = None

    def bind(self, message: DispatchMessage) -> None:
        if message.message_id == self.message_id and message.target_worker_id == self.worker_id:
            self.execution_id = message.execution_id
            self.dispatch_generation = message.dispatch_generation

    def log(self, event: str) -> None:
        # Diagnostics must never change settlement, including on logging-handler failure.
        with suppress(Exception):
            # Existing consumers match the complete message after this marker.
            prefix = (
                f"publish_attempt={self.publish_attempt} "
                if self.publish_attempt is not None
                else ""
            )
            logger.warning(
                "%sfixed Worker Broker delivery: event=%s worker_id=%s instance_id=%s "
                "connection_generation=%s channel=%s consumer_tag=%s delivery_tag=%s "
                "redelivered=%s message_id=%s execution_id=%s dispatch_generation=%s",
                prefix,
                event,
                self.worker_id,
                self.instance_id,
                self.connection_generation,
                self.channel,
                self.consumer_tag,
                self.tag,
                self.redelivered,
                self.message_id,
                self.execution_id,
                self.dispatch_generation,
            )


def _unknown(stage: str) -> _Outcome:
    logger.warning("fixed Worker delivery is unsettled: stage=%s", stage)
    return "unknown"


class FixedWorkerConsumer:
    """Hold one delivery until its exact result and cleanup are settled."""

    def __init__(
        self,
        *,
        broker_file: Path,
        lease: WorkerLeaseSession,
        root_lock: cgroup_namespace.RootLockHandle,
        runtime_root: Path,
        attempt_journal_root: Path,
        sandbox_config: sandbox.SandboxConfig,
        budget: sandbox.ResourceBudget,
        receive_limits: sandbox.ResourceLimits,
        child_address_space_bytes: int,
        wire_budget: int,
        result_wire_budget: int,
        stop: threading.Event,
        capabilities: list[str] | None = None,
        business_credentials: bool = False,
        managed_files: bool = False,
        builtin_wheel: bool = False,
        check_capacity: bool = False,
    ) -> None:
        self._broker_file, self._lease = broker_file, lease
        self._root_lock, self._runtime_root = root_lock, runtime_root
        self._journal_root, self._config, self._budget = (
            attempt_journal_root,
            sandbox_config,
            budget,
        )
        self._receive_limits = receive_limits
        self._child_address_space_bytes = child_address_space_bytes
        self._wire_budget, self._result_wire_budget = wire_budget, result_wire_budget
        self._stop = stop
        languages = ["python"] if capabilities is None else capabilities
        if not valid_capabilities(languages):
            raise ValueError("Worker capabilities unavailable")
        self._languages = tuple(languages)
        self._disposition_hints: dict[bytes, None] = {}
        self.failed = threading.Event()
        self.idle = threading.Event()
        self._preparer = claim_preparation_v4.ClaimPreparer(
            business_credentials=business_credentials,
            managed_files=managed_files,
            builtin_wheel=builtin_wheel,
            check_capacity=check_capacity,
        )

    def _execute(
        self,
        body: bytes,
        *,
        claim_confirmed: threading.Event,
        redelivered: bool = False,
        witness: _DeliveryWitness | None = None,
    ) -> _DeliveryResult:
        stage = "dispatch"
        try:
            if type(body) is not bytes or not 0 < len(body) <= _MAX_DISPATCH_BYTES:
                return "reject"
            try:
                message = deserialize_dispatch_message(body)
                if witness is not None:
                    with suppress(Exception):
                        witness.bind(message)
                if message.target_worker_id != self._lease._worker_id:
                    return "reject"
                if message.language not in self._languages:
                    return "retry"
            except Exception:
                return "reject"
            if redelivered and self._disposition_hints:
                digest = hashlib.sha256(body).digest()
                if digest in self._disposition_hints:
                    # Consume the hint even on 204/404/timeout: next delivery gets normal Claim.
                    del self._disposition_hints[digest]
                    if (
                        self._preparer._poisoned
                        or self._preparer._active is not None
                        or self._preparer._retained
                    ):
                        return _unknown("claim")
                    budget = self._budget.snapshot()
                    if budget["accounting_state"] != "unflagged":
                        return _unknown("claim")
                    if budget["active_reservations"] == 0:
                        stage = "disposition"
                        receipt = claim_disposition_v4.lookup(self._lease, message, self._stop)
                        return receipt if receipt is not None else "retry"
            stage = "claim"
            result = self._preparer.prepare(
                lease=self._lease,
                dispatch=body,
                root_lock=self._root_lock,
                runtime_root=self._runtime_root,
                attempt_journal_root=self._journal_root,
                sandbox_config=self._config,
                budget=self._budget,
                receive_limits=self._receive_limits,
                child_address_space_bytes=self._child_address_space_bytes,
                wire_budget=self._wire_budget,
                result_wire_budget=self._result_wire_budget,
                timeout_seconds=5.0,
                stop=self._stop,
            )
            if result.state == "decision":
                if result.decision == "ACK_NOOP":
                    return "ack"
                if result.decision == "REJECT_DLQ":
                    return "reject"
                if result.decision in {"DEFER", "PAUSE_CONSUMER"}:
                    logger.warning(
                        "fixed Worker Claim deferred: reason=%s",
                        result.reason if result.reason in _WAIT_REASONS else "claim_deferred",
                    )
                    return "retry"
                return _unknown(stage)
            if result.state == "blocked":
                logger.warning(
                    "fixed Worker Claim blocked: reason=%s",
                    result.reason
                    if result.reason in _WAIT_REASONS
                    else "claim_preparation_unavailable",
                )
                if self._preparer._poisoned or self._preparer._active is not None:
                    return _unknown(stage)
                if result.retry_disposition:
                    digest = hashlib.sha256(body).digest()
                    if (
                        digest not in self._disposition_hints
                        and len(self._disposition_hints) >= _MAX_DISPOSITION_HINTS
                    ):
                        del self._disposition_hints[next(iter(self._disposition_hints))]
                    self._disposition_hints[digest] = None
                return "retry"
            if result.state != "claimed" or result.claimed is None:
                return _unknown(stage)
            claim_confirmed.set()
            stage = "staging"
            staged = self._preparer.stage_execution(
                result.claimed,
                root_lock=self._root_lock,
                runtime_root=self._runtime_root,
                attempt_journal_root=self._journal_root,
                sandbox_config=self._config,
                budget=self._budget,
                stop=self._stop,
            )
            if staged is None:
                return _unknown(stage)
            stage = "supervision"
            owner = execution_supervision_v4.start_execution(staged, stop=self._stop)
            if owner is None:
                return _unknown(stage)
            while not self._stop.is_set():
                observed = owner.observe(timeout=1.0)
                if observed.state == "pending":
                    continue
                if observed.state != "observed":
                    return _unknown(stage)
                stage = "result"
                snapshot = owner.build_result()
                if snapshot is None or not result_exchange_v4.submit_result(
                    owner,
                    snapshot,
                    root_lock=self._root_lock,
                    runtime_root=self._runtime_root,
                    attempt_journal_root=self._journal_root,
                ):
                    return _unknown(stage)
                stage = "cleanup"
                if not cleanup_execution_v4.settle_execution(self._preparer, owner, snapshot):
                    return _unknown(stage)
                return "ack"
            return _unknown(stage)
        except BaseException as error:
            # No unobserved outcome may become an ACK or a new capacity slot.
            logger.warning(
                "fixed Worker delivery failed: stage=%s error=%s", stage, type(error).__name__
            )
            return "unknown"

    def run(self) -> None:
        """Keep AMQP heartbeats separate from the bounded execution thread."""
        backoff = 1.0
        connection_generation = 0
        while not self._stop.is_set():
            connection = None
            active: threading.Thread | None = None
            claim_confirmed = threading.Event()
            outcomes: queue.SimpleQueue[tuple[int, int, _DeliveryResult]] = queue.SimpleQueue()
            delivery_tag: int | None = None
            witness: _DeliveryWitness | None = None
            awaiting_qos: _DeliveryWitness | None = None
            try:
                self.idle.clear()
                config = broker_config_v4.BrokerConfigV4.from_private_file(
                    self._broker_file,
                    worker_id=self._lease._worker_id,
                    worker_identity_id=self._lease._identity_id,
                )
                connection = pika.BlockingConnection(config.connection_parameters())
                channel = connection.channel()
                connection_generation += 1
                channel.basic_qos(prefetch_count=1)

                def deliver(
                    _channel: object,
                    method: object,
                    _properties: object,
                    body: bytes,
                    result_queue: queue.SimpleQueue[tuple[int, int, _DeliveryResult]] = outcomes,
                    confirmed: threading.Event = claim_confirmed,
                    owner_channel: object = channel,
                    generation: int = connection_generation,
                ) -> None:
                    nonlocal active, delivery_tag, witness
                    self.idle.clear()
                    tag = getattr(method, "delivery_tag", None)
                    if active is not None or type(tag) is not int or tag <= 0:
                        self.failed.set()
                        self._stop.set()
                        return
                    delivery_tag = tag
                    confirmed.clear()

                    redelivered = getattr(method, "redelivered", False) is True

                    witness = None
                    with suppress(Exception):
                        number = getattr(_channel, "channel_number", None)
                        consumer_tag = getattr(method, "consumer_tag", None)
                        mid = UUID(getattr(_properties, "message_id", None))
                        # Pika's actual unique consumer tag is also visible to RabbitMQ on
                        # this connection and channel. Never render arbitrary AMQP strings.
                        if (
                            _channel is owner_channel
                            and type(number) is int
                            and number > 0
                            and isinstance(consumer_tag, str)
                            and consumer_tag in getattr(_channel, "consumer_tags", ())
                            and re.fullmatch(rf"ctag{number}[.][0-9a-f]{{32}}", consumer_tag)
                            and str(mid) == getattr(_properties, "message_id", None)
                        ):
                            witness = _DeliveryWitness(
                                self._lease._worker_id,
                                self._lease._instance_id,
                                generation,
                                number,
                                consumer_tag,
                                tag,
                                redelivered,
                                mid,
                            )
                            with suppress(Exception):
                                witness.publish_attempt = _publish_attempt(_properties)
                            witness.log("delivered")

                    def work(observed: _DeliveryWitness | None = witness) -> None:
                        result = self._execute(
                            body,
                            claim_confirmed=confirmed,
                            redelivered=redelivered,
                            witness=observed,
                        )
                        result_queue.put((id(_channel), tag, result))

                    active = threading.Thread(target=work, name="dlr-v4-attempt", daemon=True)
                    active.start()

                channel.basic_consume(
                    queue=config.queue, on_message_callback=deliver, auto_ack=False
                )
                while not self._stop.is_set():
                    connection.process_data_events(time_limit=0.25)
                    try:
                        origin, origin_tag, outcome = outcomes.get_nowait()
                    except queue.Empty:
                        if active is None:
                            self.idle.set()
                        continue
                    if (
                        active is None
                        or delivery_tag is None
                        or origin != id(channel)
                        or origin_tag != delivery_tag
                    ):
                        raise ValueError("delivery state unavailable")
                    active.join(timeout=1.0)
                    if active.is_alive():
                        raise ValueError("execution thread unavailable")
                    tag = delivery_tag
                    observed_delivery = witness
                    active = None
                    delivery_tag = None
                    if isinstance(outcome, claim_disposition_v4.StaleDispatchReceipt):
                        if (
                            not outcome.is_current(self._lease, self._stop)
                            or self._stop.is_set()
                            or not channel.is_open
                        ):
                            break
                        outcome = "ack"
                    if outcome == "ack":
                        channel.basic_ack(delivery_tag=tag)
                        awaiting_qos = observed_delivery
                        # The synchronous response on this channel follows
                        # processing the preceding ACK at the Broker.
                        channel.basic_qos(prefetch_count=1)
                        awaiting_qos = None
                        if (
                            observed_delivery is not None
                            and observed_delivery.dispatch_generation is not None
                        ):
                            with suppress(Exception):
                                if channel.is_open:
                                    observed_delivery.log("manual_ack_qos_ok")
                        backoff = 1.0
                    elif outcome == "reject":
                        channel.basic_nack(delivery_tag=tag, requeue=False)
                    elif outcome == "retry":
                        channel.basic_nack(delivery_tag=tag, requeue=True)
                        break
                    else:
                        self.failed.set()
                        self._stop.set()
                        break
            except Exception as error:
                if awaiting_qos is not None:
                    awaiting_qos.log("manual_ack_returned_qos_unknown")
                logger.warning("fixed Worker Broker unavailable: error=%s", type(error).__name__)
                if (
                    active is not None
                    and claim_confirmed.is_set()
                    and isinstance(error, pika.exceptions.AMQPConnectionError)
                ):
                    # The delivery tag belongs to the disconnected channel. Keep the
                    # existing HTTP lease, supervision and settlement running before
                    # consuming again. A subsequent delivery uses the normal Claim
                    # decision to acknowledge a previously settled execution.
                    while active.is_alive() and not self._stop.is_set():
                        active.join(timeout=0.25)
                    if not self._stop.is_set():
                        try:
                            if outcomes.get_nowait()[2] != "unknown":
                                active = None
                        except queue.Empty:
                            pass
                if active is not None:
                    self.failed.set()
                    self._stop.set()
            finally:
                self.idle.clear()
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        if active is not None:
                            self.failed.set()
                            self._stop.set()
                if active is not None:
                    self.failed.set()
                    self._stop.set()
                    active.join(timeout=5.0)
            if not self._stop.is_set():
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
