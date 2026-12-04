from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from json import loads
from os import environ, pathsep
from pathlib import Path
from re import MULTILINE, findall, search
from subprocess import run
from sys import exception, executable
from textwrap import dedent, indent

from hottest import run_test
from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT, ModuleNotReady
from hottest.fixtures import _yield_fixture
from hottest.runner import TestRunner as Runner
from pytest import exit, fail, fixture, importorskip, mark, raises, skip, xfail


@fixture
def runner(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    instance = Runner()
    try:
        yield instance
    finally:
        instance.dispose()


def test_notifications_are_deferred_deduplicated_and_run_in_collection_order(runner):
    first, second = HMR_CONTEXT.signal(0), HMR_CONTEXT.signal(0)
    calls = []
    runner.add("first", lambda: calls.append(("first", first.get())))
    runner.add("second", lambda: calls.append(("second", second.get())))
    assert calls == []
    runner.run_pending()
    calls.clear()

    second.set(1)
    first.set(1)
    second.set(2)
    assert calls == []
    runner.run_pending()
    runner.run_pending()
    assert calls == [("first", 1), ("second", 2)]


def test_interpreter_pool_accepts_shareable_calls(runner):
    interpreter = importorskip("concurrent.futures.interpreter", exc_type=ImportError)
    value = HMR_CONTEXT.signal(-7)
    with interpreter.InterpreterPoolExecutor(1) as pool:

        def attempt():
            assert pool.submit(abs, value.get()).result() == 7

        runner.add("interpreter", attempt)
        runner.run_pending()
        assert runner.results[runner.tests[0]].outcome == "PASS"


def test_fixture_body_and_teardown_writes_update_app_effects_without_rerunning_tests(runner):
    value = HMR_CONTEXT.signal(0)
    attempts, observed = [], []

    class Fixture:
        def __enter__(self):
            value.set(1)
            return value

        def __exit__(self, *_):
            value.set(3)

    def mutate(signal):
        attempts.append(("mutate", signal.get()))
        signal.set(2)

    runner.add("observe", lambda: attempts.append(("observe", value.get())))
    runner.add("mutate", lambda: run_test(mutate, {"signal": Fixture}))
    with HMR_CONTEXT.effect(lambda: observed.append(value.get())):
        runner.run_pending()
        runner.run_pending()

    assert attempts == [("observe", 0), ("mutate", 1)]
    assert observed == [0, 1, 2, 3]


def test_only_current_conditional_dependencies_schedule_a_rerun(runner):
    choose_left = HMR_CONTEXT.signal(True)
    left, right = HMR_CONTEXT.signal(1), HMR_CONTEXT.signal(2)
    calls = []
    runner.add("conditional", lambda: calls.append(left.get() if choose_left.get() else right.get()))
    runner.run_pending()
    right.set(20)
    runner.run_pending()
    choose_left.set(False)
    runner.run_pending()
    left.set(10)
    runner.run_pending()
    right.set(21)
    runner.run_pending()
    assert calls == [1, 20, 21]


def test_unaffected_failure_keeps_its_result_and_assertion_traceback(runner, capsys):
    value, other = HMR_CONTEXT.signal(0), HMR_CONTEXT.signal(0)
    calls = []

    def bad():
        calls.append("bad")
        assert value.get() == 1, "broken assertion"

    runner.add("bad", bad)
    runner.add("good", lambda: calls.append(("good", other.get())))
    runner.run_pending()
    capsys.readouterr()
    other.set(1)
    runner.run_pending()
    report = capsys.readouterr().out
    assert calls == ["bad", ("good", 0), ("good", 1)]
    assert search(r"^bad FAIL .*\(cached\)$", report, MULTILINE)
    assert 'assert value.get() == 1, "broken assertion"' in report


@mark.parametrize(("action", "outcome"), [(fail, "FAIL"), (skip, "SKIP"), (xfail, "XFAIL")])
def test_pytest_outcomes_are_recorded_and_replaced_after_recovery(runner, action, outcome):
    version = HMR_CONTEXT.signal(0)

    def attempt():
        if version.get() == 0:
            action("reason")

    runner.add("outcome", attempt)
    runner.run_pending()
    assert [result.outcome for result in runner.results.values()] == [outcome]
    version.set(1)
    runner.run_pending()
    assert [result.outcome for result in runner.results.values()] == ["PASS"]


def test_pytest_exit_propagates_even_from_an_xfail_marked_test(runner, capsys):
    value = HMR_CONTEXT.signal(0)

    @mark.xfail
    def stop():
        value.get()
        exit("stop watching")

    runner.add("earlier", lambda: fail("already failed"))
    runner.add("stop", lambda: run_test(stop, {}))
    with raises(exit.Exception, match="stop watching"):
        runner.run_pending()
    report = capsys.readouterr().out
    assert "earlier FAIL" in report
    assert "already failed" in report


def test_grouped_pytest_failure_is_recorded_and_recovers(runner):
    version = HMR_CONTEXT.signal(0)

    def attempt():
        if version.get() == 0:
            raise BaseExceptionGroup("failure", [fail.Exception("failed")])

    runner.add("grouped", lambda: run_test(attempt, {}))
    runner.run_pending()
    assert [result.outcome for result in runner.results.values()] == ["FAIL"]
    version.set(1)
    runner.run_pending()
    assert [result.outcome for result in runner.results.values()] == ["PASS"]


def test_grouped_exit_propagates_from_an_xfail_marked_test(runner):
    value = HMR_CONTEXT.signal(0)

    @mark.xfail
    def stop():
        value.get()
        raise ExceptionGroup("outer", [ExceptionGroup("inner", [exit.Exception("stop watching")])])

    runner.add("stop", lambda: run_test(stop, {}))
    with raises(BaseExceptionGroup) as error:
        runner.run_pending()
    assert error.value.subgroup(exit.Exception) is not None


def run_cli(script, cwd):
    packages = Path(__file__).resolve().parents[2] / "packages"
    env = {**environ, "PYTHONPATH": pathsep.join(str(packages / name) for name in ("hottest", "hmr")), "NO_COLOR": "1"}
    return run([executable, "-c", script], cwd=cwd, env=env, text=True, capture_output=True, timeout=15)


def test_cli_cleans_up_yield_fixtures_after_failure(tmp_path):
    (tmp_path / "test_example.py").write_text(
        dedent("""\
        from pathlib import Path
        from pytest import fixture

        @fixture
        def resource():
            file = Path("temporary")
            file.touch()
            yield file
            file.unlink()

        def test_body(resource):
            assert resource.exists()
            raise ValueError("body failed")
        """),
        encoding="utf-8",
    )
    result = run_cli("import watchfiles\nwatchfiles.watch = lambda *args, **kwargs: ()\nfrom hottest.__main__ import main\nmain()", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ValueError: body failed" in result.stdout
    assert not (tmp_path / "temporary").exists()


def test_discovered_yield_fixture_preserves_its_signature(tmp_path):
    (tmp_path / "test_example.py").write_text("from pytest import fixture\n@fixture\ndef resource(label, *, suffix='!'):\n    yield label + suffix\n", encoding="utf-8")
    result = run_cli(
        dedent("""\
        from inspect import signature
        from pathlib import Path
        from hottest import find_fixtures

        resource = find_fixtures(Path.cwd())["resource"]
        assert str(signature(resource)) == "(label, *, suffix='!')"
        with resource("hello", suffix="?") as value:
            assert value == "hello?"
        """),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@mark.parametrize(
    ("body_type", "cleanup_type", "outcome"),
    [(AssertionError, OSError, "FAIL"), (skip.Exception, skip.Exception, "SKIP"), (skip.Exception, OSError, "FAIL"), (AssertionError, skip.Exception, "FAIL")],
)
def test_yield_fixture_outcomes_are_retained_until_recovery(runner, capsys, body_type, cleanup_type, outcome):
    broken, other = HMR_CONTEXT.signal(True), HMR_CONTEXT.signal(0)
    events = []
    cleanup_error = cleanup_type("cleanup reason")

    @_yield_fixture
    def resource(name):
        yield name
        events.append(name)
        if broken.get():
            raise cleanup_error

    @mark.xfail(raises=OSError)
    def attempt(outer, inner):
        if broken.get():
            reason = f"body reason: {outer}, {inner}"
            raise body_type(reason)

    runner.add("broken", lambda: run_test(attempt, {name: partial(resource, name) for name in ("outer", "inner")}))
    runner.add("other", other.get)
    runner.run_pending()
    report = capsys.readouterr().out
    assert events == ["inner", "outer"]
    assert f"broken {outcome}" in report
    assert f"{body_type.__name__}: body reason" in report
    error = runner.results[runner.tests[0]].error
    assert error is not None
    assert "".join(error.format(chain=False)).count(f"{cleanup_type.__name__}: cleanup reason") == 2

    other.set(1)
    runner.run_pending()
    assert search(rf"^broken {outcome} .*\(cached\)$", capsys.readouterr().out, MULTILINE)
    assert events == ["inner", "outer"]

    broken.set(False)
    runner.run_pending()
    assert [result.outcome for result in runner.results.values()] == ["PASS", "PASS"]


@mark.parametrize("asynchronous", [False, True])
def test_yield_fixture_cleanup_has_no_active_body_exception(asynchronous):
    seen = []

    @_yield_fixture
    def resource():
        try:
            yield ValueError("body failed")
        finally:
            seen.append(exception())
            if exception() is not None:
                raise

    def body(resource):
        raise resource

    async def async_body(resource):
        body(resource)

    attempt = mark.xfail(raises=ValueError)(async_body if asynchronous else body)
    # Keep asyncio.run from replacing pytest's event loop.
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(run_test, attempt, {"resource": partial(resource)}).result() is None
    assert seen == [None]


@mark.parametrize("asynchronous", [False, True])
@mark.parametrize("suppress", [False, True])
def test_context_manager_keeps_the_active_body_exception(asynchronous, suppress):
    @dataclass(frozen=True)
    class BodyError(ValueError):
        reason: str

    error = BodyError("body failed")
    seen = []

    class Transaction:
        def __enter__(self):
            return error

        def __exit__(self, exc_type, exc, traceback):
            seen.append((exc_type, exc, exception(), exc.__traceback__ is traceback))
            return suppress

    def body(transaction):
        raise transaction

    async def async_body(transaction):
        body(transaction)

    with ThreadPoolExecutor(1) as pool:
        attempt = pool.submit(run_test, async_body if asynchronous else body, {"transaction": Transaction})
        if suppress:
            assert attempt.result() is None
        else:
            with raises(ValueError) as caught:
                attempt.result()
            assert caught.value is error
    assert seen == [(BodyError, error, error, True)]


@mark.parametrize("error", [exit.Exception("stop watching", returncode=7), KeyboardInterrupt()])
def test_yield_fixture_failure_does_not_cancel_an_exit(runner, capsys, error):
    cleanup_error = OSError("cleanup failed")
    calls = []

    @_yield_fixture
    def resource():
        yield error
        calls.append("cleanup")
        raise cleanup_error

    @mark.xfail(raises=OSError)
    def stop(resource):
        raise resource

    runner.add("earlier", lambda: fail("already failed"))
    runner.add("stop", lambda: run_test(stop, {"resource": resource}))
    runner.add("later", lambda: calls.append("later"))
    with raises(BaseExceptionGroup) as caught:
        runner.run_pending()
    assert caught.value.exceptions == (error, cleanup_error)
    assert calls == ["cleanup"]
    assert "earlier FAIL" in capsys.readouterr().out


def test_cli_collects_nested_tests_with_a_replaced_import_path(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_nested.py").write_text("def test_nested(): pass\n", encoding="utf-8")
    result = run_cli(
        dedent("""\
        import sys
        import watchfiles
        from hottest.__main__ import main

        sys.path = sys.path.copy()
        watchfiles.watch = lambda *args, **kwargs: ()
        main()
        """),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_nested.test_nested PASS" in result.stdout


def test_cli_file_change_runs_the_updated_function_between_reload_hooks(tmp_path):
    (tmp_path / "test_example.py").write_text(
        dedent("""\
        from builtins import events
        from functools import partial
        events.append("source")
        def test_value():
            events.append("test-old")
        def exercise(label):
            events.append(f"{label}-old")
        test_bound = partial(exercise, "partial")
        def verify(self):
            events.append("method-old")
        class TestCases:
            test_method = verify
            def verify(self):
                events.append("wrong-method")
        """),
        encoding="utf-8",
    )
    script = dedent("""\
        import builtins
        from json import dumps
        from pathlib import Path
        from runpy import run_module
        import watchfiles
        from watchfiles import Change
        from hottest._vendored_reactivity.hmr.hooks import pre_reload, post_reload

        builtins.events = events = []
        pre_reload(lambda: events.append("pre"))
        post_reload(lambda: events.append("post"))

        def watch(*args, **kwargs):
            events.clear()
            file = Path("test_example.py")
            file.write_text(file.read_text().replace("-old", "-new"))
            yield {(Change.modified, str(file.resolve()))}
            raise BaseExceptionGroup("interrupted", [KeyboardInterrupt()])

        watchfiles.watch = watch
        run_module("hottest", run_name="__main__")
        print(dumps(events))
        """)
    result = run_cli(script, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert loads(result.stdout.splitlines()[-1]) == ["pre", "source", "test-new", "partial-new", "method-new", "post"]


@mark.parametrize("changed_module", ["test_example", "dependency"])
def test_cli_failed_reload_preserves_a_queued_result_until_repair(tmp_path, changed_module):
    (tmp_path / "dependency.py").write_text("expected = 1\n", encoding="utf-8")
    (tmp_path / "test_example.py").write_text(
        dedent("""\
        from builtins import value
        from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
        @HMR_CONTEXT.derived
        def expected():
            from dependency import expected
            return expected
        def test_value():
            assert value.get() == expected()
        """),
        encoding="utf-8",
    )
    (tmp_path / "test_other.py").write_text(
        dedent("""\
        from builtins import other_calls, value
        def test_other():
            other_calls.append(value.get())
        """),
        encoding="utf-8",
    )
    result = run_cli(
        dedent("""\
        import builtins
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main
        from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
        from hottest._vendored_reactivity.hmr.hooks import post_reload

        builtins.other_calls = other_calls = []
        builtins.value = value = HMR_CONTEXT.signal(0)
        post_reload(lambda: value.set(1))

        def watch(*args, **kwargs):
            file = Path("CHANGED_MODULE.py")
            source = file.read_text()
            file.write_text("def test_value(")
            yield {(Change.modified, str(file.resolve()))}
            assert other_calls == [0, 1]
            file.write_text(source)
            yield {(Change.modified, str(file.resolve()))}

        watchfiles.watch = watch
        main()
        """).replace("CHANGED_MODULE", changed_module),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = findall(r"^test_example\.test_value (PASS|FAIL) \S+( \(cached\))?$", result.stdout, MULTILINE)
    assert [outcome + cached for outcome, cached in rows] == ["FAIL", "FAIL (cached)", "PASS"]


@mark.parametrize(
    ("before", "after", "expected"),
    [
        ("assert False", "from bridge import answer; assert answer == 1", ["FAIL", "FAIL (cached)", "FAIL (cached)", "PASS"]),
        ("from config import value; assert value == 1", "assert False", ["PASS", "PASS (cached)", "FAIL", "FAIL (cached)"]),
        ("assert False", "from pytest import raises; raises(BaseException, getattr, bridge, 'answer')", ["FAIL", "FAIL (cached)", "FAIL (cached)", "FAIL"]),
        (
            "assert False",
            dedent("""\
            from builtins import submit
            from contextvars import ContextVar
            user = ContextVar("user", default="default")
            user.set("caller")
            def read():
                from config import value
                assert user.get() == "worker"
                return value
            submit(user.set, "worker").result()
            assert submit(read).result() == 1
            assert user.get() == "caller"
            """),
            ["FAIL", "FAIL (cached)", "FAIL (cached)", "PASS"],
        ),
        (
            "assert False",
            dedent("""\
            from threading import Thread
            def read():
                try:
                    from config import value
                    return value
                except BaseException:
                    return None
            worker = Thread(target=read)
            start = worker.start
            start()
            worker.join()
            """),
            ["FAIL", "FAIL (cached)", "FAIL (cached)", "PASS"],
        ),
        (
            "assert False",
            dedent("""\
            from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
            with HMR_CONTEXT.untrack():
                from config import value
                assert value == 1
            """),
            ["FAIL", "FAIL (cached)", "FAIL (cached)", "PASS"],
        ),
    ],
)
def test_cli_edited_tests_check_their_current_source_dependencies(tmp_path, before, after, expected):
    before, after = (indent(body, "    ") for body in (before, after))
    (tmp_path / "config.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "bridge.py").write_text("from config import value\nanswer = value\n", encoding="utf-8")
    (tmp_path / "test_example.py").write_text(f"import bridge\ndef test_value():\n{before}\n", encoding="utf-8")
    result = run_cli(
        dedent("""\
        import builtins
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main

        def watch(*args, **kwargs):
            config = Path("config.py")
            source = config.read_text()
            config.write_text("value =")
            bridge = Path("bridge.py")
            bridge.write_text(bridge.read_text() + "# changed")
            yield {(Change.modified, str(file.resolve())) for file in (config, bridge)}
            test = Path("test_example.py")
            test.write_text(test.read_text().replace(BEFORE, AFTER))
            yield {(Change.modified, str(test.resolve()))}
            config.write_text(source)
            yield {(Change.modified, str(config.resolve()))}

        watchfiles.watch = watch
        with ThreadPoolExecutor(1) as pool:
            builtins.submit = pool.submit
            main()
        """)
        .replace("BEFORE", repr(before))
        .replace("AFTER", repr(after)),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = findall(r"^test_example\.test_value (PASS|FAIL) \S+( \(cached\))?$", result.stdout, MULTILINE)
    assert [outcome + cached for outcome, cached in rows] == expected


@mark.parametrize(
    ("body", "expected", "error"),
    [
        ("assert config.value == 1", ["PASS", "PASS (cached)", "FAIL", "PASS"], "ValueError: bad config"),
        ("raises(ValueError, getattr, config, 'value')", ["PASS", "PASS (cached)", "PASS", "FAIL"], "DID NOT RAISE"),
    ],
)
def test_cli_retries_a_lazy_load_error_after_equal_source_repair(tmp_path, body, expected, error):
    (tmp_path / "config.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_example.py").write_text("import config\nfrom pytest import raises\ndef test_value(): assert True\n", encoding="utf-8")
    result = run_cli(
        dedent("""\
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main

        def watch(*args, **kwargs):
            config = Path("config.py")
            source = config.read_text()
            config.write_text("raise ValueError('bad config')\\nvalue = 1\\n")
            yield {(Change.modified, str(config.resolve()))}
            test = Path("test_example.py")
            test.write_text(test.read_text().replace("assert True", BODY))
            yield {(Change.modified, str(test.resolve()))}
            config.write_text(source)
            yield {(Change.modified, str(config.resolve()))}

        watchfiles.watch = watch
        main()
        """).replace("BODY", repr(body)),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = findall(r"^test_example\.test_value (PASS|FAIL) \S+( \(cached\))?$", result.stdout, MULTILINE)
    assert [outcome + cached for outcome, cached in rows] == expected
    assert error in result.stdout


@mark.parametrize("old_attempt", [False, True])
def test_cli_background_reads_do_not_belong_to_a_running_test(tmp_path, old_attempt):
    (tmp_path / "config.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_example.py").write_text(
        dedent("""\
        import config
        from builtins import begin, done, launch, version
        def test_value():
            if version.get():
                begin.set()
                assert done.wait(2)
            elif OLD_ATTEMPT:
                launch()
        """).replace("OLD_ATTEMPT", str(old_attempt)),
        encoding="utf-8",
    )
    result = run_cli(
        dedent("""\
        import builtins
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from threading import Event, Thread
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main
        from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
        from hottest._vendored_reactivity.hmr.hooks import post_reload

        builtins.begin = begin = Event()
        builtins.done = done = Event()
        builtins.version = version = HMR_CONTEXT.signal(0)
        values = []
        def read():
            if not begin.wait(4):
                return
            try:
                from config import value
                values.append(value)
            finally:
                done.set()

        post_reload(lambda: version.set(1))
        def watch(*args, **kwargs):
            config = Path("config.py")
            config.write_text("value =")
            yield {(Change.modified, str(config.resolve()))}

        watchfiles.watch = watch
        with ThreadPoolExecutor(1) as pool:
            builtins.launch = lambda: pool.submit(read)
            if not OLD_ATTEMPT:
                worker = Thread(target=read)
                worker.start()
            main()
            if not OLD_ATTEMPT:
                worker.join(4)
        assert values == [1]
        """).replace("OLD_ATTEMPT", str(old_attempt)),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = findall(r"^test_example\.test_value (PASS|FAIL) \S+( \(cached\))?$", result.stdout, MULTILINE)
    assert [outcome + cached for outcome, cached in rows] == ["PASS", "PASS"]


@mark.parametrize(("asynchronous", "fallback", "runtime_error"), [(False, False, False), (True, False, False), (True, True, False), (False, False, True), (True, False, True)])
def test_cli_first_derived_read_retries_after_source_repair(tmp_path, asynchronous, fallback, runtime_error):
    (tmp_path / "config.py").write_text("value = 0\n", encoding="utf-8")
    prefix, await_ = ("async ", "await ") if asynchronous else ("", "")
    body = "    try:\n        return config.value\n    except BaseException:\n        return 1" if fallback else "    return config.value"
    (tmp_path / "test_example.py").write_text(
        "import config\n"
        "from builtins import gate\n"
        "from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\n"
        f"@HMR_CONTEXT.{'async_' if asynchronous else ''}derived\n"
        f"{prefix}def computed():\n{body}\n"
        f"{prefix}def test_value(): assert gate.get() and {await_}computed()\n",
        encoding="utf-8",
    )
    result = run_cli(
        dedent("""\
        import builtins
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main
        from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
        from hottest._vendored_reactivity.hmr.hooks import post_reload

        builtins.gate = gate = HMR_CONTEXT.signal(False)
        post_reload(lambda: gate.set(True))
        def watch(*args, **kwargs):
            config = Path("config.py")
            source = config.read_text()
            config.write_text(SOURCE_ERROR)
            yield {(Change.modified, str(config.resolve()))}
            config.write_text(source)
            yield {(Change.modified, str(config.resolve()))}

        watchfiles.watch = watch
        main()
        """).replace("SOURCE_ERROR", repr("raise ValueError('bad config')\nvalue = 0\n" if runtime_error else "value =")),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = findall(r"^test_example\.test_value (PASS|FAIL) \S+( \(cached\))?$", result.stdout, MULTILINE)
    assert [outcome + cached for outcome, cached in rows] == ["FAIL", "FAIL" if runtime_error else "FAIL (cached)", "FAIL"]


def test_cli_expected_derived_errors_do_not_validate_restored_dependencies(tmp_path):
    (tmp_path / "config.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_example.py").write_text(
        dedent("""\
        import config
        from builtins import fail_compute, trigger
        from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
        from pytest import raises
        @HMR_CONTEXT.derived
        def computed():
            if fail_compute[0]:
                raise ValueError("expected")
            return config.value
        def test_value():
            if trigger.get() == 0:
                assert computed() == 1
            else:
                computed.invalidate()
                with raises(ValueError, match="expected"):
                    computed()
        """),
        encoding="utf-8",
    )
    result = run_cli(
        dedent("""\
        import builtins
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main
        from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT
        from hottest._vendored_reactivity.hmr.hooks import post_reload

        builtins.trigger = trigger = HMR_CONTEXT.signal(0)
        builtins.fail_compute = fail_compute = [False]
        @post_reload
        def prepare():
            fail_compute[0] = True
            trigger.set(1)

        def watch(*args, **kwargs):
            file = Path("config.py")
            file.write_text("value =")
            yield {(Change.modified, str(file.resolve()))}

        watchfiles.watch = watch
        main()
        """),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = findall(r"^test_example\.test_value (PASS|FAIL) \S+( \(cached\))?$", result.stdout, MULTILINE)
    assert [outcome + cached for outcome, cached in rows] == ["PASS", "PASS"]


@mark.parametrize("mixed", [False, True])
def test_grouped_source_retry_keeps_the_result_and_pending_attempt(runner, capsys, mixed):
    version = HMR_CONTEXT.signal(0)
    ready = False

    def attempt():
        if version.get() == 0:
            fail("original failure")
        if not ready:
            errors = [ModuleNotReady(), ValueError("new failure")] if mixed else [ModuleNotReady()]
            raise BaseExceptionGroup("source", errors)

    runner.add("grouped", attempt)
    runner.run_pending()
    capsys.readouterr()
    version.set(1)
    runner.run_pending()
    report = capsys.readouterr().out
    assert findall(r"^grouped FAIL \S+( \(cached\))?$", report, MULTILINE) == ["" if mixed else " (cached)"]
    if mixed:
        assert "ValueError: new failure" in report
    ready = True
    runner.run_pending()
    assert [result.outcome for result in runner.results.values()] == ["PASS"]
