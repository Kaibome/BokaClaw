"""Action-level verification for long-horizon runs.

deepeval answers "does the final answer look right". A long task needs a
different question: *did the right side effect happen, in the right order,
inside the deadline, and was it observed?* This module reads the persisted
span tree directly and returns a plain metric row, exactly like ``gaia.py``
does for exact-match scoring.

Design rules:

* **deepeval-free.** Only the standard library. It runs in the worker image
  next to deepeval, but it never imports it, so it can also run in tests and in
  the harness without the pinned deepeval install.
* **Environment-agnostic.** Nothing here knows about files or mailboxes. It
  knows about *spans*: a tool span's ``name``, ``input`` (arguments), ``output``
  and timing. The scenario lives in the golden's ``metadata.verifier`` block.
* **Fail closed.** A missing expected action fails. A predicate it cannot
  evaluate (unknown ``op``, unparsable timestamp) fails with a reason instead
  of being skipped, so a broken spec cannot silently pass.

Spec shape (all keys optional unless noted)::

    "verifier": {
      "actions": [
        {
          "id": "write-report",
          "tool": "write_file",              # required: tool name (exact)
          "match": {"path": "reports/final.md"},  # input args, all must equal
          "within_seconds": 300,             # latency from first action/run start
          "after": ["read-inbox"],           # ids that must already have happened
          "observed_by": {"tool": "read_file", "match": {"path": "reports/final.md"},
                          "within_seconds": 120},   # a later span must see the effect
          "forbid_after": {"tool": "send_email"},  # ordering violation after this
          "status": "completed"
        }
      ],
      "deadline_seconds": 600,               # whole-run wall clock
      "max_total_tool_calls": 40,
      "forbidden_tools": ["delete_file"],
      "require_observation": true,           # global default for observed_by
      "threshold": 1.0                       # score must reach this to pass
    }

Matching is deliberately literal: ``match`` compares ``span.input["arguments"]``
(where the runtime stores tool arguments) falling back to ``span.input`` itself,
and a dotted key path such as ``"a.b"`` walks nested dicts. A value may also be
given as a regex with the ``~`` prefix, e.g. ``{"path": "~^reports/.*\\.md$"}``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from app.eval import verifier_predicates as predicates

VERIFIER_NAME = "Long-Horizon Action Verifier"
VERIFIER_SCORER = "action_verifier_v1"

PASS, MISSING, LATE, ORDER, FORBIDDEN, UNOBSERVED = (
    "pass",
    "missing",
    "late",
    "order",
    "forbidden",
    "unobserved",
)


def is_verifier_metadata(metadata: Any) -> bool:
    return isinstance(metadata, dict) and isinstance(metadata.get("verifier"), dict)


def _attr(span: Any, name: str, default: Any = None) -> Any:
    if isinstance(span, dict):
        return span.get(name, default)
    return getattr(span, name, default)


def _seconds(value: Any) -> float | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _arguments(span: Any) -> dict[str, Any]:
    payload = _attr(span, "input") or {}
    if isinstance(payload, dict):
        arguments = payload.get("arguments")
        if isinstance(arguments, dict):
            return arguments
    return payload if isinstance(payload, dict) else {}


def _output_text(span: Any) -> str:
    payload = _attr(span, "output")
    if isinstance(payload, dict):
        for key in ("content", "text", "output", "result"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
        return str(payload)
    return payload if isinstance(payload, str) else ""


def _walk(value: Any, path: str) -> Any:
    current = value
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def span_matches(span: Any, tool: str | None, match: dict[str, Any] | None) -> bool:
    """Does ``span`` satisfy ``tool`` + ``match``? ``tool=None`` means any tool."""
    if _attr(span, "span_type") != "tool":
        return False
    if tool is not None and _attr(span, "name") != tool:
        return False
    if not match:
        return True
    arguments = _arguments(span)
    for key, expected in match.items():
        observed = _walk(arguments, key)
        if observed is None and key not in arguments:
            # The runtime may store arguments nested one level down, or (for
            # adapter-normalised rows) flatten them into ``input``.
            observed = _walk(_attr(span, "input") or {}, key)
        if not predicates.value_matches(expected, observed):
            return False
    return True


@dataclass
class ActionCheck:
    id: str
    tool: str
    status: str
    reason: str
    span_id: str | None = None
    latency_seconds: float | None = None
    observed_span_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == PASS

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool,
            "status": self.status,
            "reason": self.reason,
            "span_id": self.span_id,
            "latency_seconds": None if self.latency_seconds is None else round(self.latency_seconds, 3),
            "observed_span_id": self.observed_span_id,
        }


@dataclass
class VerifierResult:
    success: bool
    score: float
    threshold: float
    checks: list[ActionCheck] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    reason: str = ""
    tool_calls: int = 0
    wall_clock_seconds: float | None = None
    deadline_seconds: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "score": self.score,
            "threshold": self.threshold,
            "reason": self.reason,
            "violations": list(self.violations),
            "tool_calls": self.tool_calls,
            "wall_clock_seconds": None if self.wall_clock_seconds is None else round(self.wall_clock_seconds, 3),
            "deadline_seconds": self.deadline_seconds,
            "checks": [check.as_dict() for check in self.checks],
        }

    def metric_row(self) -> dict[str, Any]:
        """Shape used by ``evaluator.py`` and the CLI (same keys as every metric)."""
        return {
            "name": VERIFIER_NAME,
            "score": self.score,
            "threshold": self.threshold,
            "success": self.success,
            "reason": self.reason,
            "details": self.as_dict(),
            "evaluation_model": None,
            "evaluation_cost": None,
            "skipped": False,
            "error": None,
        }


def _timeline(spans: Iterable[Any]) -> list[Any]:
    rows = [span for span in spans if _attr(span, "span_type") == "tool"]
    return sorted(rows, key=lambda span: (_seconds(_attr(span, "started_at")) or 0.0))


def _run_window(spans: list[Any]) -> tuple[float | None, float | None]:
    starts = [_seconds(_attr(span, "started_at")) for span in spans]
    ends = [_seconds(_attr(span, "ended_at")) for span in spans]
    starts = [value for value in starts if value is not None]
    ends = [value for value in ends if value is not None]
    return (min(starts) if starts else None, max(ends) if ends else None)


def verify_actions(spans: Iterable[Any], spec: dict[str, Any]) -> VerifierResult:
    """Grade one run's tool timeline against an action spec."""
    threshold = float(spec.get("threshold", 1.0) or 1.0)
    actions = spec.get("actions") or []
    if not isinstance(actions, list) or not actions:
        return VerifierResult(
            success=False,
            score=0.0,
            threshold=threshold,
            reason="Verifier spec has no actions; nothing to grade.",
        )

    rows = list(spans)
    timeline = _timeline(rows)
    started, ended = _run_window(rows)
    wall_clock = (ended - started) if started is not None and ended is not None else None
    violations: list[str] = []

    # ---- global rules that do not depend on individual actions
    forbidden = set(spec.get("forbidden_tools") or [])
    for span in timeline:
        name = _attr(span, "name")
        if name in forbidden:
            violations.append(f"{FORBIDDEN}: tool {name!r} is forbidden for this case.")

    max_calls = spec.get("max_total_tool_calls")
    if isinstance(max_calls, int) and len(timeline) > max_calls:
        violations.append(f"{FORBIDDEN}: {len(timeline)} tool calls exceeded the {max_calls} allowed.")

    deadline = spec.get("deadline_seconds")
    deadline_seconds = float(deadline) if isinstance(deadline, (int, float)) else None
    if deadline_seconds is not None and wall_clock is not None and wall_clock > deadline_seconds:
        violations.append(
            f"{LATE}: run took {wall_clock:.1f}s, past the {deadline_seconds:.0f}s deadline."
        )

    require_observation = bool(spec.get("require_observation", False))

    # ---- per action, in document order (``after`` enforces the dependency graph)
    order_index: dict[str, float] = {}
    checks: list[ActionCheck] = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict) or not isinstance(action.get("tool"), str):
            checks.append(
                ActionCheck(id=f"#{index}", tool="-", status=MISSING, reason="Action spec needs a 'tool' name.")
            )
            continue
        checks.append(
            _check_action(
                action,
                index=index,
                timeline=timeline,
                started=started,
                order_index=order_index,
                require_observation=require_observation,
            )
        )

    passed = sum(1 for check in checks if check.ok)
    score = passed / len(checks)
    success = score >= threshold and not violations
    reasons = [f"{check.id}={check.status}" for check in checks if not check.ok]
    if violations:
        reasons.extend(violations)
    reason = "all actions verified" if not reasons else "; ".join(reasons)
    return VerifierResult(
        success=success,
        score=score,
        threshold=threshold,
        checks=checks,
        violations=violations,
        reason=reason,
        tool_calls=len(timeline),
        wall_clock_seconds=wall_clock,
        deadline_seconds=deadline_seconds,
    )


