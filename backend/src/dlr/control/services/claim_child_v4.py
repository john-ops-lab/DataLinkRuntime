"""Supervised Control process for one two-phase fixed Worker Claim.

The parent supplies its private authority over a socket. This child must never
read a business payload until it is inside the limited Control cgroup and its
own address-space limit is installed. It does not issue execution proofs.
"""

from __future__ import annotations

import ctypes
import gc
import json
import math
import os
import resource
import signal
import socket
import struct
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from dlr.control.services.claim_envelope_v4 import ClaimEnvelope
    from dlr.control.services.claim_operations_v4 import StoredClaimOperation

_MAX_FRAME = 131_072
_CHUNK = 65_536


def _reauthenticate_offer(
    session: Any,
    *,
    key: dict[str, Any],
    message: Any,
    get_fence: Any,
    get_proof_authority: Any,
    existing_offer: Any,
) -> tuple[Any, Any, bytes]:
    from dlr.control.services import claim_operations_v4, worker_claim_v4

    fence = get_fence(session)
    proof = get_proof_authority(session)
    row = claim_operations_v4.record_for_message(session, **key, message=message)
    if row is None:
        raise ValueError("Claim operation changed")
    decision, stored = existing_offer(session, row, fence, proof)
    wire = decision._wire_bytes or worker_claim_v4._serialize_claim(decision)
    return decision, stored, wire


