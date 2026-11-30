"""Environment configuration shared by the API and the eval worker.

This module must stay importable in the server process: it only uses the
standard library and never imports deepeval.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_list(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class EvalConfig:
    enabled: bool
    worker_poll_seconds: float
    heartbeat_seconds: int
    lease_seconds: int
    max_attempts: int
    max_run_seconds: int
    retention_days: int
    judge_enabled: bool
    judge_provider: str
    judge_model: str
    judge_api_key: str
    judge_max_chars: int
    judge_language: str
    tool_allowlist: tuple[str, ...]
    tool_denylist: tuple[str, ...]
    # Long-horizon budgets. ``max_run_seconds`` above stays the budget for the
    # evaluation itself (deepeval work); the two fields below bound the
    # *system under test* and the worker's hard ceiling.
    run_timeout_seconds: int = 900
    max_run_attempts: int = 5
    max_eval_seconds: int = 3600
    max_run_budget_seconds: int = 86400
    progress_enabled: bool = True

    @property
    def judge_available(self) -> bool:
        return self.judge_enabled and bool(self.judge_api_key)


def load_eval_config() -> EvalConfig:
    return EvalConfig(
        enabled=_env_bool("EVAL_ENABLED", True),
        worker_poll_seconds=_env_float("EVAL_WORKER_POLL_SECONDS", 2.0),
        heartbeat_seconds=max(1, _env_int("EVAL_HEARTBEAT_SECONDS", 10)),
        lease_seconds=max(5, _env_int("EVAL_LEASE_SECONDS", 60)),
        max_attempts=max(1, _env_int("EVAL_MAX_ATTEMPTS", 3)),
        max_run_seconds=max(30, _env_int("EVAL_MAX_RUN_SECONDS", 900)),
        retention_days=max(1, _env_int("EVAL_RETENTION_DAYS", 30)),
        judge_enabled=_env_bool("EVAL_JUDGE_ENABLED", False),
        judge_provider=os.environ.get("EVAL_JUDGE_PROVIDER", "deepseek").strip().lower(),
        judge_model=os.environ.get("EVAL_JUDGE_MODEL", "deepseek-chat").strip(),
        judge_api_key=os.environ.get("EVAL_JUDGE_API_KEY", "").strip(),
        judge_max_chars=max(1000, _env_int("EVAL_JUDGE_MAX_CHARS", 20000)),
        judge_language=os.environ.get("EVAL_JUDGE_LANGUAGE", "zh").strip().lower() or "zh",
        tool_allowlist=_env_list("EVAL_TOOL_ALLOWLIST"),
        tool_denylist=_env_list("EVAL_TOOL_DENYLIST"),
        # Defaults keep every pre-existing case on the historic 900 s single
        # clock: the run clock only differs once a case or the operator asks
        # for it.
        run_timeout_seconds=max(30, _env_int("EVAL_RUN_TIMEOUT_SECONDS", _env_int("EVAL_MAX_RUN_SECONDS", 900))),
        max_run_attempts=max(1, _env_int("EVAL_MAX_RUN_ATTEMPTS", 5)),
        max_eval_seconds=max(30, _env_int("EVAL_MAX_EVAL_SECONDS", 3600)),
        max_run_budget_seconds=max(30, _env_int("EVAL_MAX_RUN_BUDGET_SECONDS", 86400)),
        progress_enabled=_env_bool("EVAL_PROGRESS_ENABLED", True),
    )


def apply_judge_env(config: EvalConfig) -> None:
    """Map ``EVAL_JUDGE_*`` onto deepeval's provider-specific variables.

    deepeval reads these at import time, so this must run before anything
    imports ``deepeval.config.settings``.
    """
    if not config.judge_available:
        return
    if config.judge_provider == "deepseek":
        os.environ["USE_DEEPSEEK_MODEL"] = "true"
        os.environ["DEEPSEEK_API_KEY"] = config.judge_api_key
        os.environ["DEEPSEEK_MODEL_NAME"] = config.judge_model
        return
    if config.judge_provider == "openai":
        os.environ.pop("USE_DEEPSEEK_MODEL", None)
        os.environ["OPENAI_API_KEY"] = config.judge_api_key
        os.environ["OPENAI_MODEL_NAME"] = config.judge_model
        return
    raise ValueError(
        f"Unsupported EVAL_JUDGE_PROVIDER {config.judge_provider!r}; use 'deepseek' or 'openai'."
    )
