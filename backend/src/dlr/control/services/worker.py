"""Worker registration, capability health, input delivery and cleanup."""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from dlr.common.config import settings
from dlr.common.managed_input import controlled_input_mount_name as _controlled_input_mount_name
from dlr.control.input_errors import ManagedInputErrorCode
from dlr.control.models import (
    Adapter,
    AdapterVersion,
    Execution,
    ExecutionAttempt,
    ExecutionInputArtifactLease,
    ManagedInputArtifact,
    ManagedInputArtifactStatus,
    Worker,
    WorkerCacheManagementOperation,
    WorkerCacheOperation,
    WorkerCleanupRequest,
)
from dlr.control.schemas.worker import (
    LITE_PYTHON_CAPABILITY,
    CleanupResult,
    CleanupTaskPayload,
    TaskInputFile,
    TaskPayload,
    WorkerRegister,
    isolation_capabilities_ready,
)
from dlr.control.services import package_source as package_source_service
from dlr.control.services import secrets as secrets_service
from dlr.control.services import worker_availability, worker_legacy_window
from dlr.control.services.adapter import domain_error
from dlr.control.services.artifact_store import ArtifactStoreError, LocalFileArtifactStore
from dlr.control.services.worker_protocol import (
    require_claim_token,
    token_matches,
)

MAX_CLAIM_WAIT_SECONDS = 30
CLAIM_POLL_INTERVAL_SECONDS = 1.0
READABLE_ARTIFACT_STATUSES = frozenset(
    {
        ManagedInputArtifactStatus.READY,
        ManagedInputArtifactStatus.PENDING_DELETE,
        ManagedInputArtifactStatus.DELETING,
        ManagedInputArtifactStatus.DELETE_FAILED,
    }
)
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
DEFAULT_CONTENT_TYPE = "application/octet-stream"
V3_TERMINAL_ATTEMPT_STATUSES = frozenset(
    {"succeeded", "failed", "timed_out", "cancelled", "worker_lost", "resource_exceeded"}
)
V3_ACTIVE_ATTEMPT_STATUSES = frozenset({"claimed", "running"})


