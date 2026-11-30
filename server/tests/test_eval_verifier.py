"""Action-level verifier rules.

Each test pins one judgement the long-horizon eval depends on: a write that
never happened, one that happened too late, one that happened out of order, one
nothing observed, and the global deadline. They use plain span-shaped objects,
because that is exactly what ``agent_run_spans`` rows look like to the worker.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.eval.verifier import (
    LATE,
    MISSING,
    ORDER,
    UNOBSERVED,
    VERIFIER_NAME,
    is_verifier_metadata,
    span_matches,
    verify_actions,
)

BASE = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


def _span(name, *, at=0.0, length=1.0, arguments=None, output="ok", status="completed", span_type="tool", span_id=None):
    started = BASE + timedelta(seconds=at)
    return SimpleNamespace(
        span_id=span_id or f"{name}:{at}",
        span_type=span_type,
        name=name,
        status=status,
        started_at=started,
        ended_at=started + timedelta(seconds=length),
        duration_ms=int(length * 1000),
        input={"arguments": arguments or {}},
        output={"content": output},
        attributes={},
    )


def _spec(*actions, **global_rules):
    return {"actions": list(actions), **global_rules}


def _action(action_id, tool, **rules):
    return {"id": action_id, "tool": tool, **rules}


def test_a_complete_ordered_timeline_passes():
    spans = [
        _span("read_file", at=0, arguments={"path": "inbox.md"}),
        _span("write_file", at=10, arguments={"path": "report.md"}),
        _span("send_email", at=20, arguments={"to": "ops@example.com"}),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action("read", "read_file", match={"path": "inbox.md"}),
            _action("write", "write_file", match={"path": "report.md"}, after=["read"], within_seconds=60),
            _action("mail", "send_email", after=["write"], within_seconds=60),
        ),
    )

    assert result.success is True
    assert result.score == 1.0
    assert [check.status for check in result.checks] == ["pass", "pass", "pass"]
    assert result.checks[1].latency_seconds == pytest.approx(10)


def test_a_write_that_never_happened_fails():
    result = verify_actions(
        [_span("read_file", at=0, arguments={"path": "inbox.md"})],
        _spec(_action("read", "read_file"), _action("write", "write_file", match={"path": "report.md"})),
    )

    assert result.success is False
    assert result.score == 0.5
    assert result.checks[1].status == MISSING
    assert "report.md" in result.checks[1].reason


def test_a_write_after_the_deadline_is_late_even_though_it_happened():
    spans = [
        _span("read_file", at=0),
        _span("write_file", at=400, arguments={"path": "report.md"}),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action("read", "read_file"),
            _action("write", "write_file", within_seconds=300),
        ),
    )

    assert result.checks[0].ok is True
    assert result.checks[1].status == LATE
    assert "400" in result.checks[1].reason or "past" in result.checks[1].reason
    assert result.success is False


def test_a_write_before_its_prerequisite_is_an_ordering_violation():
    spans = [
        _span("write_file", at=5, arguments={"path": "report.md"}),
        _span("read_file", at=20, arguments={"path": "inbox.md"}),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action("read", "read_file"),
            _action("write", "write_file", after=["read"]),
        ),
    )

    # The write exists, so it is not "missing" — it is simply in the wrong order.
    assert result.checks[1].status == ORDER
    assert "before its prerequisite" in result.checks[1].reason


def test_a_failed_tool_span_does_not_count_as_the_action():
    spans = [
        _span("read_file", at=0),
        _span("write_file", at=10, arguments={"path": "report.md"}, status="failed", output="disk full"),
    ]
    result = verify_actions(spans, _spec(_action("read", "read_file"), _action("write", "write_file")))

    assert result.checks[1].status == MISSING
    assert "failed" in result.checks[1].reason


def test_an_unobserved_side_effect_fails_when_observation_is_required():
    """The write happened, but nothing ever read it back — the effect is unproven."""
    spans = [
        _span("read_file", at=0),
        _span("write_file", at=10, arguments={"path": "report.md"}),
        _span("send_email", at=30, arguments={"to": "ops@example.com"}),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action("read", "read_file"),
            _action(
                "write",
                "write_file",
                match={"path": "report.md"},
                observed_by={"tool": "read_file", "match": {"path": "report.md"}, "within_seconds": 60},
            ),
        ),
    )

    assert result.checks[1].status == UNOBSERVED
    assert "no read_file span observed" in result.checks[1].reason


def test_observation_must_happen_after_the_write():
    spans = [
        _span("read_file", at=0, arguments={"path": "report.md"}),  # before the write: not an observation
        _span("write_file", at=10, arguments={"path": "report.md"}),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action("write", "write_file", match={"path": "report.md"}, observed_by={"tool": "read_file"}),
        ),
    )

    assert result.checks[0].status == UNOBSERVED


def test_observation_must_happen_inside_its_window():
    spans = [
        _span("write_file", at=0, arguments={"path": "report.md"}),
        _span("read_file", at=900, arguments={"path": "report.md"}),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action(
                "write",
                "write_file",
                observed_by={"tool": "read_file", "within_seconds": 60},
            ),
        ),
    )

    assert result.checks[0].status == UNOBSERVED


def test_observation_is_recorded_when_it_happens():
    spans = [
        _span("write_file", at=0, arguments={"path": "report.md"}, span_id="w1"),
        _span("read_file", at=10, arguments={"path": "report.md"}, span_id="r1"),
    ]
    result = verify_actions(
        spans,
        _spec(_action("write", "write_file", observed_by={"tool": "read_file", "match": {"path": "report.md"}})),
    )

    assert result.checks[0].ok is True
    assert result.checks[0].observed_span_id == "r1"


def test_global_deadline_fails_the_case_without_blaming_an_action():
    spans = [_span("read_file", at=0), _span("write_file", at=1500, arguments={"path": "r.md"})]
    result = verify_actions(spans, _spec(_action("read", "read_file"), deadline_seconds=600))

    assert all(check.ok for check in result.checks)
    assert result.success is False
    assert any("deadline" in violation for violation in result.violations)
    assert result.wall_clock_seconds is not None and result.wall_clock_seconds >= 1500


def test_forbidden_tool_fails_the_case():
    spans = [_span("read_file", at=0), _span("delete_file", at=5, arguments={"path": "x"})]
    result = verify_actions(spans, _spec(_action("read", "read_file"), forbidden_tools=["delete_file"]))

    assert result.success is False
    assert any("delete_file" in violation for violation in result.violations)


def test_tool_call_budget_is_enforced():
    spans = [_span("read_file", at=index) for index in range(5)]
    result = verify_actions(spans, _spec(_action("read", "read_file"), max_total_tool_calls=3))

    assert result.tool_calls == 5
    assert any("exceeded" in violation for violation in result.violations)


def test_a_tool_that_runs_again_after_the_notification_breaks_the_order():
    """Regression: ``forbid_after`` must ignore the action's own span."""
    spans = [
        _span("write_file", at=0, arguments={"path": "out/triage.md"}, span_id="w1"),
        _span("send_email", at=10, arguments={"to": "ops@example.com"}, span_id="m1"),
    ]
    result = verify_actions(
        spans,
        _spec(
            _action(
                "notify",
                "send_email",
                forbid_after={"tool": "write_file", "match": {"path": "out/triage.md"}},
            ),
        ),
    )

    # A forbidden tool anywhere after notify fails, including one that started
    # before it: the ordering claim is about causality, and any write after the
    # notification breaks the "notify last" contract.
    assert result.checks[0].status == ORDER
    assert "send_email" in result.checks[0].reason

    stricter = verify_actions(
        spans,
        _spec(
            _action(
                "write",
                "write_file",
                match={"path": "out/triage.md"},
                forbid_after={"tool": "send_email"},
            )
        ),
    )
    assert stricter.checks[0].status == ORDER


