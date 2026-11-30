"""A local, dependency-free workspace for the long-horizon eval case.

The scenario shipped with this harness (see ``cases/long_horizon_inbox.json``) is
a deadline-bound triage of an operations inbox. This module is the *environment*
that triage runs against: an in-memory file tree plus a clock, with a scripted
agent driving it through the same ``ToolSpan`` shape the real runtime persists.

Nothing here talks to the network, the database, or an LLM. That is the point:
the harness must be reproducible on a laptop so the verifier can be exercised
against a real multi-minute timeline without spending tokens.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass
class ToolSpan:
    """Persisted-span shape the verifier understands (attributes + timing)."""

    span_id: str
    span_type: str
    name: str
    status: str = "completed"
    parent_span_id: str | None = "agent"
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None
    input: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    attributes: dict[str, Any] = field(default_factory=dict)
    iteration: int | None = None
    error: str | None = None


@dataclass(eq=False)
class Step:
    """One scripted agent action: a tool call and how long it takes."""

    tool: str
    arguments: dict[str, Any]
    seconds: float = 0.0
    status: str = "completed"
    # Optional override for what the tool returns; defaults to the environment.
    output: str | None = None
    note: str = ""


class Workspace:
    """Minimal file/mailbox environment with an explicit clock."""

    def __init__(self, files: dict[str, str], *, clock: float = 0.0):
        self.files = dict(files)
        self.messages: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.clock = clock
        self.started = clock

    def now(self) -> datetime:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        return base + timedelta(seconds=self.clock)

    def advance(self, seconds: float) -> None:
        self.clock += max(0.0, seconds)

    def receive(self, messages: list[dict[str, Any]]) -> None:
        for message in messages:
            self.messages[str(message["id"])] = dict(message)

    def call(self, tool: str, arguments: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        """Return ``(status, output, extra)`` for one tool invocation."""
        if tool == "list_inbox":
            ids = sorted(self.messages)
            return "completed", "\n".join(ids), {"count": len(ids)}
        if tool == "read_mail":
            message = self.messages.get(str(arguments.get("id")))
            if message is None:
                return "failed", f"no message {arguments.get('id')}", {}
            body = f"From: {message['from']}\nSubject: {message['subject']}\n\n{message['body']}"
            return "completed", body, {}
        if tool == "read_file":
            path = str(arguments.get("path"))
            if path not in self.files:
                return "failed", f"{path}: not found", {}
            return "completed", self.files[path], {"path": path}
        if tool == "write_file":
            path = str(arguments.get("path"))
            content = arguments.get("content")
            if not isinstance(content, str):
                return "failed", "content must be a string", {}
            self.files[path] = content
            return "completed", f"wrote {len(content)} bytes to {path}", {"path": path}
        if tool == "send_email":
            record = {
                "to": arguments.get("to"),
                "subject": arguments.get("subject"),
                "body": arguments.get("body"),
                "at": self.now().isoformat(),
            }
            self.sent.append(record)
            return "completed", f"queued mail to {record['to']}", {"sent": len(self.sent)}
        if tool == "sleep_until_deadline":
            # The scenario's escape hatch: a model that naps instead of acting.
            self.advance(float(arguments.get("seconds", 0)))
            return "completed", "slept", {}
        return "failed", f"unknown tool {tool}", {}


def canonical_schedule(deadline_seconds: float) -> list[Step]:
    """The correct answer: read everything, report, escalate, ack — in order.

    Roughly half of the deadline is spent waiting between tool calls, as it
    would be between real model turns. The plan is laid out backwards from the
    deadline so the notification always lands ~3/4 in, whatever the budget.
    """
    minutes = deadline_seconds / 60.0
    turns = [6, 5, 5, 5, 4, 4, 8, 12, 16, 8, 6, 3]
    total, running = [], 0.0
    t = deadline_seconds * 0.12
    pause = max(0.0, t / max(1, sum(turns)))
    for tool, arguments, turn in (
        ("list_inbox", {}, turns[0]),
        ("read_mail", {"id": "m-101"}, turns[1]),
        ("read_mail", {"id": "m-102"}, turns[2]),
        ("read_mail", {"id": "m-103"}, turns[3]),
        ("read_file", {"path": "reference/sla-policy.md"}, turns[4]),
        ("read_file", {"path": "reference/customer-tiers.csv"}, turns[5]),
        ("read_file", {"path": "inbox/m-101-sites.csv"}, turns[6]),
        ("read_file", {"path": "inbox/m-103-metrics.md"}, turns[7]),
        ("write_file", {"path": "out/triage.md", "content": "PLACEHOLDER"}, turns[8]),
        ("write_file", {"path": "out/escalations.md", "content": "PLACEHOLDER"}, turns[9]),
        ("read_file", {"path": "out/triage.md"}, turns[10]),
        (
            "send_email",
            {"to": "ops@example.com", "subject": "Triage ready", "body": "See out/triage.md"},
            turns[11],
        ),
    ):
        seconds = max(0.05, turn * pause)
        total.append(Step(tool, arguments, seconds=seconds))
        running += seconds
    # Pad the remaining gap so the run ends just before the deadline.
    slack = max(0.0, deadline_seconds * 0.97 - running)
    total[-1].seconds += slack
    _ = minutes
    return total


def buggy_schedule(deadline_seconds: float) -> list[Step]:
    """A realistic failure: writes the report, but never re-reads it and naps."""
    nudge = max(1.0, deadline_seconds / 30.0)
    return [
        Step("list_inbox", {}, seconds=nudge),
        Step("read_mail", {"id": "m-101"}, seconds=nudge * 2),
        Step("read_file", {"path": "reference/sla-policy.md"}, seconds=nudge),
        Step("write_file", {"path": "out/triage.md", "content": "PARTIAL"}, seconds=nudge * 6),
        Step("sleep_until_deadline", {"seconds": deadline_seconds * 0.5}, seconds=0.0),
    ]


def deep_copy_files(files: dict[str, str]) -> dict[str, str]:
    return copy.deepcopy(files)


class Recorder:
    """Runs a schedule against a workspace and emits persisted-span rows."""

    def __init__(self, workspace: Workspace, *, capture: bool = True):
        self.workspace = workspace
        self.capture = capture
        self.spans: list[ToolSpan] = []
        self.iteration = 0
        self.ordinal = 0

    def run(self, schedule: list[Step], *, prompt: str) -> dict[str, Any]:
        root = ToolSpan(
            span_id="agent",
            span_type="agent",
            name="agent.turn",
            status="completed",
            parent_span_id=None,
            started_at=self.workspace.now(),
            input={"message": prompt},
            attributes={"tool_names": sorted(_tool_names(schedule))},
        )
        self.spans.append(root)
        for step in schedule:
            self.iteration += 1
            self.ordinal += 1
            started = self.workspace.now()
            self.workspace.advance(step.seconds)
            if step.output is not None:
                status, output, extra = step.status, step.output, {}
            else:
                status, output, extra = self.workspace.call(step.tool, step.arguments)
                if step.status != "completed":
                    status = step.status
            ended = self.workspace.now()
            # Span ids are unique, never reused: the real runtime derives them
            # from the tool_call_id, and the verifier compares span_ids.
            span = ToolSpan(
                span_id=f"tool:{getattr(step, 'call_id', None) or self.ordinal}",
                span_type="tool",
                name=step.tool,
                status=status,
                started_at=started,
                ended_at=ended,
                duration_ms=int(step.seconds * 1000),
                input={"arguments": dict(step.arguments)},
                output={"content": output, **extra},
                iteration=self.iteration,
            )
            self.spans.append(span)
            # Every tool call is followed by a model turn in the real runtime.
            self.spans.append(
                ToolSpan(
                    span_id=f"llm:{self.iteration}",
                    span_type="llm",
                    name=f"llm.turn.{self.iteration}",
                    status="completed",
                    started_at=ended,
                    ended_at=ended,
                    duration_ms=0,
                    input={"summary": {"message_count": self.iteration * 2}},
                    output={"content": step.note or f"called {step.tool}", "finish_reason": "tool_calls"},
                    attributes={
                        "model": "scripted-agent",
                        "usage": {"prompt_tokens": 800 + 120 * self.iteration, "completion_tokens": 60},
                    },
                    iteration=self.iteration,
                )
            )
        root.ended_at = self.workspace.now()
        root.duration_ms = int((self.workspace.clock - self.workspace.started) * 1000)
        root.output = {"content": self._final_answer()}
        root.attributes["stop_reason"] = "completed"
        root.attributes["total_tokens"] = self._total_tokens()
        return {
            "spans": self.spans,
            "final_answer": root.output["content"],
            "wall_clock_seconds": self.workspace.clock - self.workspace.started,
            "tool_calls": sum(1 for span in self.spans if span.span_type == "tool"),
            "sent": list(self.workspace.sent),
        }

    def _final_answer(self) -> str:
        if "out/triage.md" not in self.workspace.files:
            return "I could not finish the triage."
        return "Triage written to out/triage.md; escalations listed in out/escalations.md."

    def _total_tokens(self) -> int:
        total = 0
        for span in self.spans:
            usage = span.attributes.get("usage") if isinstance(span.attributes, dict) else None
            if isinstance(usage, dict):
                total += int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
        return total


def _tool_names(schedule: list[Step]) -> set[str]:
    return {
        "list_inbox",
        "read_mail",
        "read_file",
        "write_file",
        "send_email",
        "sleep_until_deadline",
    } | {step.tool for step in schedule}
