"""Long-horizon harness cases, runnable from the repository root.

``tests/agent_eval`` is collected by the server CI with ``PYTHONPATH=server``,
so this wrapper keeps the harness covered there as well (in ``--fast`` mode,
which skips only the real waits). The detailed assertions live in
``server/tests/test_eval_long_horizon_harness.py``; this file only proves the
harness runs from the other collection root.
"""

from __future__ import annotations

import sys
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
if str(_EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(_EVAL_DIR))

from run_long_horizon import main, run_case  # noqa: E402


def test_the_long_horizon_case_passes_end_to_end():
    report = run_case(fast=True)

    assert report["overall_success"] is True, report["reason"]
    assert report["phases"]
    assert report["run"]["tool_calls"] > 0


def test_the_broken_agent_fails_the_case():
    assert main(["--fast", "--agent", "broken"]) == 1