def _as_utc(value: datetime) -> datetime:
    """Normalize PostgreSQL and injected timestamps before deadline comparison."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _database_now(session: Session) -> datetime:
    """Sample the authoritative decision time after the candidate row is locked."""
    return _as_utc(worker_availability.current_time(session))


def _safe_content_type(value: object) -> str:
    """Return a bounded header-safe MIME value from persisted metadata."""
    if not isinstance(value, str) or not value or len(value) > 256:
        return DEFAULT_CONTENT_TYPE
    if not all(0x20 <= ord(character) < 0x7F for character in value):
        return DEFAULT_CONTENT_TYPE
    return value


@dataclass(frozen=True)
class WorkerInputDownload:
    """Verified Artifact handle and safe HTTP metadata for one Worker stream."""

    stream: BinaryIO
    size_bytes: int
    content_type: str


def get_worker(session: Session, worker_id: int) -> Worker:
    worker = session.get(Worker, worker_id)
    if worker is None:
        raise domain_error(404, "worker_not_found", "Worker not found")
    return worker


def validate_claim_for_route(
    session: Session, worker_id: int, execution_id: int, claim_token: str | None
) -> Execution:
    """Authorize input delivery against the current active Attempt credential."""
    execution = session.get(Execution, execution_id)
    if execution is None or execution.worker_id != worker_id or execution.status != "running":
        raise domain_error(
            422,
            "execution_claim_token_invalid",
            "A valid Claim Token is required",
        )
    attempt = session.scalar(
        select(ExecutionAttempt).where(
            ExecutionAttempt.execution_id == execution.id,
            ExecutionAttempt.attempt_no == execution.attempt_count,
            ExecutionAttempt.worker_id == worker_id,
            ExecutionAttempt.status.in_(V3_ACTIVE_ATTEMPT_STATUSES),
        )
    )
    if attempt is None:
        raise domain_error(
            422,
            "execution_claim_token_invalid",
            "A valid Claim Token is required",
        )
    require_claim_token(claim_token, attempt.claim_token_hash)
    return execution


def open_input_artifact_for_download(
    session: Session,
    worker_id: int,
    execution_id: int,
    artifact_id: int,
    claim_token: str | None,
    *,
    store: LocalFileArtifactStore | None = None,
) -> WorkerInputDownload:
    """Authorize, verify, and open one leased Artifact for streaming.

    The database Lease is checked before the Artifact row is exposed to the
    caller.  The object is hashed through its already-open descriptor before
    the descriptor is returned, so a stale or tampered Blob never becomes an
    HTTP stream.  Error details intentionally collapse missing, unleased,
    unreadable, and unavailable objects into stable machine codes.
    """
    execution = validate_claim_for_route(session, worker_id, execution_id, claim_token)
    artifact = session.scalar(
        select(ManagedInputArtifact)
        .join(
            ExecutionInputArtifactLease,
            ExecutionInputArtifactLease.artifact_id == ManagedInputArtifact.id,
        )
        .where(
            ExecutionInputArtifactLease.execution_id == execution.id,
            ManagedInputArtifact.id == artifact_id,
        )
    )
    if (
        artifact is None
        or artifact.status not in READABLE_ARTIFACT_STATUSES
        or artifact.size_bytes < 0
        or artifact.sha256 is None
        or SHA256_PATTERN.fullmatch(artifact.sha256) is None
    ):
        raise domain_error(
            422,
            ManagedInputErrorCode.ARTIFACT_NOT_READY.value,
            "Input Artifact is not available for this Execution",
        )

    stream: BinaryIO | None = None
    try:
        artifact_store = store or LocalFileArtifactStore(settings.artifact_store_root)
        stream = artifact_store.open(artifact.storage_key)
        digest = hashlib.sha256()
        actual_size = 0
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            actual_size += len(chunk)
            digest.update(chunk)
        if actual_size != artifact.size_bytes or digest.hexdigest() != artifact.sha256:
            stream.close()
            raise domain_error(
                422,
                ManagedInputErrorCode.CHECKSUM_INVALID.value,
                "Input Artifact content does not match its metadata",
            )
        stream.seek(0)
    except HTTPException:
        raise
    except (ArtifactStoreError, OSError, ValueError) as error:
        if stream is not None:
            stream.close()
        # Do not include storage_key, object paths, or exception text in the
        # response or log.  The caller can safely retry this stable state.
        raise domain_error(
            422,
            ManagedInputErrorCode.ARTIFACT_NOT_READY.value,
            "Input Artifact is not available for this Execution",
        ) from error
    return WorkerInputDownload(
        stream=stream,
        size_bytes=artifact.size_bytes,
        content_type=_safe_content_type(artifact.content_type),
    )


def apply_cleanup_receipt(
    session: Session,
    execution_id: int,
    cleanup_token: str | None,
) -> Execution:
    """Advance only cleanup state after a valid Attempt receipt.

    The row lock and capability-token check make retries after a lost HTTP
    response idempotent.  No business result, timestamp, or Lease is changed
    here.
    """
    execution = (
        session.query(Execution)
        .filter(Execution.id == execution_id)
        .with_for_update()
        .one_or_none()
    )
    if execution is None:
        raise domain_error(
            422,
            "execution_cleanup_token_invalid",
            "A valid Cleanup Token is required",
        )
    attempts = list(
        session.scalars(
            select(ExecutionAttempt)
            .where(ExecutionAttempt.execution_id == execution_id)
            .order_by(ExecutionAttempt.attempt_no)
            .with_for_update()
        )
    )
    matched_attempt = next(
        (
            attempt
            for attempt in attempts
            if token_matches(cleanup_token, attempt.cleanup_token_hash)
        ),
        None,
    )
    if matched_attempt is None or matched_attempt.worker_identity_id is not None:
        raise domain_error(
            422, "execution_cleanup_token_invalid", "A valid Cleanup Token is required"
        )
    worker_legacy_window.authorize_worker(session, session.get(Worker, matched_attempt.worker_id))
    if matched_attempt.status not in V3_TERMINAL_ATTEMPT_STATUSES:
        raise domain_error(
            422,
            "workspace_cleanup_transition_invalid",
            "Workspace cleanup is not available before the Attempt is terminal",
        )
    allowed_statuses = {
        "queued",
        "running",
        "retry_wait",
        "succeeded",
        "dead_letter",
        "cancelled",
        "expired",
    }
    if execution.status not in allowed_statuses:
        raise domain_error(
            422,
            "workspace_cleanup_transition_invalid",
            "Workspace cleanup is not available in the current Execution state",
        )
    summary = dict(matched_attempt.cleanup_summary or {})
    summary["workspace_cleanup_status"] = "completed"
    summary.pop("workspace_cleanup_error_code", None)
    matched_attempt.cleanup_summary = summary
    if matched_attempt.attempt_no == execution.attempt_count:
        if execution.workspace_cleanup_status == "deferred":
            execution.workspace_cleanup_status = "completed"
            execution.workspace_cleanup_error_code = None
        elif execution.workspace_cleanup_status != "completed":
            raise domain_error(
                422,
                "workspace_cleanup_transition_invalid",
                "Workspace cleanup state cannot transition to completed",
            )
    session.commit()
    session.refresh(execution)
    return execution


def list_workers(session: Session) -> list[Worker]:
    """All registered Workers with stored state, oldest registration first."""
    return list(session.scalars(select(Worker).order_by(Worker.id.asc())).all())


def lite_worker_enabled(
    name: str, languages: list[str], capabilities: Mapping[str, object]
) -> bool:
    return (
        capabilities.get(LITE_PYTHON_CAPABILITY) is True
        and name == settings.lite_worker_name
        and not settings.worker_remote_v4_enabled
        and languages == ["python"]
        and not any(
            value is True for key, value in capabilities.items() if key != LITE_PYTHON_CAPABILITY
        )
    )


def register_worker(session: Session, data: WorkerRegister) -> Worker:
    """Upsert by name: restarts reuse the existing row.

    A process can die after claiming an adapter cleanup but before reporting
    the result. Re-registration is the safe ownership boundary at which to
    return that request to the queue; no Control-side filesystem fallback is
    attempted while the Worker is offline.
    """
    worker = session.scalar(select(Worker).where(Worker.name == data.name).with_for_update())
    protocol_version = data.protocol_version
    worker_legacy_window.authorize_worker(session, worker)
    if settings.worker_remote_v4_enabled and protocol_version != 3:
        raise domain_error(409, "worker_protocol_incompatible", "Worker protocol is unavailable")
    lite = data.isolation_capabilities.get(LITE_PYTHON_CAPABILITY) is True
    if lite and not lite_worker_enabled(data.name, data.capabilities, data.isolation_capabilities):
        raise domain_error(409, "lite_worker_unavailable", "Python Lite Worker is not enabled")
    preflight_ready = isolation_capabilities_ready(data.isolation_capabilities)
    execution_ready = preflight_ready or lite
    preflight_status = "unknown" if lite else "passed" if preflight_ready else "failed"
    if worker is None:
        worker = Worker(
            name=data.name,
            status="online",
            last_heartbeat=func.now(),
            capabilities=data.capabilities,
            protocol_version=protocol_version,
            isolation_capabilities=data.isolation_capabilities,
            isolation_preflight_status=preflight_status,
            isolation_preflight_at=func.now(),
            rabbitmq_execution_v3=execution_ready,
        )
        session.add(worker)
    else:
        if worker.identity_enrolled_at is not None or worker.identity_lifecycle != "legacy":
            raise domain_error(
                409,
                "worker_identity_enrolled",
                "Worker identity requires its individual credential",
            )
        if (worker.isolation_capabilities.get(LITE_PYTHON_CAPABILITY) is True) != lite:
            raise domain_error(
                409,
                "worker_execution_mode_conflict",
                "Use a new Worker name when changing execution mode",
            )
        worker.status = "online"
        worker.last_heartbeat = func.now()
        worker.capabilities = data.capabilities
        worker.protocol_version = protocol_version
        worker.isolation_capabilities = cast(dict[str, object], data.isolation_capabilities)
        worker.isolation_preflight_status = preflight_status
        worker.isolation_preflight_at = func.now()
        worker.rabbitmq_execution_v3 = execution_ready
        session.execute(
            update(WorkerCacheManagementOperation)
            .where(
                WorkerCacheManagementOperation.worker_id == worker.id,
                WorkerCacheManagementOperation.status == "running",
                or_(
                    WorkerCacheManagementOperation.target_kind.is_(None),
                    WorkerCacheManagementOperation.target_kind != "cleanup",
                ),
            )
            .values(status="pending")
        )
        session.execute(
            update(WorkerCleanupRequest)
            .where(
                WorkerCleanupRequest.worker_id == worker.id,
                WorkerCleanupRequest.status == "running",
            )
            .values(status="pending", error_code=None)
        )
    session.commit()
    session.refresh(worker)
    return worker


def heartbeat(
    session: Session,
    worker_id: int,
    isolation_capabilities: dict[str, bool] | None = None,
) -> None:
    worker = get_worker(session, worker_id)
    worker.status = "online"
    worker.last_heartbeat = func.now()
    if isolation_capabilities is not None:
        was_lite = worker.isolation_capabilities.get(LITE_PYTHON_CAPABILITY) is True
        is_lite = isolation_capabilities.get(LITE_PYTHON_CAPABILITY) is True
        if is_lite != was_lite:
            raise domain_error(409, "worker_capabilities_changed", "Worker must register again")
        worker.isolation_capabilities = cast(dict[str, object], isolation_capabilities)
        if int(worker.protocol_version or 1) >= 3:
            ready = isolation_capabilities_ready(isolation_capabilities)
            worker.isolation_preflight_status = (
                "unknown" if is_lite else "passed" if ready else "failed"
            )
            worker.isolation_preflight_at = func.now()
            worker.rabbitmq_execution_v3 = (
                lite_worker_enabled(worker.name, worker.capabilities, isolation_capabilities)
                if is_lite
                else ready
            )
    session.commit()


def mark_offline(session: Session, worker_id: int) -> None:
    worker = get_worker(session, worker_id)
    worker.status = "offline"
    session.commit()


def build_task_payload(
    session: Session,
    execution: Execution,
    *,
    worker: Worker | None = None,
    claim_token: str | None = None,
    cleanup_token: str | None = None,
) -> TaskPayload:
    """Assemble the task payload from the immutable version snapshot.

    Bound credential fields are decrypted here at claim time and travel
    inside the payload as ``secrets`` — an Execution only ever receives the
    secrets its own Adapter bound. The language-specific platform default
    dependency-source URL travels as ``index_url``.
    """
    version = session.get(AdapterVersion, execution.version_id)
    adapter = session.get(Adapter, execution.adapter_id)
    # Guaranteed by the restrict-delete foreign keys; a missing row here is
    # an invariant violation, not a user error.
    if version is None or adapter is None:
        raise RuntimeError("execution references a missing adapter version")
    worker = worker or session.get(Worker, execution.worker_id)
    if worker is None:
        raise RuntimeError("execution references a missing worker")
    input_files: list[TaskInputFile] = []
    if execution.input_source_type == "managed_files":
        rows = session.execute(
            select(ExecutionInputArtifactLease, ManagedInputArtifact)
            .join(
                ManagedInputArtifact,
                ManagedInputArtifact.id == ExecutionInputArtifactLease.artifact_id,
            )
            .where(ExecutionInputArtifactLease.execution_id == execution.id)
            .order_by(ExecutionInputArtifactLease.ordinal)
        ).all()
        input_files = [
            TaskInputFile(
                id=lease.artifact_id,
                ordinal=lease.ordinal,
                mount_name=_controlled_input_mount_name(lease.ordinal, artifact.original_filename),
                original_filename=artifact.original_filename,
                content_type=artifact.content_type,
                size_bytes=artifact.size_bytes,
                sha256=artifact.sha256,
            )
            for lease, artifact in rows
        ]
        snapshot_artifacts = execution.input_snapshot.get("artifacts", [])
        if not isinstance(snapshot_artifacts, list) or len(input_files) != len(snapshot_artifacts):
            raise domain_error(
                409,
                "execution_input_lease_unavailable",
                "Execution input Lease is unavailable",
            )
    timeout_seconds = execution.timeout_seconds_snapshot or (
        adapter.timeout_seconds
        if adapter.timeout_seconds is not None
        else settings.execution_timeout_seconds
    )
    return TaskPayload(
        execution_id=execution.id,
        adapter_id=execution.adapter_id,
        version_id=execution.version_id,
        language=adapter.language,
        code=version.code,
        requirements=version.requirements,
        runtime_config=version.runtime_config,
        input=execution.input,
        latest_version_id=adapter.latest_version_id,
        # M5.5.11: the Adapter-level timeout is authoritative for every
        # Execution (manual, schedule and webhook). The platform setting is
        # only a defensive fallback for rows predating the migration.
        execution_timeout_seconds=timeout_seconds,
        secrets={}
        if execution.dependency_check
        else secrets_service.resolve_execution_secrets(session, execution),
        builtin_package_snapshot=execution.builtin_package_snapshot,
        dependency_check=execution.dependency_check,
        index_url=None
        if execution.builtin_package_snapshot is not None
        else package_source_service.resolve_default_index_url(
            session,
            {
                "python": "pypi",
                "javascript": "npm",
                "java": "maven",
                "typescript": "npm",
                "go": "goproxy",
            }[adapter.language],
        ),
        locale=execution.locale,
        protocol_version=worker.protocol_version,
        claim_deadline_at=execution.claim_deadline_at,
        execution_deadline_at=execution.execution_deadline_at,
        recovery_grace_seconds_snapshot=execution.recovery_grace_seconds_snapshot,
        workspace_cleanup_attempt_timeout_seconds_snapshot=(
            execution.workspace_cleanup_attempt_timeout_seconds_snapshot
        ),
        workspace_cleanup_total_timeout_seconds_snapshot=(
            execution.workspace_cleanup_total_timeout_seconds_snapshot
        ),
        input_files=input_files,
        claim_token=claim_token,
        cleanup_token=cleanup_token,
    )


def claim_cleanup(session: Session, worker_id: int) -> CleanupTaskPayload | None:
    """Claim only adapter-private cleanup work, never an Execution."""
    worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
    if worker is None:
        raise domain_error(404, "worker_not_found", "Worker not found")
    candidate = session.execute(
        select(WorkerCleanupRequest.id, WorkerCleanupRequest.retry_operation_id)
        .where(
            WorkerCleanupRequest.worker_id == worker_id,
            WorkerCleanupRequest.status == "pending",
            WorkerCleanupRequest.v4_identity_id.is_(None),
        )
        .order_by(WorkerCleanupRequest.created_at.asc(), WorkerCleanupRequest.id.asc())
        .limit(1)
    ).one_or_none()
    if candidate is None:
        session.rollback()
        return None
    retry_id = candidate.retry_operation_id
    retry = None
    if retry_id is not None:
        retry = session.scalar(
            select(WorkerCacheManagementOperation)
            .where(WorkerCacheManagementOperation.operation_id == retry_id)
            .with_for_update()
        )
        if retry is None or retry.worker_id != worker_id or retry.status != "running":
            raise domain_error(
                409, "cleanup_retry_operation_invalid", "Cleanup retry operation is invalid"
            )
    cleanup = session.scalar(
        select(WorkerCleanupRequest)
        .where(WorkerCleanupRequest.id == candidate.id)
        .with_for_update(skip_locked=True)
    )
    if cleanup is None or cleanup.status != "pending" or cleanup.retry_operation_id != retry_id:
        session.rollback()
        return None
    cleanup.status = "running"
    cleanup.attempts += 1
    cleanup.error_code = None
    session.commit()
    return CleanupTaskPayload(
        cleanup_id=cleanup.id,
        adapter_id=cleanup.adapter_id,
        claim_attempt=cleanup.attempts,
        retry_operation_id=cleanup.retry_operation_id,
    )


def apply_cleanup_result(
    session: Session, worker_id: int, cleanup_id: int, report: CleanupResult
) -> WorkerCleanupRequest:
    """Record one secret-free Worker cleanup result.

    Failed filesystem cleanup is retried a bounded number of times. The
    Control Node never performs a fallback deletion because doing so would
    violate the Worker ownership and offline safety boundary.
    """
    worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
    if worker is None:
        raise domain_error(404, "worker_not_found", "Worker not found")
    retry_id = session.scalar(
        select(WorkerCleanupRequest.retry_operation_id).where(WorkerCleanupRequest.id == cleanup_id)
    )
    retry = None
    if retry_id is not None:
        retry = session.scalar(
            select(WorkerCacheManagementOperation)
            .where(WorkerCacheManagementOperation.operation_id == retry_id)
            .with_for_update()
        )
    cleanup = session.scalar(
        select(WorkerCleanupRequest).where(WorkerCleanupRequest.id == cleanup_id).with_for_update()
    )
    if cleanup is None:
        raise domain_error(404, "cleanup_not_found", "Worker cleanup request not found")
    if cleanup.worker_id != worker_id or cleanup.v4_identity_id is not None:
        raise domain_error(
            409,
            "cleanup_not_owned",
            "Worker cleanup request is assigned to another Worker",
        )
    if retry_id is not None and (
        retry is None or retry.worker_id != worker_id or cleanup.retry_operation_id != retry_id
    ):
        raise domain_error(
            409, "cleanup_retry_operation_invalid", "Cleanup retry operation is invalid"
        )
    governance = worker.isolation_capabilities.get("cache_governance_v1") is True
    if governance and report.claim_attempt is None:
        raise domain_error(422, "cleanup_claim_attempt_required", "Cleanup claim is required")
    if report.claim_attempt is not None and report.claim_attempt != cleanup.attempts:
        raise domain_error(409, "cleanup_stale_claim", "Cleanup claim is stale")
    if cleanup.status == "completed":
        return cleanup
    if cleanup.status != "running":
        raise domain_error(409, "cleanup_not_running", "Worker cleanup request is not running")

    if report.success:
        active_operation = session.scalar(
            select(WorkerCacheOperation.operation_id)
            .where(
                WorkerCacheOperation.worker_id == worker_id,
                WorkerCacheOperation.cleanup_id == cleanup.id,
                WorkerCacheOperation.phase == "acquired",
            )
            .limit(1)
        )
        if active_operation is not None:
            raise domain_error(
                409,
                "cleanup_in_progress",
                "Worker cleanup still has an active cache operation",
            )
        cleanup.status = "completed"
        cleanup.error_code = None
        cleanup.completed_at = func.now()
    else:
        cleanup.error_code = report.error_code or "cleanup_failed"
        cleanup.status = (
            "failed"
            if cleanup.retry_operation_id is not None
            else ("pending" if cleanup.attempts < 3 else "failed")
        )
    if retry is not None:
        retry.status = "completed" if report.success else "failed"
        retry.result = {
            "cleanup_id": cleanup.id,
            "attempts": cleanup.attempts,
            "success": report.success,
        }
        retry.error_code = None if report.success else cleanup.error_code
        retry.finished_at = func.now()
    session.commit()
    session.refresh(cleanup)
    return cleanup
