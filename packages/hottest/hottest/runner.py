from collections import Counter
from collections.abc import Callable
from concurrent import futures
from dataclasses import dataclass
from time import perf_counter
from traceback import TracebackException
from typing import Literal, override

from pytest import exit, fail, skip, xfail
from termcolor import colored

from ._vendored_reactivity.hmr.core import HMR_CONTEXT, ModuleNotReady, bind_source_context, ensure_valid_sources
from ._vendored_reactivity.primitives import BaseDerived, Effect, read_observer


@dataclass(frozen=True)
class TestResult:
    outcome: Literal["PASS", "FAIL", "SKIP", "XFAIL"]
    duration: float
    error: TracebackException | None = None


class TestTask(Effect[None]):
    def __init__(self, name: str, run: Callable[[], None], enqueue: Callable[["TestTask"], None]):
        self.name = name
        self.enqueue = enqueue
        super().__init__(run, call_immediately=False, context=HMR_CONTEXT)
        self.on_read = self._on_read
        self.blocked = False
        self.retry_source = False

    @override
    def trigger(self):
        self.enqueue(self)

    def execute(self):
        self.blocked = False
        self.retry_source = False
        original_submit = futures.ThreadPoolExecutor.submit

        def submit(executor, fn, /, *args, **kwargs):
            if read_observer.get() is not None and not isinstance(executor, getattr(futures, "InterpreterPoolExecutor", ())):
                fn = bind_source_context(fn)
            return original_submit(executor, fn, *args, **kwargs)

        token = read_observer.set(self)
        futures.ThreadPoolExecutor.submit = submit
        try:
            result = super().trigger()
            if self.blocked:
                raise ModuleNotReady
            return result
        finally:
            futures.ThreadPoolExecutor.submit = original_submit
            read_observer.reset(token)

    def _on_read(self, computation: BaseDerived):
        try:
            ensure_valid_sources(computation)
        except ModuleNotReady:
            self.blocked = True
            raise

    def _on_load_error(self):
        self.retry_source = True


class TestRunner:
    def __init__(self):
        self.tests: list[TestTask] = []
        self.pending: set[TestTask] = set()
        self.results: dict[TestTask, TestResult] = {}
        self.running = False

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
                    outcome = "SKIP" if isinstance(exc, skip.Exception) else "XFAIL" if isinstance(exc, xfail.Exception) else "FAIL"
                    result = TestResult(outcome, perf_counter() - start, TracebackException.from_exception(exc))
                else:
                    result = TestResult("PASS", perf_counter() - start)
                if test.retry_source or test.blocked:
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
                details = result.error.format() if result.outcome == "FAIL" else result.error.format_exception_only()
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
        for test in self.tests:
            test.dispose()
        self.pending.clear()