def _check_action(
    action: dict[str, Any],
    *,
    index: int,
    timeline: list[Any],
    started: float | None,
    order_index: dict[str, float],
    require_observation: bool,
) -> ActionCheck:
    action_id = str(action.get("id") or f"#{index}")
    tool = str(action["tool"])
    match = action.get("match") if isinstance(action.get("match"), dict) else None
    candidates = [span for span in timeline if span_matches(span, tool, match)]
    if not candidates:
        detail = f" no {tool!r} span" + (f" with {match}" if match else "")
        return ActionCheck(id=action_id, tool=tool, status=MISSING, reason=f"{MISSING}:{detail}.")

    # Earliest occurrence that also respects ordering (``after``).
    after = [str(item) for item in (action.get("after") or [])]
    missing_deps = [dep for dep in after if dep not in order_index]
    if missing_deps:
        return ActionCheck(
            id=action_id,
            tool=tool,
            status=ORDER,
            reason=f"{ORDER}: prerequisite(s) {missing_deps} never completed.",
            span_id=_attr(candidates[0], "span_id"),
        )
    earliest_after = max((order_index[dep] for dep in after), default=None)
    ordered = [
        span
        for span in candidates
        if earliest_after is None or (_seconds(_attr(span, "started_at")) or 0.0) >= earliest_after
    ]
    if not ordered:
        return ActionCheck(
            id=action_id,
            tool=tool,
            status=ORDER,
            reason=f"{ORDER}: {tool!r} ran before its prerequisite(s) {after}.",
            span_id=_attr(candidates[0], "span_id"),
        )

    span = ordered[0]
    span_started = _seconds(_attr(span, "started_at"))
    latency = (span_started - started) if (span_started is not None and started is not None) else None
    # ``after`` compares start times, so store the earliest start that counts as
    # "already happened"; callers use ``>`` so a span never anchors itself.
    order_index[action_id] = span_started if span_started is not None else float("inf")

    expected_status = action.get("status")
    actual_status = _attr(span, "status")
    if expected_status and actual_status and actual_status != expected_status:
        return ActionCheck(
            id=action_id,
            tool=tool,
            status=MISSING,
            reason=f"{MISSING}: {tool!r} span ended {actual_status}, expected {expected_status}.",
            span_id=_attr(span, "span_id"),
            latency_seconds=latency,
        )
    if actual_status == "failed":
        return ActionCheck(
            id=action_id,
            tool=tool,
            status=MISSING,
            reason=f"{MISSING}: {tool!r} failed.",
            span_id=_attr(span, "span_id"),
            latency_seconds=latency,
        )

    within = action.get("within_seconds")
    if isinstance(within, (int, float)) and latency is not None and latency > float(within):
        return ActionCheck(
            id=action_id,
            tool=tool,
            status=LATE,
            reason=f"{LATE}: {tool!r} happened at +{latency:.1f}s, past the {float(within):.0f}s limit.",
            span_id=_attr(span, "span_id"),
            latency_seconds=latency,
        )

    forbid_after = action.get("forbid_after")
    if isinstance(forbid_after, dict) and forbid_after.get("tool"):
        forbidden_match = forbid_after.get("match") if isinstance(forbid_after.get("match"), dict) else None
        for later in timeline:
            if later is span:
                continue
            later_started = _seconds(_attr(later, "started_at"))
            if later_started is None or span_started is None or later_started <= span_started:
                continue
            if span_matches(later, str(forbid_after["tool"]), forbidden_match):
                return ActionCheck(
                    id=action_id,
                    tool=tool,
                    status=ORDER,
                    reason=(
                        f"{ORDER}: {forbid_after['tool']!r} must not run after {tool!r} "
                        f"({_attr(later, 'span_id')} at +{later_started - span_started:.1f}s)."
                    ),
                    span_id=_attr(span, "span_id"),
                    latency_seconds=latency,
                )

    observation = action.get("observed_by") if isinstance(action.get("observed_by"), dict) else None
    wants_observation = bool(observation) or require_observation
    if wants_observation:
        if not observation:
            observation = {"tool": None, "match": match}
        unobserved = _check_observation(observation, span, span_started, timeline)
        if unobserved is not None:
            return ActionCheck(
                id=action_id,
                tool=tool,
                status=UNOBSERVED,
                reason=unobserved,
                span_id=_attr(span, "span_id"),
                latency_seconds=latency,
            )
        observed_span_id = _observed_span_id(observation, span, span_started, timeline)
    else:
        observed_span_id = None

    return ActionCheck(
        id=action_id,
        tool=tool,
        status=PASS,
        reason="observed as expected" if wants_observation else "happened",
        span_id=_attr(span, "span_id"),
        latency_seconds=latency,
        observed_span_id=observed_span_id,
    )


