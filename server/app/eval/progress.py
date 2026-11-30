"""Per-eval progress: checkpoints and phase events.

Long evaluations are useless if the only thing they report is a terminal
verdict. This module owns the write/read side of ``eval_run_checkpoints`` and
``eval_run_phases`` (migration ``019``), plus the pure helpers that turn a
persisted agent run into phases.

Everything here is standard-library + SQLAlchemy so both the API process and
the eval worker can import it. Nothing writes during the model run itself: the
phases are derived from the already-persisted span tree, and the worker adds
its own evaluation-phase events as it goes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import EvalRunCheckpoint, EvalRunPhase

PHASE_PENDING = "pending"
PHASE_RUNNING = "running"
PHASE_COMPLETED = "completed"
PHASE_FAILED = "failed"

# Worker-side evaluation phases. ``run.*`` phases mirror the agent run.
EVAL_PHASES = ("queued", "claimed", "loading", "scoring", "settling")


@dataclass
class PhaseEvent:
    name: str
    status: str = PHASE_RUNNING
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _seconds(value: Any) -> float | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return None


# --------------------------------------------------------------------------- spans


def run_phases(spans: Iterable[Any]) -> list[PhaseEvent]:
    """Summarise an agent run's span tree as ordered phases.

    One phase per LLM iteration (``llm.turn.N``) plus the tool calls it
    triggered, so a 40-step long-horizon run reads as 40 rows instead of one
    opaque "completed". Falls back to ``llm:*`` spans when the runtime did not
    number its iterations, and emits nothing for a span tree without LLM spans.
    """
    rows = list(spans)
    llm = [row for row in rows if getattr(row, "span_type", None) == "llm"]
    if not llm:
        return []
    root = next((row for row in rows if getattr(row, "span_type", None) == "agent"), None)
    phases: list[PhaseEvent] = []
    if root is not None:
        started, ended = getattr(root, "started_at", None), getattr(root, "ended_at", None)
        phases.append(
            PhaseEvent(
                name="run.agent",
                status=_status(root),
                started_at=started,
                ended_at=ended,
                duration_ms=getattr(root, "duration_ms", None) or _duration_ms(started, ended),
                detail={"span_id": getattr(root, "span_id", None)},
            )
        )
    tools = [row for row in rows if getattr(row, "span_type", None) == "tool"]
    for span in llm:
        iteration = getattr(span, "iteration", None)
        label = f"run.turn.{iteration}" if iteration is not None else f"run.{getattr(span, 'span_id', 'llm')}"
        output = getattr(span, "output", None) or {}
        attributes = getattr(span, "attributes", None) or {}
        detail: dict[str, Any] = {
            "span_id": getattr(span, "span_id", None),
            "model": attributes.get("model") if isinstance(attributes, dict) else None,
            "usage": attributes.get("usage") if isinstance(attributes, dict) else None,
            "tool_calls": [],
        }
        if isinstance(output, dict) and output.get("finish_reason"):
            detail["finish_reason"] = output["finish_reason"]
        started = getattr(span, "started_at", None)
        ended = getattr(span, "ended_at", None)
        # Attribute tool spans to the iteration that was open when they started.
        for tool in tools:
            tool_started = getattr(tool, "started_at", None)
            if started is not None and tool_started is not None and tool_started >= started:
                if ended is not None and tool_started > ended:
                    continue
                detail["tool_calls"].append(
                    {
                        "name": getattr(tool, "name", "tool"),
                        "status": getattr(tool, "status", None),
                        "span_id": getattr(tool, "span_id", None),
                        "duration_ms": getattr(tool, "duration_ms", None),
                    }
                )
        phases.append(
            PhaseEvent(
                name=label,
                status=_status(span),
                started_at=started,
                ended_at=ended,
                duration_ms=getattr(span, "duration_ms", None) or _duration_ms(started, ended),
                detail=detail,
            )
        )
    return phases


def _status(span: Any) -> str:
    status = getattr(span, "status", None)
    return PHASE_COMPLETED if status in (None, "completed", "running") else status


def _duration_ms(started: Any, ended: Any) -> int | None:
    start, end = _seconds(started), _seconds(ended)
    if start is None or end is None:
        return None
    return int(max(0.0, end - start) * 1000)


# ------------------------------------------------------------------------ writes


def record_phase(
    eval_id: uuid.UUID | str,
    name: str,
    status: str = PHASE_RUNNING,
    *,
    attempt: int = 1,
    detail: dict[str, Any] | None = None,
    duration_ms: int | None = None,
    session_factory: Any = None,
) -> int | None:
    """Upsert one phase row for ``eval_id``. Returns the row id, or None on error."""
    factory = session_factory or SessionLocal
    now = utcnow()
    try:
        with factory() as db:
            row = db.scalar(
                select(EvalRunPhase).where(
                    EvalRunPhase.eval_id == _uuid(eval_id),
                    EvalRunPhase.phase == name,
                    EvalRunPhase.attempt == attempt,
                )
            )
            if row is None:
                row = EvalRunPhase(
                    eval_id=_uuid(eval_id),
                    phase=name,
                    attempt=attempt,
                    status=status,
                    started_at=now,
                    updated_at=now,
                )
                db.add(row)
            row.status = status
            row.updated_at = now
            if detail is not None:
                row.detail = detail
            if duration_ms is not None:
                row.duration_ms = duration_ms
            if status in (PHASE_COMPLETED, PHASE_FAILED):
                row.ended_at = now
            db.commit()
            return row.id
    except Exception:  # noqa: BLE001 - progress must never fail an eval
        return None


def record_checkpoint(
    eval_id: uuid.UUID | str,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    session_factory: Any = None,
) -> int | None:
    factory = session_factory or SessionLocal
    try:
        with factory() as db:
            row = EvalRunCheckpoint(eval_id=_uuid(eval_id), kind=kind, payload=payload or {}, created_at=utcnow())
            db.add(row)
            db.commit()
            return row.id
    except Exception:  # noqa: BLE001
        return None


def seed_run_phases(
    eval_id: uuid.UUID | str, phases: list[PhaseEvent], *, attempt: int = 1, session_factory: Any = None
) -> int:
    """Insert the run's phases if this eval attempt has none yet (idempotent per name)."""
    factory = session_factory or SessionLocal
    written = 0
    try:
        with factory() as db:
            existing = {
                row.phase
                for row in db.scalars(
                    select(EvalRunPhase).where(
                        EvalRunPhase.eval_id == _uuid(eval_id),
                        EvalRunPhase.attempt == attempt,
                    )
                ).all()
            }
            for event in phases:
                if event.name in existing:
                    continue
                db.add(
                    EvalRunPhase(
                        eval_id=_uuid(eval_id),
                        phase=event.name,
                        attempt=attempt,
                        status=event.status,
                        started_at=event.started_at or utcnow(),
                        ended_at=event.ended_at,
                        duration_ms=event.duration_ms,
                        detail=event.detail,
                        updated_at=utcnow(),
                    )
                )
                written += 1
            db.commit()
    except Exception:  # noqa: BLE001
        return 0
    return written


