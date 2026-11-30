"""Two-clock budget for one evaluation.

Long-horizon cases need two independent deadlines, because they answer
different questions:

``run_budget``
    How long the *system under test* was allowed to work. Derived from the
    target ``agent_runs`` row: its wall clock, its attempt count, and any
    ``timeout_seconds`` / ``budget`` the case declares. This clock is started
    first, so the measurement covers the agent run even when it happened hours
    before the eval was queued.

``eval_budget``
    How long *this evaluation* may keep a worker busy: reading spans, building
    the test case, and running deepeval metrics. Defaults to
    ``EVAL_MAX_RUN_SECONDS`` (900 s) so every existing case keeps its old
    behaviour. A case may override it from ``metadata``.

Resolution order for each clock (first hit wins):

1. ``golden_snapshot["metadata"]`` of the queued eval (frozen at enqueue time)
2. ``run.request_payload["metadata"]`` of the target run (same keys)
3. the worker configuration (``EVAL_MAX_RUN_SECONDS`` and friends)

Accepted keys, all optional:

===========================  ============  ===================================================
key                          clock         meaning
===========================  ============  ===================================================
``timeout_seconds``          both          shared default for either clock
``run_timeout_seconds``      run           override for the run clock only
``budget.timeout_seconds``   run           nested form, same as ``run_timeout_seconds``
``budget.run_seconds``       run           explicit wall clock for the agent run
``budget.eval_seconds``      eval          worker time for this eval only
===========================  ============  ===================================================

The module is standard-library only so the server, the CLI and the worker can
all import it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Absolute ceilings. A case may always ask for *less* time; asking for more
# than this is a configuration bug, not a long task.
MIN_BUDGET_SECONDS = 1
MAX_BUDGET_SECONDS = 7 * 24 * 3600

def _coerce_seconds(value: Any) -> int | None:
    """Return a clipped integer number of seconds, or ``None`` if unusable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds != seconds:  # NaN
        return None
    seconds = int(round(seconds))
    return max(MIN_BUDGET_SECONDS, min(MAX_BUDGET_SECONDS, seconds))


def metadata_seconds(metadata: Any, key: str) -> int | None:
    """Read one budget key from a case/run metadata mapping.

    ``key`` is either a flat key (``run_timeout_seconds``) or a dotted path
    into a nested ``budget`` object (``budget.eval_seconds``).
    """
    if not isinstance(metadata, dict):
        return None
    section: Any = metadata
    parts = key.split(".")
    for part in parts[:-1]:
        section = section.get(part) if isinstance(section, dict) else None
    return _coerce_seconds(section.get(parts[-1])) if isinstance(section, dict) else None


def _first(mappings: list[Any], key: str) -> tuple[int | None, str | None]:
    for source, metadata in mappings:
        seconds = metadata_seconds(metadata, key)
        if seconds is not None:
            return seconds, f"{source}:{key}"
    return None, None


def _elapsed_seconds(value: Any, *, now: datetime | None = None) -> float | None:
    """Seconds between ``value`` and now; naive timestamps are read as UTC."""
    if not isinstance(value, datetime):
        return None
    reference = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return max(0.0, (reference - value).total_seconds())


@dataclass(frozen=True)
class EvalBudget:
    """Resolved budgets for one eval. Durations are seconds, clocks monotonic."""

    run_seconds: int
    eval_seconds: int
    run_source: str
    eval_source: str
    # Wall clock the target run actually consumed before this eval started.
    run_elapsed_seconds: float = 0.0
    run_attempt: int = 1
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def run_remaining_seconds(self) -> float:
        return max(0.0, self.run_seconds - self.run_elapsed_seconds)

    @property
    def run_over_budget(self) -> bool:
        return self.run_elapsed_seconds > self.run_seconds

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_seconds": self.run_seconds,
            "eval_seconds": self.eval_seconds,
            "run_source": self.run_source,
            "eval_source": self.eval_source,
            "run_elapsed_seconds": round(self.run_elapsed_seconds, 3),
            "run_remaining_seconds": round(self.run_remaining_seconds, 3),
            "run_attempt": self.run_attempt,
            "run_over_budget": self.run_over_budget,
            "warnings": list(self.warnings),
        }


def resolve_budget(
    *,
    golden_snapshot: dict[str, Any] | None,
    run: Any,
    config: Any,
    now: datetime | None = None,
) -> EvalBudget:
    """Resolve both clocks for one eval.

    ``config`` needs ``max_run_seconds`` and, when long-horizon tasks are
    enabled, ``run_timeout_seconds`` / ``max_run_attempts``. Missing
    attributes fall back to the historic single-clock behaviour.
    """
    golden_metadata = (golden_snapshot or {}).get("metadata") if isinstance(golden_snapshot, dict) else None
    payload = getattr(run, "request_payload", None)
    run_metadata = payload.get("metadata") if isinstance(payload, dict) else None
    mappings: list[tuple[str, Any]] = [("golden", golden_metadata), ("run", run_metadata)]

    warnings: list[str] = []
    default_eval_seconds = int(getattr(config, "max_run_seconds", 900))
    default_run_seconds = int(
        getattr(config, "run_timeout_seconds", default_eval_seconds) or default_eval_seconds
    )

    shared, shared_source = _first(mappings, "timeout_seconds")
    run_override, run_override_source = _first(mappings, "run_timeout_seconds")
    nested_run, nested_run_source = _first(mappings, "budget.run_seconds")
    nested_eval, nested_eval_source = _first(mappings, "budget.eval_seconds")
    nested_shared, nested_shared_source = _first(mappings, "budget.timeout_seconds")

    run_seconds, run_source = default_run_seconds, "config:EVAL_RUN_TIMEOUT_SECONDS"
    for value, source in (
        (nested_run, nested_run_source),
        (run_override, run_override_source),
        (nested_shared, nested_shared_source),
        (shared, shared_source),
    ):
        if value is not None and source is not None:
            run_seconds, run_source = value, source
            break

    eval_seconds, eval_source = default_eval_seconds, "config:EVAL_MAX_RUN_SECONDS"
    for value, source in ((nested_eval, nested_eval_source),):
        if value is not None and source is not None:
            eval_seconds, eval_source = value, source
            break

    # The worker can never be asked for more time than its own hard ceiling.
    ceiling = int(getattr(config, "max_eval_seconds", 0) or 0)
    if ceiling and eval_seconds > ceiling:
        warnings.append(
            f"case asked for {eval_seconds}s of worker time; clamped to EVAL_MAX_EVAL_SECONDS={ceiling}."
        )
        eval_seconds, eval_source = ceiling, f"{eval_source} (clamped)"
    run_ceiling = int(getattr(config, "max_run_budget_seconds", 0) or 0)
    if run_ceiling and run_seconds > run_ceiling:
        warnings.append(
            f"case asked for {run_seconds}s of agent run time; clamped to EVAL_MAX_RUN_BUDGET_SECONDS={run_ceiling}."
        )
        run_seconds, run_source = run_ceiling, f"{run_source} (clamped)"

    elapsed = _elapsed_seconds(getattr(run, "started_at", None), now=now) if run is not None else None
    if elapsed is None:
        elapsed = _elapsed_seconds(getattr(run, "created_at", None), now=now) or 0.0
    attempt = int(getattr(run, "attempt", None) or 1)

    return EvalBudget(
        run_seconds=run_seconds,
        eval_seconds=eval_seconds,
        run_source=run_source,
        eval_source=eval_source,
        run_elapsed_seconds=float(elapsed),
        run_attempt=attempt,
        warnings=tuple(warnings),
    )
