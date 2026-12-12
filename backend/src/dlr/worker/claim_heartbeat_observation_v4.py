"""Per-call diagnostics for synchronous Claim-margin renewals, never used as authority."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


def _boottime_ns() -> int | None:
    # Never use the injected authority clock or mix clock domains.
    try:
        clock = getattr(time, "CLOCK_BOOTTIME", None)
        return None if clock is None else time.clock_gettime_ns(clock)
    except Exception:
        return None


@dataclass(slots=True)
class _HeartbeatExchange:
    entered: int | None
    guarded: int | None = None
    locked: int | None = None
    sent: int | None = None
    returned: int | None = None
    installed: int | None = None
    finished: int | None = None
    prior_revision: int | None = None
    installed_revision: int | None = None
    candidate_age_us: int | None = None

    @contextmanager
    def timed_guard(self, guard: AbstractContextManager[None]) -> Iterator[None]:
        with guard:
            self.guarded = _boottime_ns()
            yield

    def log_fields(self) -> dict[str, object]:
        boundaries = (
            self.entered,
            self.guarded,
            self.locked,
            self.sent,
            self.returned,
            self.installed,
            self.finished,
        )
        return {
            "prior_revision": self.prior_revision,
            "installed_revision": self.installed_revision,
            "candidate_age_us": self.candidate_age_us,
            # Coupled lock, instance lock, request prep, full parent HTTP call,
            # verified installation, then return to the caller (including unlock).
            "phase_ms": [
                None if a is None or b is None or b < a else (b - a + 500_000) // 1_000_000
                for a, b in zip(boundaries, boundaries[1:], strict=False)
            ],
        }


@dataclass(slots=True)
class ClaimHeartbeatObservation:
    transport_calls: int = 0
    # Last three exchanges in this call. null means no validated, reaped child interval.
    # Tuple entries are parent start -> pre-HTTP, pre-HTTP -> body end, body end -> reap.
    transport_ms: list[tuple[int, int, int] | None] = field(default_factory=list)
    # At the pre-install check: effective nominal, previous nominal, signed guard.
    cutoff_ms: tuple[int, int, int] | None = None
    earliest: tuple[str, ...] = ()

    exchanges: list[_HeartbeatExchange] = field(default_factory=list)
    _last_reaped: float | None = None
    post_reap_ms: int | None = None

    def begin_exchange(self) -> _HeartbeatExchange:
        sample = _HeartbeatExchange(entered=_boottime_ns())
        if len(self.exchanges) == 3:
            self.exchanges.pop(0)
        self.exchanges.append(sample)
        return sample

    def start_transport(self) -> None:
        self._last_reaped = None
        self.post_reap_ms = None
        self.transport_calls += 1
        if len(self.transport_ms) == 3:
            self.transport_ms.pop(0)
        self.transport_ms.append(None)

    def observe_transport(
        self, started: float, sent_ns: int, received_ns: int, reaped: float
    ) -> None:
        lower = math.floor(started * 1_000_000_000)
        upper = math.ceil(reaped * 1_000_000_000)
        if lower <= sent_ns <= received_ns <= upper:
            self._last_reaped = reaped
            self.transport_ms[-1] = (
                round((sent_ns - lower) / 1_000_000),
                round((received_ns - sent_ns) / 1_000_000),
                round((upper - received_ns) / 1_000_000),
            )

    def finish_call(self, finished: float | None) -> None:
        if self.exchanges:
            self.exchanges[-1].finished = _boottime_ns()
        if finished is not None and self._last_reaped is not None and finished >= self._last_reaped:
            self.post_reap_ms = round((finished - self._last_reaped) * 1000)

    def log_fields(self) -> dict[str, object]:
        return {
            "exchanges": [sample.log_fields() for sample in self.exchanges],
            "transport_calls": self.transport_calls,
            "transport_ms": self.transport_ms,
            "post_reap_ms": self.post_reap_ms,
            "cutoff_ms": self.cutoff_ms,
            "earliest": self.earliest,
        }

    def observe_cutoffs(
        self, checked: float, nominal: float, predecessor: float, signed_guard: float
    ) -> None:
        self.cutoff_ms = (
            round((nominal - checked) * 1000),
            round((predecessor - checked) * 1000),
            round((signed_guard - checked) * 1000),
        )
        earliest = min(nominal, predecessor, signed_guard)
        self.earliest = tuple(
            name
            for name, cutoff in (
                ("nominal", nominal),
                ("predecessor", predecessor),
                ("signed_guard", signed_guard),
            )
            if cutoff == earliest
        )


current_claim_heartbeat: ContextVar[ClaimHeartbeatObservation | None] = ContextVar(
    "current_claim_heartbeat", default=None
)
