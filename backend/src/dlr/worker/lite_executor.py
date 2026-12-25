"""Execute trusted Python scripts in a single-slot Worker container."""

import json
import logging
import os
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from dlr.control.schemas.reliable_runtime import V3TaskPayload
from dlr.worker import executor, workspace

logger = logging.getLogger(__name__)


def _stop_process_group(process: subprocess.Popen[bytes]) -> None:
    # start_new_session gives the group the child's PID, even if the leader
    # has already exited and a descendant still holds the log pipe.
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=2)


def run(
    payload: dict[str, Any],
    config: executor.RuntimeSettings,
    progress_callback: executor.ProgressCallback | None = None,
    *,
    input_downloader: workspace.InputDownloader | None = None,
    builtin_downloader: workspace.InputDownloader | None = None,
) -> dict[str, Any]:
    task = V3TaskPayload.model_validate(payload)
    if (
        task.language != "python"
        or task.requirements.strip()
        or task.input_source_type == "managed_files"
        or task.input_files
        or task.dependency_check
        or task.builtin_package_snapshot is not None
    ):
        return {
            "status": "failed",
            "error_code": "lite_task_unsupported",
            "error": "Python Lite requires preinstalled dependencies and JSON input",
            "workspace_cleanup_status": "completed",
        }

    profile = task.resource_profile
    root = workspace.workspace_path(
        config.runtime_root, task.execution_id, attempt_id=task.attempt_id
    )
    journal = config.workspace_cleanup_journal_root or config.runtime_root / "cleanup-journal"
    try:
        workspace.write_cleanup_journal(
            journal, task.execution_id, root, task.cleanup_token, attempt_id=task.attempt_id
        )
        layout = workspace.create_workspace(
            config.runtime_root,
            task.execution_id,
            attempt_id=task.attempt_id,
            attempt_timeout_seconds=profile.workspace_cleanup_attempt_timeout_seconds,
            total_timeout_seconds=profile.workspace_cleanup_total_timeout_seconds,
        )
    except (OSError, workspace.WorkspaceError):
        return {
            "status": "failed",
            "error_code": "workspace_cleanup_failed",
            "error": "Could not prepare the Python Lite workspace",
            "workspace_cleanup_status": "deferred",
            "workspace_cleanup_error_code": "workspace_cleanup_failed",
        }

    secret_values = sorted(
        {value for value in task.secrets.values() if value}, key=len, reverse=True
    )
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TZ") if key in os.environ}
    env.update(HOME=str(layout.root), TMPDIR=str(layout.temp), PYTHONUNBUFFERED="1")
    env.update({f"DLR_SECRET_{key}": value for key, value in task.secrets.items()})
    process: subprocess.Popen[bytes] | None = None
    group_stopped = False
    try:
        (root / "adapter.py").write_text(task.code, encoding="utf-8")
        (root / "input.json").write_text(json.dumps(task.input), encoding="utf-8")
        (root / "runtime_config.json").write_text(json.dumps(task.runtime_config), encoding="utf-8")
        process = subprocess.Popen(  # noqa: S603 - fixed interpreter and packaged harness
            [sys.executable, str(executor.HARNESS_PATH), str(root)],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        child = process

        def stop() -> None:
            nonlocal group_stopped
            if not group_stopped:
                _stop_process_group(child)
                group_stopped = True

        code, timed_out, cancelled, logs = executor._wait_with_progress(
            child,
            Path(os.devnull),
            min(task.execution_timeout_seconds, profile.execution_timeout_seconds),
            progress_callback,
            secret_values,
            kill_callback=stop,
            max_bytes=profile.stream_max_bytes,
        )
        result: dict[str, Any] = {"stdout": logs, "stderr": ""}
        if cancelled:
            result.update(status="cancelled", error_code="execution_cancelled", error="Cancelled")
        elif timed_out:
            result.update(
                status="timeout", error_code="execution_timeout", error="Script timed out"
            )
        elif code != 0:
            result.update(status="failed", error="Python script exited with code " + str(code))
        else:
            raw, size, truncated = executor._read_bounded_file(
                root / "output.json", profile.output_max_bytes
            )
            if truncated:
                result.update(
                    status="succeeded",
                    error_code="output_too_large",
                    output_size=size,
                    output_truncated=True,
                )
            else:
                output = executor._redact_json_value(json.loads(raw), secret_values)
                result.update(status="succeeded", output=output)
    except (OSError, ValueError, subprocess.SubprocessError):
        result = {"status": "failed", "error": "Could not run the script or read its JSON result"}
    finally:
        if process is not None and not group_stopped:
            try:
                _stop_process_group(process)
            except (OSError, subprocess.TimeoutExpired):
                # Exit the container to stop the remaining processes. Leave the
                # journal and control lease intact for restart recovery.
                logger.error("Python Lite process group could not be stopped")
                os._exit(1)

    cleanup = workspace.cleanup_workspace(
        root,
        attempt_timeout_seconds=profile.workspace_cleanup_attempt_timeout_seconds,
        total_timeout_seconds=profile.workspace_cleanup_total_timeout_seconds,
    )
    result.update(
        workspace_cleanup_status=cleanup.status, workspace_cleanup_error_code=cleanup.error_code
    )
    return result