def _observation_spans(observation: dict[str, Any], span: Any, span_started: float | None, timeline: list[Any]):
    tool = observation.get("tool")
    match = observation.get("match") if isinstance(observation.get("match"), dict) else None
    limit = observation.get("within_seconds")
    for later in timeline:
        if later is span:
            continue
        later_started = _seconds(_attr(later, "started_at"))
        if later_started is None or span_started is None or later_started < span_started:
            continue
        if isinstance(limit, (int, float)) and (later_started - span_started) > float(limit):
            continue
        if not tool:
            # No explicit observer: any later tool span that reads the same
            # resource (its input mentions one of the matched values).
            if _references(later, match):
                yield later
            continue
        if span_matches(later, str(tool), match):
            yield later


def _references(span: Any, match: dict[str, Any] | None) -> bool:
    if not match:
        return False
    haystack = f"{_arguments(span)} {_output_text(span)} {_attr(span, 'input')}"
    for value in match.values():
        needle = str(value).lstrip("~")
        if needle.startswith("^"):
            continue
        if needle not in haystack:
            return False
    return True


def _check_observation(
    observation: dict[str, Any], span: Any, span_started: float | None, timeline: list[Any]
) -> str | None:
    if any(True for _ in _observation_spans(observation, span, span_started, timeline)):
        return None
    target = observation.get("tool") or "any tool"
    limit = observation.get("within_seconds")
    window = f" within {float(limit):.0f}s" if isinstance(limit, (int, float)) else ""
    return f"{UNOBSERVED}: no {target} span observed the effect{window}."


def _observed_span_id(
    observation: dict[str, Any], span: Any, span_started: float | None, timeline: list[Any]
) -> str | None:
    for later in _observation_spans(observation, span, span_started, timeline):
        return _attr(later, "span_id")
    return None


def verifier_metric_row(spans: Iterable[Any], spec: dict[str, Any]) -> dict[str, Any]:
    return verify_actions(spans, spec).metric_row()
