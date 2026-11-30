from types import SimpleNamespace

from app.eval.metrics import _available_tools_from_trace, metric_names


class _FakeMetric:
    threshold = 0.5

    @property
    def __name__(self):
        return "Fake Metric"


def test_metric_names_use_the_reported_label():
    assert metric_names([_FakeMetric()]) == {"Fake Metric": 0.5}


def test_available_tools_are_collected_from_metadata_and_the_trace_tree():
    case = SimpleNamespace(
        metadata={"available_tools": ["Read", "WebSearch"]},
        _trace_dict={
            "type": "agent",
            "available_tools": ["Read", "Bash"],
            "children": [{"type": "tool", "name": "Bash"}],
        },
    )

    assert _available_tools_from_trace(case) == {"Read", "WebSearch", "Bash"}


def test_available_tools_is_empty_without_a_trace():
    assert _available_tools_from_trace(SimpleNamespace()) == set()


def _tool_span(name, arguments, *, at=0.0, status="completed"):
    from datetime import datetime, timedelta, timezone

    started = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=at)
    return SimpleNamespace(
        span_id=f"{name}:{at}",
        span_type="tool",
        name=name,
        status=status,
        started_at=started,
        ended_at=started + timedelta(seconds=1),
        duration_ms=1000,
        input={"arguments": arguments},
        output={"content": "ok"},
        attributes={},
    )


def test_deterministic_metric_rows_registers_the_long_horizon_verifier():
    """The verifier hangs off the same registration point as the GAIA row."""
    from app.eval.metrics import deterministic_metric_rows

    spans = [
        _tool_span("read_file", {"path": "inbox.md"}, at=0),
        _tool_span("write_file", {"path": "report.md"}, at=10),
    ]
    rows = deterministic_metric_rows(
        spans=spans,
        golden_snapshot={
            "metadata": {
                "verifier": {
                    "actions": [
                        {"id": "read", "tool": "read_file"},
                        {"id": "write", "tool": "write_file", "after": ["read"], "within_seconds": 60},
                    ]
                }
            }
        },
        actual_output="done",
    )

    assert [row["name"] for row in rows] == ["Long-Horizon Action Verifier"]
    assert rows[0]["success"] is True
    assert rows[0]["score"] == 1.0


def test_deterministic_metric_rows_keeps_plain_cases_empty():
    from app.eval.metrics import deterministic_metric_rows

    assert deterministic_metric_rows(spans=[], golden_snapshot={"metadata": {}}, actual_output="x") == []
    assert deterministic_metric_rows(spans=[], golden_snapshot=None, actual_output="x") == []


def test_a_failing_verifier_would_flip_the_evaluation():
    from app.eval.metrics import deterministic_metric_rows

    rows = deterministic_metric_rows(
        spans=[_tool_span("read_file", {"path": "inbox.md"})],
        golden_snapshot={"metadata": {"verifier": {"actions": [{"id": "write", "tool": "write_file"}]}}},
        actual_output="done",
    )

    assert rows[0]["success"] is False
    assert rows[0]["details"]["checks"][0]["status"] == "missing"
