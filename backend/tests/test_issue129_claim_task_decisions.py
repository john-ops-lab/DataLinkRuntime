"""A non-executing Claim decision must fit the child path without task-model imports."""

import builtins
import io
import json
import os
import select
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.response import addinfourl
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from dlr.control.services.worker_lease_proof_v4 import LeaseProofBinding, issue_observation_proof
from dlr.worker import claim_http_v4, claim_task_child_v4, client
from dlr.worker.claim_preparation_v4 import ClaimPreparer


@pytest.fixture
def claim_request():
    key = Ed25519PrivateKey.generate()
    cluster, epoch, identity, instance = (uuid4() for _ in range(4))
    observed = datetime(2026, 1, 1, tzinfo=UTC)
    until = observed + timedelta(seconds=25)
    binding = LeaseProofBinding(
        cluster, epoch, 1, identity, instance, 1, 1, uuid4(), until, until, until
    )
    proof = issue_observation_proof(
        key=key.private_bytes_raw(), binding=binding, observed_at=observed
    )
    return {
        "base_url": "https://control.invalid",
        "worker_id": 1,
        "worker_identity_id": str(identity),
        "instance_id": str(instance),
        "generation": 1,
        "credential": "dlrw4_" + "a" * 64,
        "instance_proof": proof.token,
        "verification_key": key.public_key().public_bytes_raw().hex(),
        "cluster_id": str(cluster),
        "authority_epoch": str(epoch),
        "dispatch": {
            "schema_version": 1,
            "message_id": str(uuid4()),
            "execution_id": 42,
            "dispatch_generation": 3,
            "adapter_id": 1,
            "language": "python",
            "resource_class": "default",
            "target_worker_id": 1,
        },
        "wire_budget": 4096,
        "timeout": 5,
        "business_credentials": False,
        "managed_files": False,
    }


@pytest.mark.parametrize(
    ("decision", "retry", "payload", "valid"),
    [
        ("ACK_NOOP", None, None, True),
        ("DEFER", 3, None, True),
        ("REJECT_DLQ", None, None, True),
        ("PAUSE_CONSUMER", 0, None, True),
        ("ACK_NOOP", None, {}, False),
        ("PAUSE_CONSUMER", True, None, False),
    ],
)
def test_nonexecuting_decision_never_imports_task_models(
    monkeypatch, claim_request, decision, retry, payload, valid
):
    body = json.dumps(
        {
            "decision": decision,
            "reason": "test_decision",
            "retry_after_seconds": retry,
            "attempt_id": None,
            "cancel_requested": False,
            "payload": payload,
        }
    ).encode()
    headers = Message()
    headers["Content-Length"] = str(len(body))
    response = addinfourl(io.BytesIO(body), headers, claim_request["base_url"], code=200)
    stages = []

    def unavailable_name(_op, name, *_args):
        stages.append(name.value.split(b".")[0])
        raise OSError("process naming unavailable")

    def open_response(request, *, timeout):
        assert stages[-1] == b"cqo"
        return response

    observer = SimpleNamespace(prctl=unavailable_name)
    monkeypatch.setattr(client, "_open_v4", open_response)

    original_import = builtins.__import__
    task_modules = {"dlr.control.schemas.reliable_runtime", "dlr.worker.task_fingerprint_v4"}

    def without_task_models(name, globals=None, locals=None, fromlist=(), level=0):
        if name in task_modules or any(f"{name}.{item}" in task_modules for item in fromlist or ()):
            raise AssertionError(f"Non-executing decision imported {name} {fromlist}")
        return original_import(name, globals, locals, fromlist, level)

    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(2)
        child.settimeout(2)
        claim_task_child_v4._send(parent, claim_request)
        with monkeypatch.context() as imports:
            imports.setattr(builtins, "__import__", without_task_models)
            if not valid:
                with pytest.raises(ValueError, match="^Claim response unavailable$"):
                    claim_task_child_v4._prepare(child, observer)
                assert stages == [b"cqi", b"cqr", b"cqv", b"cqo", b"cqh", b"cqb"]
                return
            claim_task_child_v4._prepare(child, observer)
        assert stages == [b"cqi", b"cqr", b"cqv", b"cqo", b"cqh", b"cqb", b"cqp"]
        assert claim_task_child_v4._receive(parent) == {
            "state": "decision",
            "decision": decision,
            "reason": "test_decision",
            "retry_after_seconds": retry,
        }


def test_stage_name_contains_only_fixed_code_and_bounded_boot_time(monkeypatch):
    names = []
    libc = SimpleNamespace(prctl=lambda op, arg, *_args: names.append(arg.value))
    clock = claim_task_child_v4.time
    monkeypatch.setattr(clock, "CLOCK_BOOTTIME", 7, raising=False)
    ticks = iter([2**44 - 1, 2**44])
    monkeypatch.setattr(clock, "clock_gettime_ns", lambda _clock: next(ticks) * 1_000_000)
    for _ in range(2):
        claim_task_child_v4._mark_stage(libc, b"o")
    claim_task_child_v4._mark_stage(libc, b"unrecognized")
    assert names == [b"cqo.fffffffffff", b"cqo"]
    assert len(names[0]) == 15


@pytest.mark.skipif(sys.platform != "linux", reason="requires real Linux pidfd and task comm")
def test_reads_only_live_owned_child_stage_at_linux_comm_limit():
    # Hold each marker until the parent reads it. Use the exact module under test,
    # including when pytest loaded it from an isolated source tree.
    code = """
import ctypes, runpy, sys
from unittest.mock import patch
mark = runpy.run_path(sys.argv[1])["_mark_stage"]
libc = ctypes.CDLL(None)
assert libc.prctl(4, 0, 0, 0, 0) == 0
with patch("time.clock_gettime_ns", return_value=(2**44 - 1) * 1_000_000):
    mark(libc, b"o")
print("ready", flush=True)
sys.stdin.readline()
libc.prctl(15, ctypes.c_char_p(b"unknown"), 0, 0, 0)
print("ready", flush=True)
sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, claim_task_child_v4.__file__],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            assert select.select([child.stdout], [], [], 10)[0]
            assert child.stdout.readline() == b"ready\n"
            ticket = claim_http_v4._Spawn(process=child)
            tick = 2**44 - 1
            start, sampled = (tick - 5) / 1000, (tick + 2) / 1000
            assert Path(f"/proc/{child.pid}/comm").read_bytes() == b"cqo.fffffffffff\n"
            pidfd = os.pidfd_open(child.pid)
            try:
                read = ClaimPreparer._child_stage
                assert read(ticket, pidfd, start, sampled) == ("http_open", 2)
                assert read(ticket, pidfd, start, start) == ("unknown", None)
                wrong = os.pidfd_open(os.getpid())
                try:
                    assert read(ticket, wrong, start, sampled) == ("unknown", None)
                finally:
                    os.close(wrong)
                ticket.release.set()
                assert read(ticket, pidfd, start, sampled) == ("unknown", None)
                ticket.release.clear()
                child.stdin.write(b"next\n")
                child.stdin.flush()
                assert select.select([child.stdout], [], [], 10)[0]
                assert child.stdout.readline() == b"ready\n"
                assert read(ticket, pidfd, start, sampled) == ("unknown", None)
                child.stdin.close()
                assert child.wait(timeout=5) == 0
                assert read(ticket, pidfd, start, sampled) == ("unknown", None)
            finally:
                os.close(pidfd)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
