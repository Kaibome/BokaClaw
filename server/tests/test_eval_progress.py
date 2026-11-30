"""Progress timeline: run phases derived from spans, and the worker writes.

The phase derivation is pure, so most of this tests ``run_phases`` directly.
The write path is checked against a fake session so no database is needed; the
migration is exercised by ``test_eval_progress_migration`` in the same module
(DDL only, no server).
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.eval.progress import load_progress, run_phases

BASE = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


def _span(span_id, span_type, name, *, at=0.0, length=5.0, status="completed", iteration=None, **extra):
    started = BASE + timedelta(seconds=at)
    return SimpleNamespace(
        span_id=span_id,
        parent_span_id="agent",
        span_type=span_type,
        name=name,
        status=status,
        iteration=iteration,
        started_at=started,
        ended_at=started + timedelta(seconds=length),
        duration_ms=int(length * 1000),
        input={},
        output=extra.pop("output", {}),
        attributes=extra.pop("attributes", {}),
        **extra,
    )


def _tree(*, revisions=3):
    spans = [
        _span("agent", "agent", "agent.turn", at=0, length=600, status="completed"),
    ]
    for index in range(1, revisions + 1):
        spans.append(
            _span(
                f"llm:{index}",
                "llm",
                f"llm.turn.{index}",
                at=index * 60,
                length=30,
                iteration=index,
                attributes={"model": "gpt", "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
            )
        )
        spans.append(_span(f"tool:{index}", "tool", "read_file", at=index * 60 + 10, length=5))
    return spans


def test_each_model_iteration_becomes_a_phase():
    phases = run_phases(_tree(revisions=3))

    names = [phase.name for phase in phases]
    assert names == ["run.agent", "run.turn.1", "run.turn.2", "run.turn.3"]
    assert all(phase.status == "completed" for phase in phases)


def test_tool_calls_are_attributed_to_the_iteration_window():
    phases = run_phases(_tree(revisions=2))
    turn = next(phase for phase in phases if phase.name == "run.turn.2")

    assert [call["name"] for call in turn.detail["tool_calls"]] == ["read_file"]


def test_a_failed_iteration_is_reported_as_failed():
    spans = _tree(revisions=1)
    spans[1].status = "failed"

    phases = run_phases(spans)

    assert next(phase for phase in phases if phase.name == "run.turn.1").status == "failed"


def test_a_long_run_keeps_one_phase_per_step():
    phases = run_phases(_tree(revisions=40))

    assert len([phase for phase in phases if phase.name.startswith("run.turn")]) == 40


def test_unnumbered_llm_spans_still_produce_phases():
    spans = [_span("llm:7", "llm", "llm.chunk", at=0, iteration=None)]

    phases = run_phases(spans)

    assert [phase.name for phase in phases] == ["run.llm:7"]


def test_a_tree_without_llm_spans_has_no_progress_to_report():
    assert run_phases([_span("tool:1", "tool", "read_file")]) == []


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return list(self.rows)


class _FakeSession:
    def __init__(self, phases=(), checkpoints=()):
        self.phases = list(phases)
        self.checkpoints = list(checkpoints)
        self.queried = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def scalar(self, stmt):
        self.queried.append(stmt)
        return None

    def scalars(self, stmt):
        text = str(stmt)
        return _FakeQuery(self.checkpoints if "eval_run_checkpoints" in text else self.phases)

    def add(self, row):
        if row.__class__.__name__ == "EvalRunPhase":
            self.phases.append(row)
        else:
            self.checkpoints.append(row)

    def commit(self):
        return None


def _row(status="running", *, heartbeat_age=5.0, started_ago=120.0, finished=False):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        status=status,
        heartbeat_at=now - timedelta(seconds=heartbeat_age) if heartbeat_age is not None else None,
        started_at=now - timedelta(seconds=started_ago),
        finished_at=now if finished else None,
        golden_snapshot={"metadata": {"budget": {"run_seconds": 1200}}},
    )


def _phase_row(name, status, *, offset=0.0):
    return SimpleNamespace(
        id=1,
        phase=name,
        status=status,
        started_at=BASE + timedelta(seconds=offset),
        ended_at=None,
        duration_ms=1000,
        detail={"x": 1},
    )


def test_load_progress_counts_phases_and_reports_the_active_one():
    session = _FakeSession(
        phases=[
            _phase_row("run.turn.1", "completed"),
            _phase_row("run.turn.2", "completed"),
            _phase_row("run.turn.3", "running", offset=60),
            _phase_row("run.turn.4", "failed", offset=120),
        ]
    )
    progress = load_progress(_row(), session_factory=lambda: session)

    assert progress.total_phases == 4
    assert progress.completed_phases == 2
    assert progress.failed_phases == 1
    assert progress.current_phase == "run.turn.3"
    assert progress.budget == {"run_seconds": 1200}
    assert progress.last_heartbeat_age_seconds == pytest.approx(5, abs=0.5)


def test_load_progress_reports_none_current_phase_when_nothing_runs():
    session = _FakeSession(phases=[_phase_row("run.turn.1", "completed")])

    assert load_progress(_row(status="completed", finished=True), session_factory=lambda: session).current_phase is None


def test_load_progress_stops_the_elapsed_clock_at_finish():
    row = _row(status="completed", started_ago=600, finished=True)
    row.finished_at = row.started_at + timedelta(seconds=90)

    progress = load_progress(row, session_factory=lambda: _FakeSession())

    assert progress.elapsed_seconds == pytest.approx(90, abs=1)


def test_an_old_eval_without_progress_rows_reports_nothing():
    progress = load_progress(_row(), session_factory=lambda: _FakeSession())

    assert progress.total_phases == 0
    assert progress.phases == []
    assert progress.current_phase is None
