"""The two-clock budget: run budget vs evaluation budget.

Regression guard for the long-horizon change: before it, one clock
(``EVAL_MAX_RUN_SECONDS``) decided both "did the agent get enough time" and
"how long may the worker spend scoring", so any task longer than 15 minutes
could not be evaluated at all.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.eval.budget import (
    MAX_BUDGET_SECONDS,
    MIN_BUDGET_SECONDS,
    metadata_seconds,
    resolve_budget,
)
from app.eval.config import load_eval_config

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _config(**overrides):
    values = dict(max_run_seconds=900, run_timeout_seconds=900, max_eval_seconds=3600, max_run_budget_seconds=86400)
    values.update(overrides)
    return SimpleNamespace(**values)


def _run(*, elapsed_seconds=0, attempt=1, metadata=None):
    return SimpleNamespace(
        started_at=NOW - timedelta(seconds=elapsed_seconds),
        created_at=NOW - timedelta(seconds=elapsed_seconds),
        attempt=attempt,
        request_payload={"metadata": metadata or {}},
    )


def _golden(metadata=None):
    return {"eval_case_id": "case", "input": "x", "metadata": metadata or {}}


def test_defaults_keep_the_historic_single_clock():
    budget = resolve_budget(golden_snapshot=_golden(), run=_run(), config=_config(), now=NOW)

    assert budget.eval_seconds == 900
    assert budget.run_seconds == 900
    assert budget.eval_source == "config:EVAL_MAX_RUN_SECONDS"
    assert budget.run_source == "config:EVAL_RUN_TIMEOUT_SECONDS"
    assert budget.warnings == ()


def test_a_run_longer_than_the_old_limit_is_over_budget_but_still_evaluable():
    """15 minutes was the hard wall; a 50 minute run must now score normally."""
    budget = resolve_budget(golden_snapshot=_golden(), run=_run(elapsed_seconds=3000), config=_config(), now=NOW)

    assert budget.eval_seconds == 900  # scoring still has its own 900 s
    assert budget.run_over_budget is True
    assert budget.run_elapsed_seconds == pytest.approx(3000, abs=1)
    assert budget.run_remaining_seconds == 0


def test_long_case_raises_only_its_own_budgets():
    golden = _golden({"budget": {"run_seconds": 7200, "eval_seconds": 2400}})
    budget = resolve_budget(golden_snapshot=golden, run=_run(), config=_config(), now=NOW)

    assert budget.run_seconds == 7200
    assert budget.eval_seconds == 2400
    assert budget.run_source == "golden:budget.run_seconds"
    assert budget.eval_source == "golden:budget.eval_seconds"


def test_run_metadata_is_the_fallback_when_the_golden_is_silent():
    budget = resolve_budget(
        golden_snapshot=_golden(),
        run=_run(metadata={"timeout_seconds": 1800}),
        config=_config(),
        now=NOW,
    )

    assert budget.run_seconds == 1800
    assert budget.run_source == "run:timeout_seconds"
    # The worker budget is untouched: sharing one key must not widen both.
    assert budget.eval_seconds == 900


def test_flat_and_nested_formats_are_interchangeable():
    flat = resolve_budget(golden_snapshot=_golden({"run_timeout_seconds": 1200}), run=_run(), config=_config())
    nested = resolve_budget(
        golden_snapshot=_golden({"budget": {"timeout_seconds": 1200}}), run=_run(), config=_config()
    )

    assert flat.run_seconds == nested.run_seconds == 1200


def test_the_worker_ceiling_clamps_an_over_eager_case():
    golden = _golden({"budget": {"run_seconds": 999999, "eval_seconds": 999999}})
    budget = resolve_budget(golden_snapshot=golden, run=_run(), config=_config(), now=NOW)

    assert budget.run_seconds == 86400
    assert budget.eval_seconds == 3600
    assert len(budget.warnings) == 2
    assert "clamped" in budget.run_source


@pytest.mark.parametrize("raw", [None, "", "abc", True, False, object()])
def test_unparsable_values_fall_back_to_the_default(raw):
    assert metadata_seconds({"budget": {"eval_seconds": raw}}, "budget.eval_seconds") is None
    budget = resolve_budget(golden_snapshot=_golden({"bad": raw}), run=_run(), config=_config(), now=NOW)
    assert budget.eval_seconds == 900


def test_values_are_clipped_to_a_sane_range():
    assert metadata_seconds({"timeout_seconds": 0}, "timeout_seconds") == MIN_BUDGET_SECONDS
    assert metadata_seconds({"timeout_seconds": 10**9}, "timeout_seconds") == MAX_BUDGET_SECONDS
    assert metadata_seconds({"timeout_seconds": "1800"}, "timeout_seconds") == 1800
    assert metadata_seconds({"timeout_seconds": 42.6}, "timeout_seconds") == 43


def test_naive_timestamps_are_read_as_utc():
    run = SimpleNamespace(
        started_at=NOW.replace(tzinfo=None) - timedelta(seconds=120),
        created_at=NOW.replace(tzinfo=None),
        attempt=1,
        request_payload={},
    )
    budget = resolve_budget(golden_snapshot=_golden(), run=run, config=_config(), now=NOW)

    assert budget.run_elapsed_seconds == pytest.approx(120, abs=1)


def test_config_exposes_the_new_knobs_with_backward_compatible_defaults(monkeypatch):
    for name in (
        "EVAL_MAX_RUN_SECONDS",
        "EVAL_RUN_TIMEOUT_SECONDS",
        "EVAL_MAX_EVAL_SECONDS",
        "EVAL_MAX_RUN_BUDGET_SECONDS",
        "EVAL_MAX_RUN_ATTEMPTS",
        "EVAL_PROGRESS_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    config = load_eval_config()
    assert config.max_run_seconds == 900
    assert config.run_timeout_seconds == 900
    assert config.max_eval_seconds == 3600
    assert config.max_run_budget_seconds == 86400
    assert config.max_run_attempts == 5
    assert config.progress_enabled is True


def test_run_timeout_follows_max_run_seconds_when_only_that_is_set(monkeypatch):
    monkeypatch.setenv("EVAL_MAX_RUN_SECONDS", "1800")
    monkeypatch.delenv("EVAL_RUN_TIMEOUT_SECONDS", raising=False)
    config = load_eval_config()

    assert config.max_run_seconds == 1800
    assert config.run_timeout_seconds == 1800

    monkeypatch.setenv("EVAL_RUN_TIMEOUT_SECONDS", "5400")
    assert load_eval_config().run_timeout_seconds == 5400
