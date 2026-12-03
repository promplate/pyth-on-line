import os
import platform
import sys
from asyncio import iscoroutine, run
from collections.abc import Callable
from contextlib import ExitStack
from enum import StrEnum
from inspect import Signature, signature
from typing import Any

from pytest import Mark, exit, fail, xfail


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


class _Outcome(StrEnum):
    PASS = "PASS"
    XPASS = "XPASS"


def _xfail_mark(func: Callable[..., Any]):
    marks: list[Mark] = getattr(func, "pytestmark", [])
    for mark in marks:
        if mark.name != "xfail":
            continue
        conditions = (mark.kwargs["condition"],) if "condition" in mark.kwargs else mark.args
        if not conditions or any(
            eval(condition, {"os": os, "sys": sys, "platform": platform, **getattr(func, "__globals__", {})}) if isinstance(condition, str) else condition for condition in conditions
        ):
            return mark


def _run_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]]):
    mark = _xfail_mark(func)
    reason = mark.kwargs.get("reason", "") if mark else ""
    if mark and not mark.kwargs.get("run", True):
        xfail(f"[NOTRUN] {reason}")

    try:
        _call_test(func, fixtures, signature(func))
    except (exit.Exception, xfail.Exception):
        raise
    except (Exception, fail.Exception) as exc:
        if isinstance(exc, BaseExceptionGroup) and exc.subgroup(exit.Exception):
            raise
        expected_exception = mark.kwargs.get("raises") if mark else None
        if mark and (expected_exception is None or isinstance(exc, expected_exception)):
            xfail(reason)
        raise

    if mark:
        if mark.kwargs.get("strict", False):
            fail(f"[XPASS(strict)] {reason}", pytrace=False)
        return _Outcome.XPASS
    return _Outcome.PASS
