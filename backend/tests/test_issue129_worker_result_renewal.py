"""Attempt renewal should leave room for result handoff while the task runs."""

from threading import Event
from types import SimpleNamespace

import pytest

from dlr.worker import execution_supervision_v4 as supervision


@pytest.mark.parametrize(
    (
        "remaining",
        "preparation_only",
        "stops_while_waiting",
        "deadline_extension",
        "expected_offsets",
    ),
    [
        (13.0, False, False, 0.0, (1.0,)),
        (13.0, False, False, 0.0, (1.0, 2.0)),
        (13.0, False, False, 10.0, (1.0, 11.0)),
        (8.0, False, False, 0.0, (1.0,)),
        (20.0, False, False, 0.0, (8.0,)),
        (2.5, False, False, 0.0, (0.5,)),
        (13.0, True, False, 0.0, (11.0,)),
        (13.0, False, True, 0.0, (11.0,)),
        (20.0, False, True, 0.0, (15.0,)),
    ],
)
def test_result_budget_advances_only_live_task_renewals(
    monkeypatch,
    remaining,
    preparation_only,
    stops_while_waiting,
    deadline_extension,
    expected_offsets,
):
    now = 100.0
    deadline = now + remaining
    renewals = []
    attempt = SimpleNamespace(local_deadline=lambda: deadline)
    staged = SimpleNamespace(
        preparation_only=preparation_only,
        prepared=SimpleNamespace(attempt=attempt, renew_seconds=15),
    )
    owner = supervision.SupervisedExecution(staged, None, None, None, Event(), deadline)

    def wait(delay):
        nonlocal now
        now += delay
        if stops_while_waiting:
            owner._physical_done.set()
        return False

    def renew(session):
        nonlocal deadline
        assert session is attempt
        renewals.append(now)
        deadline += deadline_extension
        if len(renewals) == len(expected_offsets):
            owner._done.set()

    monkeypatch.setattr(supervision, "_v4_lease_clock", lambda: now)
    monkeypatch.setattr(owner._done, "wait", wait)
    monkeypatch.setattr(owner, "_renew_supervisor", renew)

    owner._renew()

    assert renewals == pytest.approx([100.0 + offset for offset in expected_offsets])
    assert not owner._stop.is_set()
