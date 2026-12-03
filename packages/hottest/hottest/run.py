import os
import platform
import sys
from asyncio import iscoroutine, run
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from inspect import Signature, signature
from itertools import chain
from typing import Any, Literal

from _pytest.mark.structures import get_unpacked_marks
from pytest import Mark, exit, fail, skip, xfail


def _call_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]], sig: Signature):
    kwargs = {}

    with ExitStack() as stack:
        for param in sig.parameters.values():
            if param.name in fixtures and param.default is param.empty:
                fixture = kwargs[param.name] = fixtures[param.name]()
                if hasattr(fixture, "__enter__") and hasattr(fixture, "__exit__"):
                    kwargs[param.name] = stack.enter_context(fixture)
        ret = func(**kwargs)
        return run(ret) if iscoroutine(ret) else ret


def run_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]]):
    """Return the test value, or None for a matching xfail exception."""
    sig = signature(func)
    try:
        return _call_test(func, fixtures, sig)
    except exit.Exception:
        raise
    except Exception as e:
        if isinstance(e, BaseExceptionGroup) and e.subgroup(exit.Exception):
            raise
        marks: list[Mark] = getattr(func, "pytestmark", [])
        for mark in marks:
            if mark.name == "xfail":
                expected_exception = mark.kwargs.get("raises", Exception)
                if isinstance(e, expected_exception):
                    break
        else:
            raise


@dataclass(frozen=True)
class _MarkedOutcome:
    """An active xfail marker produced XPASS or the given pytest outcome."""

    error: BaseException | None = None

    def report(self) -> Literal["XPASS"]:
        if self.error is not None:
            raise self.error
        return "XPASS"


def _xfail_mark(func: Callable[..., Any], parents: tuple[object, ...]):
    for mark in chain.from_iterable(map(get_unpacked_marks, (func, *parents))):
        if mark.name != "xfail":
            continue
        conditions = (mark.kwargs["condition"],) if "condition" in mark.kwargs else mark.args
        reason = mark.kwargs.get("reason")
        if not conditions:
            return mark, reason or ""
        for condition in conditions:
            if isinstance(condition, str):
                if eval(condition, {"os": os, "sys": sys, "platform": platform, **getattr(func, "__globals__", {})}):
                    return mark, reason if reason is not None else f"condition: {condition}"
            elif reason is None:
                fail("xfail requires reason=STRING for boolean conditions", pytrace=False)
            elif condition:
                return mark, reason
    return None, ""


def _matches_xfail(mark: Mark, exc: BaseException):
    expected = mark.kwargs.get("raises")
    if expected is None:
        return True
    if isinstance(expected, (type, tuple)):
        return isinstance(exc, expected)
    from pytest import RaisesExc, RaisesGroup

    return isinstance(expected, (RaisesExc, RaisesGroup)) and expected.matches(exc)


def _run_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]], *parents: object):
    mark, reason = _xfail_mark(func, parents)
    if mark and not mark.kwargs.get("run", True):
        return _MarkedOutcome(xfail.Exception(f"[NOTRUN] {reason}"))

    sig = signature(func)
    try:
        _call_test(func, fixtures, sig)
    except (exit.Exception, xfail.Exception):
        raise
    except (Exception, fail.Exception, BaseExceptionGroup) as exc:
        if isinstance(exc, BaseExceptionGroup) and (exc.subgroup(exit.Exception) or exc.split((Exception, fail.Exception, skip.Exception))[1]):
            raise
        if mark and _matches_xfail(mark, exc):
            return _MarkedOutcome(xfail.Exception(reason))
        raise

    if mark:
        if mark.kwargs.get("strict", False):
            return _MarkedOutcome(fail.Exception(f"[XPASS(strict)] {reason}", pytrace=False))
        return _MarkedOutcome()
