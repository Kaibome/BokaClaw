"""Database-queue worker for queued evaluations.

Run with ``python -m app.eval.worker`` inside the ``bokaclaw-eval`` image. The
row itself is the queue: claim with ``FOR UPDATE SKIP LOCKED``, renew the lease
with a heartbeat, and settle exactly once with a conditional ``finish``.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
os.environ.setdefault("DEEPEVAL_CACHE_FOLDER", "/tmp/deepeval")

from app.eval.budget import EvalBudget, resolve_budget
from app.eval.config import EvalConfig, apply_judge_env, load_eval_config
from app.eval.evaluator import EvalExecutionError, evaluate_run
from app.eval.progress import record_checkpoint, record_phase, run_phases, seed_run_phases
from app.eval.repo import EvalRepository

log = logging.getLogger("eval.worker")

HEALTH_FILE = Path(os.environ.get("EVAL_HEALTH_FILE", "/tmp/eval-worker-heartbeat"))


class EvalWorker:
    def __init__(self, config: EvalConfig | None = None, repo: EvalRepository | None = None):
        self.config = config or load_eval_config()
        self.repo = repo or EvalRepository()
        self.worker_id = os.environ.get("EVAL_WORKER_ID") or f"eval-{socket.gethostname()}"
        self._stop = threading.Event()
        self._last_recover = 0.0
        self._last_prune = 0.0
        self._current_row: Any = None

    def _progress(self, eval_id: Any, phase: str, status: str = "running", **detail: Any) -> None:
        """Best-effort progress write; never let it disturb the evaluation."""
        if not getattr(self.config, "progress_enabled", True):
            return
        try:
            record_phase(
                eval_id,
                phase,
                status,
                attempt=int(getattr(self._current_row, "attempt", 1) or 1),
                detail=detail or None,
            )
        except Exception:  # noqa: BLE001
            log.debug("progress write failed for eval %s phase %s", eval_id, phase, exc_info=True)

    def _checkpoint(self, eval_id: Any, kind: str, payload: dict[str, Any]) -> None:
        if not getattr(self.config, "progress_enabled", True):
            return
        try:
            record_checkpoint(eval_id, kind, payload)
        except Exception:  # noqa: BLE001
            log.debug("checkpoint write failed for eval %s", eval_id, exc_info=True)

    def run_forever(self) -> int:
        apply_judge_env(self.config)
        self._install_signal_handlers()
        log.info(
            "eval worker %s started (judge=%s, poll=%.1fs, lease=%ss)",
            self.worker_id,
            self.config.judge_available,
            self.config.worker_poll_seconds,
            self.config.lease_seconds,
        )
        while not self._stop.is_set():
            self._touch_health()
            try:
                self._recover_if_due()
                if not self.config.enabled:
                    self._stop.wait(self.config.worker_poll_seconds)
                    continue
                row = self.repo.claim(self.worker_id)
                if row is None:
                    self._stop.wait(self.config.worker_poll_seconds)
                    continue
                log.info("claimed eval %s (attempt %s)", row.id, row.attempt)
                self._process(row)
            except Exception:
                log.exception("eval worker loop failed")
                self._stop.wait(self.config.worker_poll_seconds)
        log.info("eval worker %s stopped", self.worker_id)
        return 0

    def _install_signal_handlers(self) -> None:
        def _handle(signum: int, _frame: Any) -> None:
            log.info("received signal %s, stopping after the current eval", signum)
            self._stop.set()

        for signum in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(signum, _handle)
            except ValueError:
                # Not the main thread (tests); skipping is fine.
                pass

    def _touch_health(self) -> None:
        try:
            HEALTH_FILE.touch()
        except OSError:
            log.warning("cannot write health file %s", HEALTH_FILE)

    def _recover_if_due(self) -> None:
        now = time.monotonic()
        if now - self._last_recover < max(30.0, self.config.lease_seconds / 2):
            return
        self._last_recover = now
        counts = self.repo.recover_stale(
            lease_seconds=self.config.lease_seconds,
            max_attempts=self.config.max_attempts,
        )
        if any(counts.values()):
            log.warning("recovered stale evals: %s", counts)
        if now - self._last_prune >= 3600:
            self._last_prune = now
            pruned = self.repo.prune_finished(retention_days=self.config.retention_days)
            if pruned:
                log.info("pruned %s finished evals older than %s days", pruned, self.config.retention_days)

    def _process(self, row: Any) -> None:
        hb_stop = threading.Event()
        cancel_flag = threading.Event()
        lost_flag = threading.Event()
        # A cancel may have arrived between claim and this point; do not start
        # the evaluation just to notice it ten seconds later.
        owned, cancel_requested = self.repo.heartbeat_state(row.id, self.worker_id)
        if not owned:
            log.warning("eval %s lost its lease before starting", row.id)
            return
        if cancel_requested:
            self.repo.finish(
                row.id,
                self.worker_id,
                status="cancelled",
                error_code="eval_cancelled",
                error_detail="Cancellation was requested before the evaluation started.",
            )
            log.info("eval %s cancelled before it started", row.id)
            return
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(row.id, hb_stop, cancel_flag, lost_flag),
            name=f"eval-heartbeat-{row.id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            self._execute(row, cancel_flag, lost_flag)
        finally:
            hb_stop.set()
            heartbeat.join(timeout=2)

    def _execute(self, row: Any, cancel_flag: threading.Event, lost_flag: threading.Event) -> None:
        self._current_row = row
        run = self.repo.get_run(row.run_id)
        if run is None:
            self._finish_failed(row, "eval_run_not_found", "The target agent run no longer exists.")
            return
        spans = self.repo.list_spans(row.run_id)
        if not spans:
            self._finish_failed(
                row,
                "eval_no_spans",
                "The run has no persisted spans (capture disabled or unsampled).",
            )
            return

        budget = self._budget(row, run)
        self._publish_run_progress(row, run, spans, budget)

        box: dict[str, Any] = {}

        def progress(phase: str, detail: dict[str, Any] | None = None) -> None:
            if phase == "scoring" and isinstance(detail, dict) and detail.get("stage") == "start":
                self._checkpoint(row.id, "eval_started", {"budget": budget.as_dict()})
            self._progress(row.id, phase, "running", **(detail or {}))

        def target() -> None:
            try:
                box["outcome"] = evaluate_run(
                    run=run,
                    spans=spans,
                    golden_snapshot=row.golden_snapshot,
                    golden_hash=row.golden_hash,
                    use_llm_judge=row.use_llm_judge,
                    judge_max_chars=self.config.judge_max_chars,
                    judge_language=self.config.judge_language,
                    tool_allowlist=self.config.tool_allowlist,
                    tool_denylist=self.config.tool_denylist,
                    on_progress=progress,
                )
            except EvalExecutionError as exc:
                box["error"] = exc
            except Exception as exc:  # noqa: BLE001 - worker must always settle the row
                box["error"] = EvalExecutionError("eval_execution_failed", str(exc))

        self._progress(row.id, "loading", "completed", spans=len(spans), budget=budget.as_dict())
        thread = threading.Thread(target=target, name=f"eval-run-{row.id}", daemon=True)
        thread.start()
        deadline = time.monotonic() + budget.eval_seconds
        while thread.is_alive() and time.monotonic() < deadline and not self._stop.is_set():
            thread.join(timeout=1.0)

        if thread.is_alive():
            if self._stop.is_set():
                # Graceful shutdown mid-eval: do not settle a half-finished run as
                # timed out. Stop heartbeating and let stale recovery requeue it.
                log.info("eval %s still running at shutdown; leaving the row to stale recovery", row.id)
                return
            log.error("eval %s exceeded %ss", row.id, budget.eval_seconds)
            self._progress(row.id, "scoring", "failed", reason="eval_timeout", budget=budget.as_dict())
            self._finish_failed(
                row,
                "eval_timeout",
                f"Evaluation exceeded its {budget.eval_seconds}s worker budget ({budget.eval_source}); "
                "set metadata.budget.eval_seconds to allow more time for this case.",
            )
            return

        if lost_flag.is_set():
            log.warning("eval %s lost its lease; leaving the row to stale recovery", row.id)
            return

        error = box.get("error")
        if error is not None:
            self._finish_failed(row, error.code, error.detail)
            return

        outcome = box["outcome"]
        self._checkpoint(
            row.id,
            "eval_scored",
            {
                "overall_success": outcome.overall_success,
                "metric_names": [row_.get("name") for row_ in outcome.metrics],
                "duration_ms": outcome.duration_ms,
                "budget": budget.as_dict(),
            },
        )
        if cancel_flag.is_set():
            self.repo.finish(
                row.id,
                self.worker_id,
                status="cancelled",
                metrics=outcome.metrics,
                warnings=outcome.warnings,
                overall_success=outcome.overall_success,
                judge_model=outcome.judge_model,
                token_cost=outcome.token_cost,
                duration_ms=outcome.duration_ms,
                error_code="eval_cancelled",
                error_detail="Cancellation was requested while the evaluation was running.",
            )
            log.info("eval %s cancelled", row.id)
            return

        settled = self.repo.finish(
            row.id,
            self.worker_id,
            status="completed",
            metrics=outcome.metrics,
            warnings=outcome.warnings,
            raw_result=outcome.raw_result,
            overall_success=outcome.overall_success,
            judge_model=outcome.judge_model,
            token_cost=outcome.token_cost,
            duration_ms=outcome.duration_ms,
        )
        if not settled:
            log.warning("eval %s changed owner before it could be settled", row.id)
        else:
            self._progress(row.id, "settling", "completed", overall_success=outcome.overall_success)
            log.info(
                "eval %s completed: overall=%s in %sms (eval budget %ss, run budget %ss)",
                row.id,
                outcome.overall_success,
                outcome.duration_ms,
                budget.eval_seconds,
                budget.run_seconds,
            )

    def _budget(self, row: Any, run: Any) -> EvalBudget:
        budget = resolve_budget(golden_snapshot=row.golden_snapshot, run=run, config=self.config)
        for warning in budget.warnings:
            log.warning("eval %s budget: %s", row.id, warning)
        if budget.run_over_budget:
            log.warning(
                "eval %s scores a run that took %.0fs, over its %ss run budget (%s)",
                row.id,
                budget.run_elapsed_seconds,
                budget.run_seconds,
                budget.run_source,
            )
        return budget

    def _publish_run_progress(self, row: Any, run: Any, spans: list[Any], budget: EvalBudget) -> None:
        """Write the phase timeline once so progress is visible immediately.

        Independent of ``progress_enabled`` only in the sense that a dead
        database is ignored: this is the read side of ``/evals/{id}``.
        """
        if not self.config.progress_enabled:
            return
        try:
            attempt = int(getattr(row, "attempt", 1) or 1)
            phases = run_phases(spans)
            seed_run_phases(row.id, phases, attempt=attempt)
            record_checkpoint(
                row.id,
                "run_summary",
                {
                    "run_id": str(getattr(run, "id", "")),
                    "run_status": getattr(run, "status", None),
                    "phases": len(phases),
                    "tool_calls": sum(1 for span in spans if getattr(span, "span_type", None) == "tool"),
                    "total_tokens": getattr(run, "total_tokens", None),
                    "budget": budget.as_dict(),
                },
            )
        except Exception:  # noqa: BLE001
            log.debug("run progress publish failed for eval %s", row.id, exc_info=True)

    def _finish_failed(self, row: Any, code: str, detail: str) -> None:
        self.repo.finish(
            row.id,
            self.worker_id,
            status="failed",
            error_code=code,
            error_detail=detail,
        )
        log.error("eval %s failed: %s: %s", row.id, code, detail)

    def _heartbeat_loop(
        self,
        eval_id: Any,
        stop: threading.Event,
        cancel_flag: threading.Event,
        lost_flag: threading.Event,
    ) -> None:
        while not stop.is_set():
            try:
                owned, cancel_requested = self.repo.heartbeat_state(eval_id, self.worker_id)
            except Exception:
                log.exception("heartbeat for eval %s failed", eval_id)
            else:
                if not owned:
                    lost_flag.set()
                    return
                if cancel_requested:
                    cancel_flag.set()
                self._touch_health()
            if stop.wait(self.config.heartbeat_seconds):
                return


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("EVAL_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s - %(levelname)s - [%(name)s] %(message)s",
    )
    try:
        return EvalWorker().run_forever()
    except Exception:
        log.exception("eval worker crashed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