def _confirmation_deadline(
    stored: StoredClaimOperation,
    input_cutoff: float,
    observed_at: datetime,
    absolute_ns: int | None = None,
) -> datetime:
    candidate = observed_at + timedelta(seconds=input_cutoff - _clock())
    if absolute_ns is not None:
        if type(absolute_ns) is not int or not 0 < absolute_ns < 2**63:
            raise ValueError("Claim confirmation unavailable")
        absolute = datetime.fromtimestamp(absolute_ns // 1_000_000_000, tz=UTC)
        absolute += timedelta(microseconds=(absolute_ns % 1_000_000_000) // 1000)
        if absolute > observed_at + timedelta(seconds=5.5):
            raise ValueError("Claim confirmation unavailable")
        candidate = min(candidate, absolute)
    confirm_until = min(candidate, stored.prepare_until)
    if stored.confirm_until is not None:
        confirm_until = min(confirm_until, stored.confirm_until)
    if confirm_until <= observed_at:
        raise ValueError("Claim confirmation unavailable")
    return confirm_until


def _validate_resume_operation(stored: StoredClaimOperation) -> None:
    if (
        stored.proposal is None
        or stored.state not in {"prepared", "committed"}
        or (stored.state == "committed" and stored.confirm_until is None)
    ):
        raise ValueError("Claim confirmation unavailable")


def _check_confirmation_authority(
    *, deadline: float, input_cutoff: float, local_check: Any, fence_check: Any
) -> None:
    cutoff = min(deadline, input_cutoff)
    if _clock() >= cutoff:
        raise ValueError("Claim confirmation unavailable")
    local_check()
    fence_check()
    if _clock() >= cutoff:
        raise ValueError("Claim confirmation unavailable")
    local_check()


def _persist_confirmation_deadline(
    session: Any,
    *,
    proposal_token: str,
    stored: StoredClaimOperation,
    input_cutoff: float,
    check_authority: Any,
    absolute_ns: int | None = None,
) -> StoredClaimOperation:
    from dlr.control.services import claim_operations_v4, worker_availability

    observed_at = worker_availability.current_time(session)
    confirm_until = _confirmation_deadline(stored, input_cutoff, observed_at, absolute_ns)
    bound = claim_operations_v4.bind_confirm_deadline(
        session,
        proposal_token=proposal_token,
        stored=stored,
        confirm_until=confirm_until,
    )
    if bound.confirm_until is None:
        raise ValueError("Claim confirmation unavailable")
    if worker_availability.current_time(session) >= bound.confirm_until:
        raise ValueError("Claim confirmation unavailable")
    check_authority()
    session.commit()
    return bound


def _read_exact(channel: socket.socket, size: int, *, deadline: float | None = None) -> bytes:
    result = bytearray()
    while len(result) < size:
        if deadline is not None:
            # A partial read must not renew the original request budget.
            remaining = deadline - _clock()
            if remaining <= 0:
                raise TimeoutError("Claim frame deadline expired")
            channel.settimeout(remaining)
        chunk = channel.recv(min(_CHUNK, size - len(result)))
        if not chunk:
            raise ValueError("Claim parent unavailable")
        result.extend(chunk)
    return bytes(result)


def _read_frame(channel: socket.socket, *, deadline: float | None = None) -> dict[str, Any]:
    size = struct.unpack("!I", _read_exact(channel, 4, deadline=deadline))[0]
    if not 0 < size <= _MAX_FRAME:
        raise ValueError("Claim frame unavailable")
    value = json.loads(_read_exact(channel, size, deadline=deadline))
    if type(value) is not dict:
        raise ValueError("Claim frame unavailable")
    return value


def _send_frame(channel: socket.socket, value: dict[str, Any]) -> None:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    if not 0 < len(raw) <= _MAX_FRAME:
        raise ValueError("Claim frame unavailable")
    channel.sendall(struct.pack("!I", len(raw)) + raw)


def _clock() -> float:
    value = time.clock_gettime(time.CLOCK_BOOTTIME)  # type: ignore[attr-defined, unused-ignore]
    if not math.isfinite(value) or value < 0:
        raise ValueError("Claim deadline unavailable")
    return value


def _restrict(parent_pid: int, address_space_bytes: int) -> None:
    if (
        sys.platform != "linux"
        or type(parent_pid) is not int
        or parent_pid < 1
        or type(address_space_bytes) is not int
        or not 128 * 1024 * 1024 <= address_space_bytes <= 1 << 40
    ):
        raise ValueError("Claim process unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    if (
        libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0  # PR_SET_PDEATHSIG
        or os.getppid() != parent_pid
        or libc.prctl(4, 0, 0, 0, 0) != 0  # PR_SET_DUMPABLE
    ):
        raise ValueError("Claim process unavailable")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (address_space_bytes, address_space_bytes))


def _run(
    channel: socket.socket,
    address_space_bytes: int,
    *,
    _first_request: dict[str, Any] | None = None,
    _envelope: ClaimEnvelope | None = None,
) -> dict[str, object] | None:
    from dlr.control.services.claim_envelope_v4 import ClaimEnvelope

    envelope = (
        _envelope
        if _envelope is not None
        else ClaimEnvelope.open(child_address_space_bytes=address_space_bytes)
    )
    try:
        request = _first_request if _first_request is not None else _read_frame(channel)
        from dlr.common import config

        snapshot = request["settings"]
        if type(snapshot) is not dict or set(snapshot) != set(config.Settings.model_fields):
            raise ValueError("Claim configuration unavailable")
        aliases: dict[str, Any] = {}
        for name, field in config.Settings.model_fields.items():
            alias = field.validation_alias or name
            if type(alias) is not str:
                raise ValueError("Claim configuration unavailable")
            aliases[alias] = snapshot[name]
        config.settings = config.Settings(**aliases)
        from dlr.control.services.business_credentials_v4 import install_snapshot

        install_snapshot(request["business_credential_policy"], config.settings)

        # Load these only after replacing the child-local settings instance.
        from dlr.control import db
        from dlr.control.models import Adapter, Execution, Worker
        from dlr.control.schemas.reliable_runtime import AttemptActionBody
        from dlr.control.services import (
            attempt_lease_candidates_v4,
            business_credentials_v4,
            claim_operations_v4,
            worker_availability,
            worker_candidate_storage_preflight_v4,
            worker_claim_v4,
            worker_lease_candidates_v4,
            worker_stage_capability_v4,
        )
        from dlr.control.services import worker_proof_authority_v4 as proof_authority
        from dlr.control.services.attempt import V4AttemptAuthority
        from dlr.control.services.control_declaration_v4 import read_declaration
        from dlr.control.services.dispatch import deserialize_dispatch_message
        from dlr.control.services.worker_token_fence_v4 import acquire

        deadline = request["control_deadline"]
        if (
            type(deadline) not in (int, float)
            or not math.isfinite(deadline)
            or deadline <= _clock()
        ):
            raise ValueError("Claim authority unavailable")
        control_instance = UUID(request["control_instance"])
        control_token = request["control_token"]
        worker_id = request["worker_id"]
        instance = UUID(request["instance_id"])
        generation = request["generation"]
        credential = request["credential"]
        instance_proof = request["instance_proof"]
        resume_token = request.get("resume_token")
        identity = (worker_id, instance, generation)
        key = dict(worker_id=worker_id, instance_id=instance, generation=generation)
        authority = V4AttemptAuthority(credential, instance, generation)
        declaration = read_declaration(config.settings)

        def local_check() -> None:
            if _clock() >= deadline or read_declaration(config.settings) != declaration:
                raise ValueError("Claim authority unavailable")
            envelope.check()

        def get_fence(session: Any) -> Any:
            local_check()
            fence = acquire(
                session,
                declaration.authority,
                instance_id=control_instance,
                instance_token=control_token,
                mode="operation",
            )
            local_check()
            return fence

        def get_proof_authority(session: Any) -> Any:
            local_check()
            if (
                worker_candidate_storage_preflight_v4.inspect_candidate_storage(
                    session, expected_schema="public"
                ).state
                != "observed"
            ):
                raise ValueError("Claim authority unavailable")
            return proof_authority.for_transaction(session, declaration)

        def cap_until(session: Any, until: datetime) -> None:
            nonlocal deadline
            before_read = _clock()
            now = worker_availability.current_time(session)
            deadline = min(deadline, before_read + (until - now).total_seconds())
            local_check()

        def cap_deadline(session: Any, prepare_until: datetime) -> None:
            cap_until(session, prepare_until)

        def existing_offer(session: Any, row: Any, fence: Any, proof: Any) -> tuple[Any, Any]:
            original = None

            def open_proposal() -> Any:
                nonlocal original
                if row.state != "prepared":
                    raise ValueError("Claim already committed")
                cap_deadline(session, row.prepare_until)
                original = claim_operations_v4.open_record(session, row)
                if original.proposal is None:
                    raise ValueError("Claim preparation unavailable")
                return original.proposal

            decision = worker_claim_v4._claim_fixed(
                session,
                worker_id,
                message,
                authority,
                _wire_budget=budget,
                _proof_context=worker_claim_v4.ClaimProofContext(proof, instance_proof),
                _replay=open_proposal,
            )
            if decision.decision == "EXECUTE":
                local_check()
                fence.check()
                if original is None or original.response_wire != decision._wire_bytes:
                    raise ValueError("Claim snapshot changed")
            return decision, original if decision.decision == "EXECUTE" else None

        stored = None
        proposal_token = request["proposal_token"]
        if resume_token is not None:
            # A receiving Control admits the child before reading any private material.
            # This handshake verifies the original wire digest, but sends no business data.
            with db.SessionLocal() as session:
                fence = get_fence(session)
                proof = get_proof_authority(session)
                worker_lease_candidates_v4.validate_current_proof(
                    session, **key, credential=credential, token=instance_proof, authority=proof
                )
                stored = claim_operations_v4.load_operation(
                    session, proposal_token=resume_token, identity=identity, live_only=True
                )
                cap_deadline(session, stored.prepare_until)
                if stored.confirm_until is not None:
                    cap_until(session, stored.confirm_until)
                _validate_resume_operation(stored)
                message = stored.message
                budget = worker_claim_v4.ClaimWireBudget(len(stored.response_wire))
                fence.check()
            proposal_token = stored.proposal_token
            decision_name = "EXECUTE"
            wire = b""
        else:
            message = deserialize_dispatch_message(request["dispatch"])
            budget = worker_claim_v4.ClaimWireBudget(request["wire_budget"])
            proposal = None
            with db.SessionLocal() as session:
                fence = get_fence(session)
                proof = get_proof_authority(session)
                record = claim_operations_v4.record_for_message(session, **key, message=message)
                if (
                    record is not None
                    and record.state == "prepared"
                    and record.prepare_until > worker_availability.current_time(session)
                ):
                    decision, stored = existing_offer(session, record, fence, proof)
                else:
                    # A consumed message must follow the current terminal/active disposition.
                    committed = record is not None and record.state == "committed"

                    def check_preparation() -> None:
                        local_check()
                        fence.check()

                    decision, proposal = worker_claim_v4.prepare_claim(
                        session,
                        worker_id,
                        message,
                        authority,
                        wire_budget=budget,
                        proof_context=worker_claim_v4.ClaimProofContext(proof, instance_proof),
                        check_authority=check_preparation,
                    )
                    if committed and proposal is not None:
                        raise ValueError("Claim already committed")
            wire = decision._wire_bytes or worker_claim_v4._serialize_claim(decision)
            if len(wire) > budget.max_response_bytes:
                raise ValueError("Claim response unavailable")
            if proposal is not None:
                with db.SessionLocal() as session:
                    write_fence = get_fence(session)
                    now = worker_availability.current_time(session)

                    def check_write() -> None:
                        local_check()
                        write_fence.check()

                    stored = claim_operations_v4.prepare_operation(
                        session,
                        **key,
                        message=message,
                        proposal_token=proposal_token,
                        decision=decision.decision,
                        response_wire=wire,
                        proposal=proposal,
                        prepare_until=now + timedelta(seconds=deadline - _clock()),
                        retain_until=now + timedelta(days=7),
                        check_authority=check_write,
                    )
                    session.rollback()
                    # Reauthenticate after every write, including the successful
                    # insert, before returning any stored secret or proposal.
                    with db.SessionLocal() as readback:
                        decision, stored, wire = _reauthenticate_offer(
                            readback,
                            key=key,
                            message=message,
                            get_fence=get_fence,
                            get_proof_authority=get_proof_authority,
                            existing_offer=existing_offer,
                        )
            decision_name = decision.decision
            if stored is not None:
                proposal_token = stored.proposal_token
            del decision
        local_check()
        _send_frame(
            channel,
            dict(
                decision=decision_name,
                size=len(wire),
                proposal_token=proposal_token,
                deadline=deadline,
            ),
        )
        if wire:
            channel.sendall(wire)
        if decision_name != "EXECUTE":
            return None
        del wire, stored
        remaining = deadline - _clock()
        if remaining <= 0:
            raise ValueError("Claim authority unavailable")
        channel.settimeout(remaining)
        command = _read_frame(channel)
        if (
            set(command)
            not in (
                {"op", "instance_proof", "input_cutoff"},
                {"op", "instance_proof", "input_cutoff", "confirm_until_ns"},
            )
            or command["op"] != "finalize"
        ):
            raise ValueError("Claim confirmation unavailable")
        final_proof = command["instance_proof"]
        input_cutoff = command["input_cutoff"]
        confirm_until_ns = command.get("confirm_until_ns")
        if (
            type(final_proof) is not str
            or type(input_cutoff) is not float
            or not math.isfinite(input_cutoff)
            or input_cutoff > _clock() + 5.0
            or (
                confirm_until_ns is not None
                and (type(confirm_until_ns) is not int or not 0 < confirm_until_ns < 2**63)
            )
        ):
            raise ValueError("Claim confirmation unavailable")
        local_check()
        with db.SessionLocal() as session:
            fence = get_fence(session)
            proof = get_proof_authority(session)
            operation = claim_operations_v4.load_operation(
                session,
                proposal_token=proposal_token,
                for_update=True,
                identity=identity,
                live_only=True,
            )
            cap_deadline(session, operation.prepare_until)
            if confirm_until_ns is not None:
                before_read = _clock()
                now = worker_availability.current_time(session)
                absolute = _confirmation_deadline(operation, input_cutoff, now, confirm_until_ns)
                deadline = min(deadline, before_read + (absolute - now).total_seconds())
                input_cutoff = min(input_cutoff, deadline)
                local_check()
            if operation.state == "prepared":
                worker_lease_candidates_v4.validate_current_proof(
                    session,
                    **key,
                    credential=credential,
                    token=final_proof,
                    authority=proof,
                )

                def check_confirmation_authority() -> None:
                    _check_confirmation_authority(
                        deadline=deadline,
                        input_cutoff=input_cutoff,
                        local_check=local_check,
                        fence_check=fence.check,
                    )

                operation = _persist_confirmation_deadline(
                    session,
                    proposal_token=proposal_token,
                    stored=operation,
                    input_cutoff=input_cutoff,
                    absolute_ns=confirm_until_ns,
                    check_authority=check_confirmation_authority,
                )
                if operation.confirm_until is None:
                    raise ValueError("Claim confirmation unavailable")
                cap_until(session, operation.confirm_until)
                deadline = min(deadline, input_cutoff)
                local_check()
            elif operation.confirm_until is None:
                raise ValueError("Claim confirmation unavailable")
        with db.SessionLocal() as session:
            fence = get_fence(session)
            proof = get_proof_authority(session)
            operation = claim_operations_v4.load_operation(
                session,
                proposal_token=proposal_token,
                for_update=True,
                identity=identity,
                live_only=True,
            )
            cap_deadline(session, operation.prepare_until)
            if operation.confirm_until is None:
                raise ValueError("Claim confirmation unavailable")
            cap_until(session, operation.confirm_until)
            deadline = min(deadline, input_cutoff)
            local_check()
            proposal = operation.proposal
            if proposal is None or operation.decision != "EXECUTE":
                raise ValueError("Claim confirmation unavailable")
            if operation.state == "committed":
                action = AttemptActionBody(
                    attempt_id=proposal.attempt_id,
                    fencing_token=proposal.fencing_token,
                    claim_token=proposal.claim_token,
                )
                current, _, candidate_row, _ = attempt_lease_candidates_v4._locked_candidate(
                    session,
                    worker_id=worker_id,
                    attempt_id=proposal.attempt_id,
                    credential=credential,
                    instance_id=instance,
                    generation=generation,
                    instance_proof=final_proof,
                    action=action,
                    authority=proof,
                )
                candidate_ref = attempt_lease_candidates_v4._ref(candidate_row)
                execution = session.get(Execution, current.execution_id)
                if candidate_ref is None:
                    raise ValueError("Claim confirmation unavailable")
                candidate = candidate_ref
                now = worker_availability.current_time(session)
                if (
                    operation.attempt_id != proposal.attempt_id
                    or candidate.revision != 1
                    or execution is None
                    or execution.cancel_requested
                    or now
                    >= min(
                        proposal.lease_expires_at,
                        candidate_row.nominal_until,
                        candidate_row.guard_until,
                    )
                ):
                    raise ValueError("Claim confirmation unavailable")
                adapter = session.get(Adapter, execution.adapter_id)
                if (
                    adapter is None
                    or worker_stage_capability_v4.execution_block_reason(
                        session, adapter, execution, lock_credentials=True
                    )
                    is not None
                ):
                    raise ValueError("Claim authorization unavailable")
                if execution.credential_bindings_snapshot and not execution.dependency_check:
                    worker = session.get(Worker, worker_id)
                    body = worker_claim_v4.V4ClaimDecision.model_validate_json(
                        operation.response_wire
                    )
                    if (
                        worker is None
                        or body.payload is None
                        or (
                            body.payload.secrets
                            != business_credentials_v4.resolve_values(session, execution, worker)
                        )
                    ):
                        raise ValueError("Claim authorization unavailable")
                execution_timeout = execution.timeout_seconds_snapshot
            else:
                # This transaction already holds the operation lock. Read the driver
                # metadata here because a refusal can roll back and release the connection.
                driver = session.connection().connection.driver_connection
                pg_pid = getattr(getattr(driver, "info", None), "backend_pid", None)
                result = worker_claim_v4.finalize_claim(
                    session,
                    worker_id,
                    message,
                    authority,
                    wire_budget=budget,
                    proof_context=worker_claim_v4.ClaimProofContext(proof, final_proof),
                    proposal=proposal,
                )
                if result.decision != "EXECUTE":
                    session.rollback()
                    _send_frame(
                        channel,
                        {
                            "state": "not_committed",
                            "decision": result.decision,
                            "reason": result.reason,
                            "detail": result._diagnostic_detail,
                            "execution_id": message.execution_id,
                            "dispatch_generation": message.dispatch_generation,
                            "current_dispatch_generation": result._current_dispatch_generation,
                            "pg_pid": pg_pid,
                        },
                    )
                    return None
                candidate_result, payload = result._attempt_candidate, result.payload
                if candidate_result is None or payload is None:
                    raise ValueError("Claim confirmation unavailable")
                candidate = candidate_result
                execution_timeout = payload.execution_timeout_seconds
                action = AttemptActionBody(
                    attempt_id=payload.attempt_id,
                    fencing_token=payload.fencing_token,
                    claim_token=payload.claim_token,
                )
                claim_operations_v4.commit_operation(
                    session,
                    proposal_token=proposal_token,
                    attempt_id=candidate.attempt_id,
                    lease_expires_at=payload.lease_expires_at,
                )
            if type(execution_timeout) is not int or not 0 < execution_timeout <= 86_400:
                raise ValueError("Claim execution timeout unavailable")
            local_check()
            fence.check()
            local_check()
            idle_until = math.nextafter(_clock() + execution_timeout + 30.0, -math.inf)
            completion = {
                "candidate": {
                    "worker_id": candidate.worker_id,
                    "attempt_id": candidate.attempt_id,
                    "instance_id": str(candidate.instance_id),
                    "generation": candidate.generation,
                    "fencing_token": candidate.fencing_token,
                    "revision": candidate.revision,
                    "candidate_id": str(candidate.candidate_id),
                },
                "action": action.model_dump(mode="json"),
                "execution_timeout_seconds": execution_timeout,
                "result_idle_until": idle_until,
                "confirmation_deadline": deadline,
            }
            if operation.state == "prepared":
                _send_frame(channel, {"state": "candidate", **completion})
                local_check()
                session.commit()
                local_check()
        local_check()
        _send_frame(channel, {"state": "committed", **completion})
        # Returning destroys this Claim frame and its business snapshot before
        # the same bounded interpreter waits for the matching result request.
        return {
            "operation": "stage",
            "worker_id": worker_id,
            "attempt_id": candidate.attempt_id,
            "credential": credential,
            "instance_id": str(instance),
            "generation": generation,
            "settings": request["settings"],
            "control_instance": request["control_instance"],
            "control_token": request["control_token"],
            "result_idle_until": idle_until,
            "input_cutoff": input_cutoff,
        }
    finally:
        envelope.close()


def main() -> int:
    try:
        if len(sys.argv) != 4:
            raise ValueError
        fd, parent_pid, address_space_bytes = (int(value) for value in sys.argv[1:])
        _restrict(parent_pid, address_space_bytes)
        with socket.socket(fileno=fd) as channel:
            # The creator thread must still be alive after this handshake;
            # PR_SET_PDEATHSIG cannot detect that it died before installation.
            channel.sendall(b"R")
            binding = _run(channel, address_space_bytes)
            if binding is not None:
                gc.collect()
                from dlr.control.services.result_child_v4 import _run as result_exchange

                idle_until = binding.pop("result_idle_until")
                input_cutoff = binding.pop("input_cutoff")
                if type(input_cutoff) is not float:
                    raise ValueError("input deadline unavailable")
                if not isinstance(idle_until, (int, float)):
                    raise ValueError("result lifetime unavailable")
                result_exchange(
                    channel,
                    address_space_bytes,
                    _stage_binding=binding,
                    _idle_deadline=float(idle_until),
                    _input_cutoff=input_cutoff,
                )
        return 0
    except BaseException:
        # No exception text, SQL, paths, credentials, or payload reaches logs.
        with suppress(Exception):
            socket.socket(fileno=int(sys.argv[1])).close()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
