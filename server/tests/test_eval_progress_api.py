"""The progress endpoint contract, exercised without a database.

``GET /evals/{id}`` embeds the progress view and ``GET /evals/{id}/progress``
serves it alone. These tests pin the response models and the "old eval has no
progress" behaviour that keeps the detail payload backward compatible.
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import app.routers.evals as evals_router
from app.routers.evals import EvalProgress, _detail, _progress


def _row(**overrides):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    values = dict(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        eval_case_id="case",
        status="running",
        use_llm_judge=False,
        overall_success=None,
        judge_model=None,
        token_cost=None,
        duration_ms=None,
        error_code=None,
        error_detail=None,
        created_at=now,
        started_at=now,
        finished_at=None,
        cancel_requested_at=None,
        golden_hash="a" * 64,
        attempt=1,
        warnings=[],
        metrics=[],
        golden_snapshot={"metadata": {"budget": {"run_seconds": 1200}}},
        heartbeat_at=now,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_detail_keeps_the_old_shape_when_there_is_no_progress(monkeypatch):
    monkeypatch.setattr(evals_router, "load_progress", lambda eval_id, **kwargs: _empty())
    row = _row()

    detail = _detail(row, "completed", _progress(row.id))

    assert detail.progress is None
    assert detail.eval_case_id == "case"
    assert detail.golden_hash == "a" * 64


def test_detail_embeds_the_progress_when_the_worker_wrote_rows(monkeypatch):
    monkeypatch.setattr(evals_router, "load_progress", lambda eval_id, **kwargs: _busy())
    row = _row()

    detail = _detail(row, "running", _progress(row.id))

    assert detail.progress is not None
    assert detail.progress.total_phases == 2
    assert detail.progress.current_phase == "run.turn.2"
    assert detail.progress.budget == {"run_seconds": 1200}
    assert detail.progress.phases[1].detail == {"tool_calls": 1}


def test_empty_progress_payload_is_valid_for_the_standalone_endpoint():
    payload = EvalProgress(total_phases=0, completed_phases=0, failed_phases=0)

    assert payload.phases == []
    assert payload.current_phase is None


class _View:
    def __init__(self, **overrides):
        values = dict(
            total_phases=0,
            completed_phases=0,
            failed_phases=0,
            current_phase=None,
            last_heartbeat_age_seconds=None,
            elapsed_seconds=None,
            budget={},
            phases=[],
            checkpoints=[],
        )
        values.update(overrides)
        self.values = values

    def as_dict(self):
        return self.values

    def __getattr__(self, item):
        return self.values[item]


def _empty():
    return _View()


def _busy():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return _View(
        total_phases=2,
        completed_phases=1,
        current_phase="run.turn.2",
        budget={"run_seconds": 1200},
        phases=[
            {
                "phase": "run.turn.1",
                "status": "completed",
                "started_at": now,
                "ended_at": now,
                "duration_ms": 60000,
                "detail": {},
            },
            {
                "phase": "run.turn.2",
                "status": "running",
                "started_at": now,
                "ended_at": None,
                "duration_ms": None,
                "detail": {"tool_calls": 1},
            },
        ],
        checkpoints=[
            {"id": 1, "kind": "run_summary", "payload": {"tool_calls": 3}, "created_at": now},
        ],
    )
