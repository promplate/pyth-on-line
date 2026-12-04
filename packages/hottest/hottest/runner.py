from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from time import perf_counter
from traceback import TracebackException
from typing import Literal, override

from pytest import exit, fail, skip, xfail
from termcolor import colored

from ._context import install_context
from ._vendored_reactivity.hmr.core import HMR_CONTEXT, ModuleNotReady, ensure_valid_sources
from ._vendored_reactivity.primitives import BaseDerived, Effect, read_observer


@dataclass(frozen=True)
class TestResult:
    outcome: Literal["PASS", "FAIL", "SKIP", "XFAIL"]
    duration: float
    error: TracebackException | None = None


@dataclass(slots=True)
class _Attempt:
    active: bool = True
    blocked: bool = False
    retry_source: bool = False
    version: int = 0

    def on_read(self, computation: BaseDerived):
        if not self.active:
            return
        try:
            ensure_valid_sources(computation)
        except ModuleNotReady:
            self.blocked = True
            self.version += 1
            raise

    def on_load_error(self):
        if self.active:
            self.retry_source = True
            self.version += 1


class TestTask(Effect[None]):
    def __init__(self, name: str, run: Callable[[], None], enqueue: Callable[["TestTask"], None]):
        self.name = name
        self.enqueue = enqueue
        super().__init__(run, call_immediately=False, context=HMR_CONTEXT)
        self.attempt = _Attempt(active=False)

    @override
    def trigger(self):
        self.enqueue(self)

    def execute(self):
        self.attempt = attempt = _Attempt()
        token = read_observer.set(attempt)
        try:
            result = super().trigger()
            if attempt.blocked:
                raise ModuleNotReady
            return result
        finally:
            attempt.active = False
            read_observer.reset(token)


class TestRunner:
    def __init__(self):
        self.tests: list[TestTask] = []
        self.pending: set[TestTask] = set()
        self.results: dict[TestTask, TestResult] = {}
        self.running = False
        self._restore_context = install_context()

    def add(self, name: str, run: Callable[[], None]):
        task = TestTask(name, run, self.enqueue)
        self.tests.append(task)
        self.pending.add(task)

    def enqueue(self, task: TestTask):
        if not self.running:
            self.pending.add(task)

    def run_pending(self):
        completed: set[TestTask] = set()
        self.running = True
        try:
            for test in self.tests:
                if test not in self.pending:
                    continue
                self.pending.remove(test)
                start = perf_counter()
                try:
                    test.execute()
                except ModuleNotReady:
                    self.pending.add(test)
                    continue
                except exit.Exception:
                    raise
                except (Exception, fail.Exception, skip.Exception, BaseExceptionGroup) as exc:
                    if isinstance(exc, BaseExceptionGroup):
                        retry, errors = exc.split(ModuleNotReady)
                        if errors is None:
                            self.pending.add(test)
                            continue
                        if errors.subgroup(exit.Exception) or errors.split((Exception, fail.Exception, skip.Exception))[1]:
                            if retry is not None:
                                raise errors from None
                            raise
                        if retry is not None:
                            self.pending.add(test)
                        exc = errors
                    if isinstance(exc, skip.Exception) or (isinstance(exc, BaseExceptionGroup) and exc.split(skip.Exception)[1] is None):
                        outcome = "SKIP"
                    elif isinstance(exc, xfail.Exception):
                        outcome = "XFAIL"
                    else:
                        outcome = "FAIL"
                    result = TestResult(outcome, perf_counter() - start, TracebackException.from_exception(exc))
                else:
                    result = TestResult("PASS", perf_counter() - start)
                if test.attempt.retry_source or test.attempt.blocked:
                    self.pending.add(test)
                self.results[test] = result
                completed.add(test)
        finally:
            self.running = False
            self.render(completed)

    def render(self, completed: set[TestTask]):
        print("\nLast completed test results:")
        colors = {"PASS": "green", "FAIL": "red", "SKIP": "yellow", "XFAIL": "yellow"}
        for test in self.tests:
            if (result := self.results.get(test)) is None:
                continue
            status = colored(result.outcome, colors[result.outcome])
            cached = " (cached)" if test not in completed else ""
            print(f"{test.name} {status} {result.duration:.3f}s{cached}")
            if result.error:
                details = result.error.format() if result.outcome == "FAIL" or result.error.exceptions is not None else result.error.format_exception_only()
                print("".join(details).rstrip())

        counts = Counter(result.outcome for result in self.results.values())
        summary = f"{counts['PASS']} passed, {counts['FAIL']} failed"
        for outcome, label in (("SKIP", "skipped"), ("XFAIL", "xfailed")):
            if counts[outcome]:
                summary += f", {counts[outcome]} {label}"
        print(f"{summary}; {len(completed)} ran this update", flush=True)

    def report_pending(self):
        if self.pending:
            print(f"{len(self.pending)} test(s) queued for the next file change.", flush=True)

    def dispose(self):
        try:
            for test in self.tests:
                test.dispose()
            self.pending.clear()
        finally:
            self._restore_context()