# ------------------------------------------------------------------------- reads


@dataclass
class EvalProgress:
    total_phases: int
    completed_phases: int
    failed_phases: int
    current_phase: str | None
    last_heartbeat_age_seconds: float | None
    elapsed_seconds: float | None
    budget: dict[str, Any]
    phases: list[dict[str, Any]]
    checkpoints: list[dict[str, Any]]

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_phases": self.total_phases,
            "completed_phases": self.completed_phases,
            "failed_phases": self.failed_phases,
            "current_phase": self.current_phase,
            "last_heartbeat_age_seconds": self.last_heartbeat_age_seconds,
            "elapsed_seconds": self.elapsed_seconds,
            "budget": self.budget,
            "phases": self.phases,
            "checkpoints": self.checkpoints,
        }


def load_progress(row: Any, *, checkpoint_limit: int = 50, session_factory: Any = None) -> EvalProgress:
    """Assemble the progress view for one ``EvalRun`` (API side, read-only)."""
    factory = session_factory or SessionLocal
    now = utcnow()
    with factory() as db:
        phases = list(
            db.scalars(
                select(EvalRunPhase)
                .where(EvalRunPhase.eval_id == row.id)
                .order_by(EvalRunPhase.started_at.asc(), EvalRunPhase.id.asc())
            ).all()
        )
        checkpoints = list(
            db.scalars(
                select(EvalRunCheckpoint)
                .where(EvalRunCheckpoint.eval_id == row.id)
                .order_by(EvalRunCheckpoint.created_at.desc(), EvalRunCheckpoint.id.desc())
                .limit(checkpoint_limit)
            ).all()
        )

    snapshot = row.golden_snapshot if isinstance(row.golden_snapshot, dict) else {}
    budget = snapshot.get("metadata", {}).get("budget") if isinstance(snapshot.get("metadata"), dict) else None
    heartbeat_at = getattr(row, "heartbeat_at", None)
    started_at = getattr(row, "started_at", None)
    ended_at = getattr(row, "finished_at", None)
    if started_at is not None:
        elapsed = ((ended_at or now) - started_at).total_seconds()
    else:
        elapsed = None

    completed = sum(1 for phase in phases if phase.status == PHASE_COMPLETED)
    failed = sum(1 for phase in phases if phase.status == PHASE_FAILED)
    running = next((phase.phase for phase in phases if phase.status == PHASE_RUNNING), None)
    return EvalProgress(
        total_phases=len(phases),
        completed_phases=completed,
        failed_phases=failed,
        current_phase=running,
        last_heartbeat_age_seconds=(
            (now - heartbeat_at).total_seconds() if heartbeat_at is not None else None
        ),
        elapsed_seconds=elapsed,
        budget=dict(budget) if isinstance(budget, dict) else {},
        phases=[_phase_row(phase) for phase in phases],
        checkpoints=[_checkpoint_row(checkpoint) for checkpoint in checkpoints],
    )


def _phase_row(row: EvalRunPhase) -> dict[str, Any]:
    return {
        "phase": row.phase,
        "status": row.status,
        "started_at": row.started_at,
        "ended_at": row.ended_at,
        "duration_ms": row.duration_ms,
        "detail": dict(row.detail or {}),
    }


def _checkpoint_row(row: EvalRunCheckpoint) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "payload": dict(row.payload or {}), "created_at": row.created_at}


def _uuid(value: uuid.UUID | str) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
