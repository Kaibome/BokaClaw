"""One-command long-horizon eval harness (local, offline).

    python tests/agent_eval/run_long_horizon.py                # real timing run
    python tests/agent_eval/run_long_horizon.py --fast         # tests: skip the sleeps
    python tests/agent_eval/run_long_horizon.py --agent broken --json

What is real and what is mocked
-------------------------------
Real: the golden JSON, the environment (files + mailbox), the span timeline the
agent produces, the budget resolution from ``metadata.budget``, the action
verifier, the phase/checkpoint progress timeline, and the deadlines — the
scripted agent really waits, so a 20-minute budget really takes 20 minutes
unless ``--fast`` is used.

Mocked: the LLM. A scripted agent plays the model's part instead of calling
one, so the harness is reproducible and free. Every tool call it makes is a
real call into the environment, and every span it emits has the same shape as
the spans the live runtime persists (``agent_run_spans``), so the verifier and
the progress timeline are exercised unmodified.

Exit code: 0 when the case passes, 1 when it fails, 2 on a harness error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

_CASE_DIR = Path(__file__).resolve().parent
_SERVER_DIR = Path(__file__).resolve().parents[2] / "server"
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))
if str(_CASE_DIR) not in sys.path:
    sys.path.insert(0, str(_CASE_DIR))

from long_horizon.env import (  # noqa: E402
    Recorder,
    Step,
    Workspace,
    buggy_schedule,
    canonical_schedule,
    deep_copy_files,
)

from app.eval.budget import resolve_budget  # noqa: E402
from app.eval.config import load_eval_config  # noqa: E402
from app.eval.progress import run_phases  # noqa: E402
from app.eval.verifier import verify_actions  # noqa: E402

DEFAULT_CASE = _CASE_DIR / "cases" / "long_horizon_inbox.json"
DEFAULT_FIXTURES = _CASE_DIR / "cases" / "long_horizon_inbox.fixtures.json"

AGENTS = ("scripted", "broken")


class _RunShim:
    """The attribute surface ``resolve_budget`` reads from ``agent_runs``."""

    def __init__(self, *, started_at, attempt=1, request_payload=None):
        self.started_at = started_at
        self.created_at = started_at
        self.attempt = attempt
        self.request_payload = request_payload or {}


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _golden(path: Path, case_id: str | None) -> dict[str, Any]:
    cases = _load(path)
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"{path} must be a non-empty JSON array of goldens.")
    if case_id:
        for case in cases:
            if case.get("eval_case_id") == case_id:
                return case
        raise SystemExit(f"Case {case_id!r} not found in {path}.")
    return cases[0]


def _content_for(step: Step, fixtures: dict[str, Any]) -> Step:
    """Fill the report bodies the scripted agent is supposed to write."""
    if step.tool == "write_file" and step.arguments.get("content") == "PLACEHOLDER":
        path = str(step.arguments.get("path"))
        if path.endswith("triage.md"):
            step.arguments["content"] = fixtures["reference_triage"]
        elif path.endswith("escalations.md"):
            step.arguments["content"] = fixtures["reference_escalations"]
    return step


def run_case(
    *,
    case_path: Path = DEFAULT_CASE,
    fixtures_path: Path = DEFAULT_FIXTURES,
    agent: str = "scripted",
    fast: bool = False,
    case_id: str | None = None,
    seed: int = 1,
    compress: float = 1.0,
) -> dict[str, Any]:
    """Run one long-horizon case end to end and return the report dict."""
    started = time.perf_counter()
    golden = _golden(case_path, case_id)
    fixtures = _load(fixtures_path)
    metadata = golden.get("metadata") or {}
    verifier_spec = metadata.get("verifier") or {}
    deadline = float(verifier_spec.get("deadline_seconds") or metadata.get("budget", {}).get("run_seconds") or 1200)

    # Simulated clock starts after the first tool call; the workspace clock is
    # only advanced by the schedule itself (see Recorder).
    workspace = Workspace(deep_copy_files(fixtures["files"]))
    workspace.receive(fixtures["messages"])

    if agent == "broken":
        schedule = buggy_schedule(deadline)
    else:
        schedule = [_content_for(step, fixtures) for step in canonical_schedule(deadline)]

    if fast:
        schedule = [Step(**{**step.__dict__, "seconds": 0.0}) for step in schedule]
    # Unique tool_call_id per call, like the runtime's ``tool:{tool_call_id}``.
    for index, step in enumerate(schedule):
        step.__dict__["call_id"] = f"{index + 1:02d}"

    wait_scale = float(compress) if not fast else 0.0
    if wait_scale > 0:
        # The waits happen during the "run", so the wall clock is genuine: the
        # harness really spends the time the scripted agent is supposed to take.
        for step in schedule:
            if step.seconds:
                time.sleep(step.seconds * wait_scale)

    recorder = Recorder(workspace)
    run = recorder.run(schedule, prompt=golden["input"])
    recovery_line = (
        f"long-horizon:{uuid.uuid5(uuid.NAMESPACE_URL, golden['eval_case_id']).hex}:{seed}"
    )
    # A workspace snapshot is the "environment state" the agent left behind.
    snapshot = {
        "files": sorted(workspace.files),
        "sent": workspace.sent,
        "clock_seconds": workspace.clock,
    }

    run_shim = _RunShim(
        started_at=run["spans"][0].started_at,
        attempt=1,
        request_payload={"metadata": {"eval_case_id": golden["eval_case_id"]}},
    )
    budget = resolve_budget(golden_snapshot=golden, run=run_shim, config=load_eval_config())
    result = verify_actions(run["spans"], verifier_spec)
    phases = run_phases(run["spans"])

    duration = time.perf_counter() - started
    budget_report = budget.as_dict()
    budget_report["run_elapsed_seconds"] = round(run["wall_clock_seconds"], 3)
    budget_report["run_remaining_seconds"] = round(max(0.0, budget.run_seconds - run["wall_clock_seconds"]), 3)
    budget_report["run_over_budget"] = run["wall_clock_seconds"] > budget.run_seconds
    return {
        "eval_case_id": golden["eval_case_id"],
        "agent": agent,
        "seed": seed,
        "recovery_line": recovery_line,
        "fast_mode": fast,
        "overall_success": result.success,
        "score": result.score,
        "threshold": result.threshold,
        "reason": result.reason,
        "violations": result.violations,
        "phases": [
            {
                "phase": phase.name,
                "status": phase.status,
                "duration_ms": phase.duration_ms,
                "tool_calls": len(phase.detail.get("tool_calls") or []),
            }
            for phase in phases
        ],
        "actions": [check.as_dict() for check in result.checks],
        "budget": budget_report,
        "run": {
            "simulated_wall_clock_seconds": round(run["wall_clock_seconds"], 3),
            "tool_calls": run["tool_calls"],
            "tokens": run["spans"][0].attributes.get("total_tokens"),
            "prompt_tokens": sum(
                int((span.attributes or {}).get("usage", {}).get("prompt_tokens", 0))
                if isinstance(span.attributes, dict)
                else 0
                for span in run["spans"]
                if span.span_type == "llm"
            ),
            "completion_tokens": sum(
                int((span.attributes or {}).get("usage", {}).get("completion_tokens", 0))
                if isinstance(span.attributes, dict)
                else 0
                for span in run["spans"]
                if span.span_type == "llm"
            ),
            "final_answer": run["final_answer"],
            "sent_mail": snapshot["sent"],
            "files": snapshot["files"],
        },
        "harness_seconds": round(duration, 3),
        "mock": {
            "llm": "scripted agent, no model call, no token spend",
            "database": "not used; spans are held in memory",
        },
    }


def _print_text(report: dict[str, Any]) -> None:
    verdict = "PASS" if report["overall_success"] else "FAIL"
    print(f"\ncase {report['eval_case_id']} [{report['agent']}] -> {verdict} "
          f"(score {report['score']:.2f} / threshold {report['threshold']:.2f})")
    print(f"  reason: {report['reason']}")
    run = report["run"]
    budget = report["budget"]
    print(
        f"  run: simulated wall clock {run['simulated_wall_clock_seconds']:.1f}s, "
        f"{run['tool_calls']} tool calls, {run['tokens']} tokens "
        f"({run['prompt_tokens']} in / {run['completion_tokens']} out)"
    )
    print(
        f"  budget: run {budget['run_seconds']}s ({budget['run_source']}), "
        f"eval {budget['eval_seconds']}s ({budget['eval_source']}), "
        f"used {budget['run_elapsed_seconds']:.1f}s"
    )
    print(f"  harness wall clock: {report['harness_seconds']:.1f}s ({'fast' if report['fast_mode'] else 'real'})")
    print("  phases:")
    for phase in report["phases"]:
        print(f"    {phase['phase']:<16} {phase['status']:<10} {phase['tool_calls']} tool call(s)")
    print("  actions:")
    for action in report["actions"]:
        latency = "" if action["latency_seconds"] is None else f" +{action['latency_seconds']:.1f}s"
        print(f"    {action['id']:<18} {action['status']:<10}{latency:<12} {action['reason']}")
    if report["violations"]:
        print("  violations:")
        for violation in report["violations"]:
            print(f"    - {violation}")
    print(f"  telemetry line: {report['recovery_line']}")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", default=str(DEFAULT_CASE), help="Goldens JSON file.")
    parser.add_argument("--fixtures", default=str(DEFAULT_FIXTURES), help="Fixture JSON for the scenario.")
    parser.add_argument("--case-id", default=None, help="Pick one case from the file (default: first).")
    parser.add_argument("--agent", choices=AGENTS, default="scripted", help="Which agent to script.")
    parser.add_argument("--fast", action="store_true", help="Skip the real waits (tests/CI).")
    parser.add_argument("--compress", type=float, default=1.0, help="Scale the real waits, e.g. 0.05.")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
    args = _parse_args(argv)
    try:
        report = run_case(
            case_path=Path(args.case),
            fixtures_path=Path(args.fixtures),
            agent=args.agent,
            fast=args.fast,
            case_id=args.case_id,
            seed=args.seed,
            compress=args.compress,
        )
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - harness errors are exit code 2
        print(f"harness error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        _print_text(report)
    return 0 if report["overall_success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
