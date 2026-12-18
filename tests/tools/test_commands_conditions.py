"""Security tests for structured conditions in conditional_action (finding F1).

The old implementation ran the condition string through eval(), which allowed
code execution. These tests check that string payloads are rejected without
running anything, and that the structured operators behave as documented.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import pytest

from zulipchat_mcp.tools.commands import (
    CONDITION_OPS,
    ConditionalActionCommand,
    StructuredCondition,
    build_command,
)

SUBCLASS_ESCAPE = (
    '[x for x in ().__class__.__base__.__subclasses__() if x.__name__=="_wrap_close"]'
    '[0].__init__.__globals__["popen"]("id").read()'
)
SUBCLASS_ESCAPE_SYSTEM = (
    '[x for x in ().__class__.__base__.__subclasses__() if x.__name__=="_wrap_close"]'
    '[0].__init__.__globals__["system"]("id")'
)
IMPORT_ESCAPE = "__import__('os').system('id')"
PAYLOADS = [SUBCLASS_ESCAPE, SUBCLASS_ESCAPE_SYSTEM, IMPORT_ESCAPE, "True", "False"]


@dataclass
class _Ctx:
    data: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)


class _Cmd:
    def __init__(self, status: str) -> None:
        self.status = status
        self.called = False

    def execute(self, context: Any, client: Any) -> dict[str, str]:
        self.called = True
        return {"status": self.status}


class _Conditional(ConditionalActionCommand):
    def _rollback_impl(self, context: Any, client: Any) -> None:  # pragma: no cover
        return None


def _fail(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("a process was started")


@pytest.fixture
def no_subprocess():
    """Make any attempt to start a process fail the test."""
    with (
        patch.object(subprocess.Popen, "__init__", _fail),
        patch.object(os, "system", _fail),
        patch.object(os, "popen", _fail),
    ):
        yield


@pytest.mark.parametrize("payload", PAYLOADS)
def test_string_conditions_rejected_without_running(payload, no_subprocess) -> None:
    with pytest.raises(ValueError, match="no longer supported") as exc:
        StructuredCondition.parse(payload)
    # The error shows the new format so callers can fix their input.
    assert '"op": "len_gt"' in str(exc.value)

    with pytest.raises(ValueError, match="no longer supported"):
        _Conditional(payload, _Cmd("t"))

    with pytest.raises(ValueError, match="no longer supported"):
        build_command(
            {
                "type": "conditional_action",
                "params": {
                    "condition": payload,
                    "true_action": {"type": "search_messages"},
                },
            }
        )


@pytest.mark.parametrize("payload", [SUBCLASS_ESCAPE, IMPORT_ESCAPE])
def test_payload_as_key_is_plain_lookup(payload, no_subprocess) -> None:
    """A payload in 'key' is only a dict key: it is looked up, never run."""
    cond = StructuredCondition.parse({"key": payload, "op": "exists"})
    assert cond.evaluate({}) is False
    assert cond.evaluate({payload: 1}) is True


@pytest.mark.parametrize(
    ("op", "value", "data", "expected"),
    [
        ("exists", None, {"k": 0}, True),
        ("exists", None, {"k": None}, False),
        ("exists", None, {}, False),
        ("not_exists", None, {}, True),
        ("not_exists", None, {"k": "x"}, False),
        ("equals", "a", {"k": "a"}, True),
        ("equals", 2, {"k": 3}, False),
        ("equals", None, {}, True),
        ("not_equals", "a", {"k": "b"}, True),
        ("not_equals", "a", {"k": "a"}, False),
        ("contains", "ell", {"k": "hello"}, True),
        ("contains", "xyz", {"k": "hello"}, False),
        ("contains", 1, {"k": "hello"}, False),
        ("contains", 2, {"k": [1, 2, 3]}, True),
        ("contains", "a", {"k": {"a": 1}}, True),
        ("contains", [1], {"k": {1, 2}}, False),
        ("contains", "a", {"k": 5}, False),
        ("contains", "a", {}, False),
        ("len_gt", 0, {"k": [1]}, True),
        ("len_gt", 0, {"k": []}, False),
        ("len_gt", 0, {}, False),
        ("len_gt", 2, {"k": "abc"}, True),
        ("len_eq", 0, {"k": []}, True),
        ("len_eq", 2, {"k": {"a": 1, "b": 2}}, True),
        ("len_eq", 1, {"k": 7}, False),
    ],
)
def test_ops(op, value, data, expected) -> None:
    raw: dict[str, Any] = {"key": "k", "op": op}
    if value is not None or op in ("equals", "not_equals"):
        raw["value"] = value
    assert StructuredCondition.parse(raw).evaluate(data) is expected


def test_every_op_is_covered() -> None:
    assert CONDITION_OPS == {
        "exists",
        "not_exists",
        "equals",
        "not_equals",
        "contains",
        "len_gt",
        "len_eq",
    }


@pytest.mark.parametrize(
    "raw",
    [
        {"key": "k", "op": "eval"},
        {"key": "k", "op": "greater_than", "value": 1},
        {"key": "k"},
        {"op": "exists"},
        {"key": "", "op": "exists"},
        {"key": 5, "op": "exists"},
        {"key": "k", "op": "equals"},
        {"key": "k", "op": "len_gt"},
        {"key": "k", "op": "len_gt", "value": "1"},
        {"key": "k", "op": "len_gt", "value": -1},
        {"key": "k", "op": "len_eq", "value": True},
        {"key": "k", "op": "exists", "expr": "1"},
        None,
        ["k", "exists"],
    ],
)
def test_invalid_conditions_raise(raw) -> None:
    with pytest.raises(ValueError):
        StructuredCondition.parse(raw)


def test_missing_condition_in_build_command_raises() -> None:
    with pytest.raises(ValueError, match="Condition is required"):
        build_command(
            {
                "type": "conditional_action",
                "params": {"true_action": {"type": "search_messages"}},
            }
        )


def test_conditional_branches_and_skip() -> None:
    cond = {"key": "search_results", "op": "len_gt", "value": 0}
    t, f = _Cmd("true"), _Cmd("false")
    cmd = _Conditional(cond, t, f)
    assert cmd.execute(_Ctx({"search_results": [1]}), None) == {"status": "true"}
    assert cmd.execute(_Ctx({"search_results": []}), None) == {"status": "false"}

    only_true = _Conditional(cond, _Cmd("true"))
    assert only_true.execute(_Ctx({}), None) == {"status": "skipped"}
