"""The long-horizon harness, exercised offline in fast mode.

The harness itself is the deliverable (``tests/agent_eval/run_long_horizon.py``);
these tests keep it honest: the scripted good agent must pass, the scripted bad
one must fail on the specific rules, and the case's declared budgets must
survive a round trip through the same resolver the worker uses.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_AGENT_EVAL = Path(__file__).resolve().parents[2] / "tests" / "agent_eval"
_SERVER = Path(__file__).resolve().parents[1]
for entry in (str(_SERVER), str(_AGENT_EVAL)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

# The harness needs the eval image's pinned deepeval (``bokaclaw-eval``), which
# the server CI image does not install. Registration inside ``metrics`` is
# covered by ``test_eval_metrics.py``, which runs everywhere.
pytest.importorskip("deepeval")

from run_long_horizon import DEFAULT_CASE, DEFAULT_FIXTURES, main, run_case  # noqa: E402


def test_the_scripted_agent_passes_the_shipped_case():
    report = run_case(fast=True)

    assert report["overall_success"] is True, report["reason"]
    assert report["score"] == 1.0
    assert report["violations"] == []


def test_the_report_carries_everything_the_task_asks_for():
    report = run_case(fast=True)

    assert report["run"]["tool_calls"] > 0
    assert report["run"]["tokens"] > 0
    assert report["budget"]["run_seconds"] >= 1200
    assert report["phases"], "the phase timeline must not be empty"
    assert {action["id"] for action in report["actions"]} >= {"write-triage", "notify-team"}
    assert report["harness_seconds"] >= 0


def test_the_broken_agent_fails_on_the_rules_not_on_a_single_score():
    report = run_case(fast=True, agent="broken")

    assert report["overall_success"] is False
    statuses = {action["id"]: action["status"] for action in report["actions"]}
    assert statuses["read-m102"] == "missing"
    assert statuses["read-m103"] == "missing"
    assert statuses["write-escalations"] == "missing"
    assert statuses["notify-team"] == "missing"


def test_the_shipped_case_declares_two_clocks():
    case = json.loads(Path(DEFAULT_CASE).read_text(encoding="utf-8"))[0]
    budget = case["metadata"]["budget"]

    assert budget["run_seconds"] > 900, "the point of the case is that it needs more than the old 900 s limit"
    assert budget["eval_seconds"] <= 900, "scoring itself must stay inside the historic worker budget"
    assert case["metadata"]["verifier"]["deadline_seconds"] <= budget["run_seconds"]


def test_the_fixtures_cover_every_path_the_verifier_expects():
    case = json.loads(Path(DEFAULT_CASE).read_text(encoding="utf-8"))[0]
    fixtures = json.loads(Path(DEFAULT_FIXTURES).read_text(encoding="utf-8"))
    referenced = {
        action["match"]["path"]
        for action in case["metadata"]["verifier"]["actions"]
        if action.get("match", {}).get("path", "").startswith(("inbox/", "reference/"))
    }

    assert referenced <= set(fixtures["files"]), referenced - set(fixtures["files"])
    assert len(fixtures["messages"]) >= 3


@pytest.mark.parametrize("agent,expected_exit", [("scripted", 0), ("broken", 1)])
def test_cli_exit_codes(agent, expected_exit):
    code = main(["--fast", "--agent", agent, "--json"])

    assert code == expected_exit


def test_cli_rejects_an_unknown_case():
    with pytest.raises(SystemExit):
        run_case(case_id="no-such-case", fast=True)
