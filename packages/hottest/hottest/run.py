from asyncio import iscoroutine, run
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from inspect import signature
from typing import Any

from pytest import Mark, exit


def _exit_fixture(exit_fixture, fixture, exc_type, error, traceback):
    if error is None:
        return exit_fixture(fixture, exc_type, error, traceback)
    context = error.__context__
    try:
        raise error  # noqa: TRY301
    except BaseException:
        # Restore interpreter-managed state even for frozen exception classes.
        BaseException.with_traceback(error, traceback)
        vars(BaseException)["__context__"].__set__(error, context)
        return bool(exit_fixture(fixture, exc_type, error, traceback))


def run_test(func: Callable[..., Any], fixtures: dict[str, Callable[[], Any]]):
    sig = signature(func)
    kwargs = {}

    try:
        stack = ExitStack()
        error = None
        result = None
        try:
            for param in sig.parameters.values():
                if param.name in fixtures and param.default is param.empty:
                    fixture = kwargs[param.name] = fixtures[param.name]()
                    if hasattr(fixture, "__enter__") and hasattr(fixture, "__exit__"):
                        if getattr(fixture, "_hottest_yield_fixture", False):
                            kwargs[param.name] = stack.enter_context(fixture)
                        else:
                            exit_fixture = type(fixture).__exit__
                            kwargs[param.name] = type(fixture).__enter__(fixture)
                            stack.push(partial(_exit_fixture, exit_fixture, fixture))
            ret = func(**kwargs)
            result = run(ret) if iscoroutine(ret) else ret
        except BaseException as caught:
            error = caught
        # Yield fixtures must resume outside the body's exception handler.
        if error is None:
            stack.close()
        elif not stack.__exit__(type(error), error, error.__traceback__):
            raise error  # noqa: TRY301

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
    else:
        return result
    finally:
        # The exception's traceback points back to this frame.
        error = None
