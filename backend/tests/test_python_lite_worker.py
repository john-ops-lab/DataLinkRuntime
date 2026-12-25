from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dlr.common.config import settings
from dlr.control.schemas.worker import LITE_PYTHON_CAPABILITY, isolation_capabilities_ready
from dlr.control.services.reliable_execution import default_resource_profile
from dlr.control.services.worker import lite_worker_enabled
from dlr.worker.agent import WorkerConfig
from dlr.worker.executor import RuntimeSettings
from dlr.worker.lite_executor import run
from dlr.worker.workspace import workspace_path


def _payload(code: str, timeout: int = 5) -> dict[str, Any]:
    return {
        "execution_id": 1,
        "attempt_id": 2,
        "attempt_no": 1,
        "fencing_token": 1,
        "lease_expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
        "lease_seconds": 60,
        "renew_seconds": 15,
        "claim_token": "claim-test",
        "cleanup_token": "cleanup-test",
        "adapter_id": 1,
        "version_id": 1,
        "language": "python",
        "code": code,
        "requirements": "",
        "runtime_config": {},
        "input": {"name": "vm0"},
        "execution_timeout_seconds": timeout,
        "input_source_type": "json",
        "input_snapshot": {},
        "resource_profile": default_resource_profile(timeout),
        "secrets": {"API_TOKEN": "mock-business-token"},
    }


def test_lite_is_explicit_and_does_not_report_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    config = WorkerConfig(lite=True)
    config.run_preflight()
    assert config.execution_slots == 1
    assert config.capabilities() == ["python"]
    assert config.isolation_capabilities == {LITE_PYTHON_CAPABILITY: True}
    assert not isolation_capabilities_ready(config.isolation_capabilities)
    monkeypatch.setattr(settings, "lite_worker_name", "expected")
    assert lite_worker_enabled("expected", config.capabilities(), config.isolation_capabilities)
    assert not lite_worker_enabled("other", config.capabilities(), config.isolation_capabilities)
    assert not lite_worker_enabled("expected", ["python", "go"], config.isolation_capabilities)
    monkeypatch.setattr(settings, "worker_remote_v4_enabled", True)
    assert not lite_worker_enabled("expected", config.capabilities(), config.isolation_capabilities)


def test_lite_executes_python_with_bound_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DLR_WORKER_TOKEN", "must-not-reach-the-adapter")
    config = RuntimeSettings(tmp_path, 10, 10)
    observed_logs: list[bool] = []

    def observe_progress(stdout: str, stderr: str) -> bool:
        if stdout:
            observed_logs.append(bool(list(tmp_path.rglob(".log"))))
        return False

    result = run(
        _payload(
            "import os\n"
            "def handle(context, value):\n"
            "    print(os.environ['DLR_SECRET_API_TOKEN'])\n"
            "    return {'name': value['name'], 'worker_token': os.getenv('DLR_WORKER_TOKEN')}\n"
        ),
        config,
        progress_callback=observe_progress,
    )
    assert result["status"] == "succeeded", result
    assert result["output"] == {"name": "vm0", "worker_token": None}
    assert "mock-business-token" not in result["stdout"]
    assert observed_logs and not any(observed_logs)
    assert result["workspace_cleanup_status"] == "completed"
    assert not workspace_path(tmp_path, 1, attempt_id=2).exists()


@pytest.mark.parametrize("lite_first", [True, False])
def test_worker_name_cannot_change_execution_mode(
    api_client: Any, monkeypatch: pytest.MonkeyPatch, lite_first: bool
) -> None:
    monkeypatch.setattr(settings, "lite_worker_name", "python-lite")
    headers = {"Authorization": f"Bearer {settings.worker_token}"}
    payload = {"name": "python-lite", "protocol_version": 3, "capabilities": ["python"]}
    lite_flags = {LITE_PYTHON_CAPABILITY: True}
    original = payload | {"isolation_capabilities": lite_flags if lite_first else {}}
    switched = payload | {"isolation_capabilities": {} if lite_first else lite_flags}
    endpoint = "/api/workers/register"
    registered = api_client.post(endpoint, headers=headers, json=original)
    assert registered.status_code == 200
    rejected = api_client.post(endpoint, headers=headers, json=switched)
    assert rejected.status_code == 409
    assert "worker_execution_mode_conflict" in rejected.text
    retried = api_client.post(endpoint, headers=headers, json=original)
    assert retried.status_code == 200
    assert retried.json()["id"] == registered.json()["id"]


def test_lite_times_out_and_runs_next_task(tmp_path: Path) -> None:
    config = RuntimeSettings(tmp_path, 10, 10)
    result = run(
        _payload("import time\ndef handle(context, value): time.sleep(60)", timeout=1), config
    )
    assert result["status"] == "timeout", result
    assert result["workspace_cleanup_status"] == "completed"
    next_task = _payload("def handle(context, value): return value")
    next_task["attempt_id"] = 3
    assert run(next_task, config)["status"] == "succeeded"


def test_lite_rejects_dynamic_dependencies_before_running(tmp_path: Path) -> None:
    task = _payload("def handle(context, value): raise AssertionError()")
    task["requirements"] = "example==1.0"
    result = run(task, RuntimeSettings(tmp_path, 10, 10))
    assert result["error_code"] == "lite_task_unsupported"
    assert list(tmp_path.iterdir()) == []
