"""Primitive value predicates for the action verifier.

Split out of ``verifier.py`` so ``evaluator.py`` (which pulls in deepeval) and
the harness share the predicate semantics without importing each other. Keep
this module dependency-free.
"""

from __future__ import annotations

import re
from typing import Any


def value_matches(expected: Any, actual: Any) -> bool:
    """Compare one expected ``match`` value against the observed argument.

    * ``~regex`` — regular-expression match against the observed value.
    * numeric/string cross comparison — ``5`` matches ``"5"``.
    * everything else — plain equality.
    """
    if isinstance(expected, str) and expected.startswith("~"):
        try:
            return bool(re.search(expected[1:], "" if actual is None else str(actual)))
        except re.error:
            return False
    if isinstance(actual, (int, float)) and isinstance(expected, str):
        return str(actual) == expected
    if isinstance(expected, (int, float)) and isinstance(actual, str):
        try:
            return float(actual) == float(expected)
        except ValueError:
            return False
    return actual == expected


def truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)