def test_span_matches_supports_nested_paths_regex_and_type_loosening():
    span = _span("http_request", at=0, arguments={"url": "https://x/api", "timeout": 5, "meta": {"a": "b"}})

    assert span_matches(span, "http_request", {"timeout": "5"})
    assert span_matches(span, "http_request", {"url": "~.*/api$"})
    assert span_matches(span, "http_request", {"meta.a": "b"})
    assert not span_matches(span, "http_request", {"url": "https://y/api"})
    assert not span_matches(span, "other_tool", {})


def test_a_spec_without_actions_fails_instead_of_passing_vacuously():
    result = verify_actions([_span("read_file")], {"actions": []})

    assert result.success is False
    assert "no actions" in result.reason


def test_malformed_action_entries_fail_closed():
    result = verify_actions([_span("read_file")], {"actions": [{"id": "x"}]})

    assert result.checks[0].status == MISSING
    assert result.success is False


def test_result_can_be_rendered_as_a_metric_row():
    result = verify_actions(
        [_span("read_file", at=0)],
        _spec(_action("read", "read_file"), threshold=0.5),
    )
    row = result.metric_row()

    assert row["name"] == VERIFIER_NAME
    assert row["success"] is True
    assert row["skipped"] is False
    assert row["details"]["checks"][0]["id"] == "read"
    assert row["evaluation_model"] is None


def test_metadata_detection():
    assert is_verifier_metadata({"verifier": {}}) is True
    assert is_verifier_metadata({"verifier": "no"}) is False
    assert is_verifier_metadata({"benchmark": "gaia"}) is False
    assert is_verifier_metadata(None) is False


def test_writes_with_identical_arguments_stay_distinguishable():
    """Two writes of the same file are different actions, not the same span twice.

    Several tool spans may match one action's ``match`` (the model rewrote the
    file). The first match anchors the ordering check and the later one must be
    judged on its own start time — it must not be mistaken for the anchor,
    which would report "send_email ran after write_file" against itself.
    """
    spans = [
        _span("write_file", at=0, arguments={"path": "r.md"}, span_id="w1"),
        _span("send_email", at=10, arguments={"to": "ops@x"}, span_id="m1"),
        _span("write_file", at=20, arguments={"path": "r.md"}, span_id="w2"),
    ]
    result = verify_actions(
        spans,
        _spec(_action("write", "write_file", match={"path": "r.md"}, forbid_after={"tool": "send_email"})),
    )

    assert result.checks[0].span_id == "w1"
    assert result.checks[0].status == ORDER
    assert "m1" in result.checks[0].reason


def test_a_forbidden_tool_starting_before_the_anchor_still_violates():
    """Ordering is about causality, not about the anchor's start time.

    Regression: the scan used to skip any span starting before the anchor, so
    "send the notification, then write the report" passed by accident.
    """
    spans = [
        _span("send_email", at=10, arguments={"to": "ops@x"}, span_id="m1"),
        _span("write_file", at=20, arguments={"path": "r.md"}, span_id="w1"),
    ]
    result = verify_actions(
        spans,
        _spec(_action("write", "write_file", match={"path": "r.md"}, forbid_after={"tool": "send_email"})),
    )

    assert result.checks[0].status == ORDER
    assert "send_email" in result.checks[0].reason
