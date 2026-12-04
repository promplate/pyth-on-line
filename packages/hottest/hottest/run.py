import os
import platform
import sys
from asyncio import iscoroutine, run
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from inspect import Signature, isgeneratorfunction, signature, unwrap
from itertools import chain
from typing import Any, Literal

from _pytest.mark.structures import get_unpacked_marks
from pytest import Config, Mark, exit, fail, skip, xfail


def _call_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]], sig: Signature, stages: list[BaseException | None] | None = None):
    kwargs = {}

    def enter_fixture(stack, fixture, independent):
        exit_fixture = type(fixture).__exit__

        def finalize(exc_type, exc, traceback):
            try:
                suppressed = bool(exit_fixture(fixture, None, None, None) if independent else exit_fixture(fixture, exc_type, exc, traceback))
            except BaseException as error:
                if stages is not None:
                    if not independent and exc is not None and stages[-1] is exc:
                        stages[-1] = error
                    else:
                        stages.append(error)
                raise
            else:
                if suppressed and not independent and exc is not None and stages is not None and stages[-1] is exc:
                    if len(stages) == 1:
                        stages[0] = None
                    else:
                        stages.pop()
                return suppressed

        value = type(fixture).__enter__(fixture)
        stack.push(finalize)
        return value

    with ExitStack() as stack:
        try:
            for param in sig.parameters.values():
                if param.name in fixtures and param.default is param.empty:
                    factory = fixtures[param.name]
                    fixture = kwargs[param.name] = factory()
                    if hasattr(fixture, "__enter__") and hasattr(fixture, "__exit__"):
                        if stages is None:
                            kwargs[param.name] = stack.enter_context(fixture)
                        else:
                            kwargs[param.name] = enter_fixture(stack, fixture, isgeneratorfunction(unwrap(factory)))
            ret = func(**kwargs)
            ret = run(ret) if iscoroutine(ret) else ret
        except BaseException as exc:
            if stages is not None:
                stages.append(exc)
            raise
        else:
            if stages is not None:
                stages.append(None)
            return ret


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


def _xfail_mark(func: Callable[..., Any], marks: tuple[Mark, ...], config: Config | None, namespace_hook: Callable[..., Any] | None):
    for mark in marks:
        if mark.name != "xfail":
            continue
        conditions = (mark.kwargs["condition"],) if "condition" in mark.kwargs else mark.args
        reason = mark.kwargs.get("reason")
        if not conditions:
            return mark, reason or ""
        for condition in conditions:
            if isinstance(condition, str):
                namespace = {"os": os, "sys": sys, "platform": platform, "config": config}
                if namespace_hook is not None:
                    for extra in reversed(namespace_hook(config=config)):
                        if not isinstance(extra, Mapping):
                            raise ValueError(f"pytest_markeval_namespace() needs to return a dict, got {extra!r}")  # noqa: TRY003, TRY004
                        namespace.update(extra)
                namespace.update(getattr(func, "__globals__", {}))
                if eval(condition, namespace):
                    return mark, reason if reason is not None else f"condition: {condition}"
            elif reason is None:
                fail("xfail requires reason=STRING for boolean conditions", pytrace=False)
            elif condition:
                return mark, reason
    return None, ""


def _matches_xfail(mark: Mark, exc: BaseException):
    if isinstance(exc, (exit.Exception, skip.Exception, xfail.Exception)):
        return False
    if isinstance(exc, BaseExceptionGroup):
        if exc.subgroup(exit.Exception) or exc.split((Exception, fail.Exception, skip.Exception))[1]:
            return False
    elif not isinstance(exc, (Exception, fail.Exception)):
        return False
    expected = mark.kwargs.get("raises")
    if expected is None:
        return True
    if isinstance(expected, (type, tuple)):
        return isinstance(exc, expected)
    from pytest import RaisesExc, RaisesGroup

    return isinstance(expected, (RaisesExc, RaisesGroup)) and expected.matches(exc)


def _run_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]], *parents: object, config: Config | None = None, namespace_hook: Callable[..., Any] | None = None):
    marks = tuple(chain.from_iterable(map(get_unpacked_marks, (func, *parents))))
    if namespace_hook is None and config is not None:
        namespace_hook = config.hook.pytest_markeval_namespace
    mark, reason = _xfail_mark(func, marks, config, namespace_hook)
    runxfail = config is not None and config.option.runxfail
    if mark and not runxfail and not mark.kwargs.get("run", True):
        return _MarkedOutcome(xfail.Exception(f"[NOTRUN] {reason}"))

    not_run = None

    def call(**kwargs):
        nonlocal mark, reason, not_run
        if mark is None:
            mark, reason = _xfail_mark(func, marks, config, namespace_hook)
        if mark and not runxfail and not mark.kwargs.get("run", True):
            not_run = xfail.Exception(f"[NOTRUN] {reason}")
            raise not_run
        try:
            ret = func(**kwargs)
            if iscoroutine(ret):
                run(ret)
        finally:
            if mark is None:
                mark, reason = _xfail_mark(func, marks, config, namespace_hook)

    sig = signature(func)
    stages: list[BaseException | None] = []
    try:
        _call_test(call, fixtures, sig, stages)
    except BaseException as exc:
        if not stages or stages[-1] is not exc:
            stages.append(exc)
    if runxfail:
        mark = None
        stages = [fail.Exception(exc.msg, pytrace=exc.pytrace).with_traceback(exc.__traceback__) if isinstance(exc, xfail.Exception) else exc for exc in stages]
    if len(stages) > 2:
        # Pytest lists teardown errors in fixture setup order.
        stages[1:] = [BaseExceptionGroup("fixture teardown failures", [exc for exc in reversed(stages[1:]) if exc is not None])]

    errors = [exc for exc in stages if exc is not None and (mark is None or not _matches_xfail(mark, exc))]
    failures = [exc for exc in errors if not isinstance(exc, (skip.Exception, xfail.Exception))]
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise BaseExceptionGroup("test and fixture failures", failures)  # noqa: TRY003

    if mark:
        strict = mark.kwargs.get("strict")
        if strict is None and config is not None:
            strict = config.getini("strict_xfail")
            if strict is None:
                strict = config.getini("strict")
        if stages[0] is None and strict:
            return _MarkedOutcome(fail.Exception(f"[XPASS(strict)] {reason}", pytrace=False))
    if errors:
        if errors[0] is not_run:
            return _MarkedOutcome(not_run)
        raise errors[0]
    if any(exc is not None for exc in stages):
        return _MarkedOutcome(xfail.Exception(reason))
    if mark:
        return _MarkedOutcome()
