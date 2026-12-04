from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from os import environ, pathsep
from pathlib import Path
from re import MULTILINE, findall
from sqlite3 import connect
from subprocess import run
from sys import executable
from textwrap import dedent, indent

from hottest import run_test
from hottest.run import _run_test
from pytest import exit, fail, mark, raises, skip, xfail
from test_hottest_runner import run_cli


@mark.parametrize("asynchronous", [False, True])
@mark.parametrize(
    ("value", "marker", "expected"),
    [
        (object(), None, "return"),
        (object(), mark.xfail(strict=True), "return"),
        (ValueError("expected"), mark.xfail(raises=ValueError), "none"),
        (ValueError("unexpected"), mark.xfail(raises=TypeError), "raise"),
        (ValueError("ordinary"), None, "raise"),
        (fail.Exception("failure"), mark.xfail(), "raise"),
        (xfail.Exception("explicit"), mark.xfail(), "raise"),
        (skip.Exception("skip"), mark.xfail(), "raise"),
        (exit.Exception("stop"), mark.xfail(), "raise"),
    ],
)
def test_run_test_preserves_public_returns_and_exceptions(asynchronous, value, marker, expected):
    def body():
        if isinstance(value, BaseException):
            raise value
        return value

    async def coroutine():
        return body()

    func = coroutine if asynchronous else body
    if marker is not None:
        marker(func)

    def call():
        if asynchronous:
            # Keep asyncio.run from replacing pytest-asyncio's main-thread loop.
            with ThreadPoolExecutor(1) as pool:
                return pool.submit(run_test, func, {}).result()
        return run_test(func, {})

    if expected == "raise":
        with raises(type(value)) as error:
            call()
        assert error.value is value
    else:
        assert call() is (None if expected == "none" else value)


@mark.parametrize("execute", [run_test, _run_test])
@mark.parametrize(
    ("error", "suppress_error"),
    [(ValueError("body failure"), False), (ValueError("body failure"), True), (ExceptionGroup("body failure", [ValueError("handled"), TypeError("unhandled")]), True)],
)
def test_returned_context_manager_preserves_rollback_and_suppression(execute, error, suppress_error):
    connection = connect(":memory:")
    try:
        connection.execute("CREATE TABLE sample (value)")

        def body(_guard, connection):
            connection.execute("INSERT INTO sample VALUES (1)")
            raise error

        expected = error if not suppress_error else error.subgroup(TypeError) if isinstance(error, ExceptionGroup) else None
        with raises(type(expected), match="body failure") if expected is not None else nullcontext() as caught:
            execute(body, {"_guard": lambda: suppress(ValueError) if suppress_error else nullcontext(), "connection": lambda: connection})
        if isinstance(expected, ExceptionGroup):
            assert caught is not None and isinstance(caught.value, ExceptionGroup)
            assert caught.value.exceptions == expected.exceptions
        assert connection.execute("SELECT COUNT(*) FROM sample").fetchone() == (0,)
    finally:
        connection.close()


def test_cli_matches_pytest_and_retains_marked_outcomes(tmp_path):
    suite = tmp_path / "tests"
    suite.mkdir()
    cases = [
        ("passed", "", "from other import value\nassert value >= 0"),
        ("matched", "@mark.xfail(\"broken_backend and config.getoption('backend') == 'mock'\", raises=ValueError, reason='expected')", "if broken: raise ValueError('expected')"),
        ("unexpected_pass", "@mark.xfail", "pass"),
        ("wrong_exception", "@mark.xfail(raises=ValueError)", "raise TypeError('unexpected')"),
        ("ordinary_failure", "", "assert False, 'ordinary failure'"),
        ("strict", "@mark.xfail(strict=True, reason='must fail')", "pass"),
        ("disabled", "@mark.xfail(False, reason='disabled')", "assert False"),
        ("not_run", "@mark.xfail(run=False)", "raise KeyboardInterrupt('must not run')"),
        ("pytest_failure", "@mark.xfail(raises=None)", "fail('expected')"),
        ("explicit", "@mark.xfail(raises=ValueError)", "xfail('explicit')"),
        ("tuple", "@mark.xfail(raises=(ValueError, TypeError))", "raise TypeError('expected')"),
        ("string_condition", "@mark.xfail('sys.version_info >= (3, 12) and not function_override')", "assert False"),
        ("missing_reason", "@mark.xfail(True)", "assert False"),
        ("matcher", "@mark.xfail(raises=RaisesExc(ValueError, match='expected'))", "raise ValueError('expected')"),
        ("group", "@mark.xfail(raises=RaisesGroup(ValueError))", "raise ExceptionGroup('group', [ValueError()])"),
        ("grouped_fail", "@mark.xfail", "raise BaseExceptionGroup('group', [fail.Exception('expected')])"),
    ]
    source = "from pytest import RaisesExc, RaisesGroup, fail, mark, xfail\nfunction_override = False\n"
    source += "\n\n".join(f"{decorator}\ndef test_{name}({'broken' if name == 'matched' else ''}):\n{indent(body, '    ')}" for name, decorator, body in cases)
    (suite / "test_sample.py").write_text(source, encoding="utf-8")
    child = suite / "test_child" / "test_deep"
    child.mkdir(parents=True)
    for directory in (child.parent, child):
        (directory / "conftest.py").write_text("def pytest_markeval_namespace(): return {'broken_backend': False}\n", encoding="utf-8")
    (child / "test_marks.py").write_text(
        dedent("""\
        from pytest import mark
        pytestmark = mark.xfail(run=False)
        def test_module(): raise KeyboardInterrupt('must not run')
        @mark.xfail(strict=True, reason='class')
        class TestMarks:
            def test_class(self): pass
            @mark.xfail('not broken_backend', strict=False)
            def test_method(self): pass
        """),
        encoding="utf-8",
    )
    examples = suite / "examples"
    examples.mkdir()
    (examples / "conftest.py").write_text("pytest_plugins = []\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --backend=mock\nnorecursedirs = examples\n", encoding="utf-8")
    (suite / "state.py").write_text("from pytest import StashKey\nready = StashKey[bool]()\nconfigured = set()\n", encoding="utf-8")
    (suite / "conftest.py").write_text(
        "from pytest import fixture\nfrom state import configured, ready\n"
        "def pytest_addoption(parser): parser.addoption('--backend')\n"
        "def pytest_configure(config):\n    configured.add(__name__)\n    config.stash[ready] = True\n"
        "def pytest_markeval_namespace(config): return {'broken_backend': config.stash[ready], 'function_override': True}\n"
        "enabled = True\n@fixture\ndef broken():\n    from tests.conftest import enabled\n    assert __name__ in configured\n    return enabled\n",
        encoding="utf-8",
    )
    (suite / "other.py").write_text("value = 0\n", encoding="utf-8")
    packages = Path(__file__).resolve().parents[2] / "packages"
    env = {**environ, "PYTHONPATH": pathsep.join(map(str, (packages / "hottest", packages / "hmr", suite))), "NO_COLOR": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    reference = run([executable, "-m", "pytest", "-q", "-rA", "--color=no", "--import-mode=importlib"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert reference.returncode == 1, reference.stdout + reference.stderr
    reference_outcomes = {
        name.replace("::", "."): {"PASSED": "PASS", "FAILED": "FAIL", "ERROR": "FAIL"}.get(outcome, outcome)
        for outcome, name in findall(r"^(PASSED|FAILED|ERROR|XFAIL|XPASS) (?:\w+/)*test_\w+\.py::((?:\w+::)?test_\w+)", reference.stdout, MULTILINE)
    }
    script = dedent("""\
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main

        def watch(*args, **kwargs):
            conftest = Path("tests/conftest.py").read_text().replace("enabled = True", "enabled = False")
            for filename, source in (("other.py", "value = 1\\n"), ("conftest.py", conftest), ("conftest.py", conftest.replace("'broken_backend': config.stash[ready]", "'broken_backend': False"))):
                file = Path("tests", filename).resolve()
                file.write_text(source, encoding="utf-8")
                yield {(Change.modified, str(file))}

        watchfiles.watch = watch
        main()
        """)
    result = run([executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    frames = result.stdout.split("Last completed test results:")[1:]
    outcomes = [dict(findall(r"^(?:test_\w+\.)+([\w.]+) (PASS|FAIL|XFAIL|XPASS) ", frame, MULTILINE)) for frame in frames]
    assert outcomes == [reference_outcomes, reference_outcomes, reference_outcomes | {"test_matched": "XPASS"}, reference_outcomes | {"test_matched": "PASS"}]
    cached = [set(findall(r"^(?:test_\w+\.)+([\w.]+) \w+ .* \(cached\)$", frame, MULTILINE)) for frame in frames]
    namespace_consumers = {"test_matched", "test_string_condition", "TestMarks.test_method"}
    assert cached == [set(), reference_outcomes.keys() - {"test_passed"}, reference_outcomes.keys() - namespace_consumers, reference_outcomes.keys() - namespace_consumers]
    for frame, passed, xfailed, xpassed in zip(frames, (1, 1, 1, 2), (10, 10, 9, 9), (2, 2, 3, 2), strict=True):
        assert f"{passed} passed, 6 failed, {xfailed} xfailed, {xpassed} xpassed;" in frame


@mark.parametrize(
    ("setup", "body", "teardown", "marker", "expected", "detail"),
    [
        ("pass", "raise TypeError('body failure')", "fail('teardown failure')", "raises=fail.Exception", "FAIL", "TypeError: body failure"),
        ("pass", "raise ValueError('body failure')", "raise ValueError('teardown failure')", "raises=ValueError", "XFAIL", ""),
        ("pass", "pass", "raise ValueError('teardown failure')", "raises=ValueError, strict=True, reason='must fail'", "FAIL", "[XPASS(strict)] must fail"),
        ("pass", "pass", ("fail('expected')", "raise TypeError('unexpected')"), "raises=fail.Exception", "FAIL", "TypeError: unexpected"),
        ("pass", "pass", ("raise ValueError('first')", "raise ValueError('second')"), "raises=ValueError", "FAIL", "ExceptionGroup"),
        ("pass", "pass", ("raise ValueError('first')", "raise ValueError('second')"), "raises=RaisesGroup(ValueError, ValueError)", "XFAIL", ""),
        (
            "pass",
            "pass",
            ("raise ValueError('first')", "raise TypeError('second')"),
            "raises=RaisesGroup(ValueError, TypeError, check=lambda group: isinstance(group.exceptions[0], ValueError))",
            "XFAIL",
            "",
        ),
        ("pass", "pass", ("raise shared", "raise shared"), "raises=ValueError", "FAIL", "ExceptionGroup"),
        ("pass", "pass", ("raise shared", "raise shared"), "raises=RaisesGroup(ValueError, ValueError)", "XFAIL", ""),
        ("enabled.append(True)", "raise KeyboardInterrupt('must not run')", "pass", "'bool(enabled)', run=False", "XFAIL", "[NOTRUN]"),
        ("pass", "enabled.append(True); raise ValueError('expected')", "pass", "'bool(enabled)', run=False", "XFAIL", ""),
        ("pass", "enabled.append(True)", "pass", "'bool(enabled)', strict=True", "FAIL", "[XPASS(strict)]"),
        ("pass", "pass", "enabled.append(True); raise ValueError('teardown failure')", "'bool(enabled)'", "FAIL", "ValueError: teardown failure"),
    ],
)
def test_cli_teardown_preserves_call_outcome(tmp_path, setup, body, teardown, marker, expected, detail):
    teardowns = (teardown,) if isinstance(teardown, str) else teardown
    source = "from pytest import RaisesGroup, fail, fixture, mark\nenabled = []\nshared = ValueError('shared')\n"
    for index, cleanup in enumerate(teardowns):
        source += f"@fixture\ndef cleanup{index}():\n    {setup}\n    try:\n        yield\n    finally:\n        {cleanup}\n"
    (tmp_path / "test_phases.py").write_text(
        source + f"@mark.xfail({marker})\ndef test_call({', '.join(f'cleanup{i}' for i in range(len(teardowns)))}):\n    {body}\n",
        encoding="utf-8",
    )
    reference = run(
        [executable, "-m", "pytest", "-q", "-rA", "--color=no", "test_phases.py"],
        cwd=tmp_path,
        env={**environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert reference.returncode == (1 if expected == "FAIL" else 0), reference.stdout + reference.stderr
    phases = findall(r"^(FAILED|ERROR|XFAIL) test_phases\.py::test_call", reference.stdout, MULTILINE)
    assert ("FAIL" if {"FAILED", "ERROR"}.intersection(phases) else "XFAIL" if phases else "PASS") == expected
    result = run_cli("import watchfiles\nfrom hottest.__main__ import main\nwatchfiles.watch = lambda *args, **kwargs: ()\nmain()", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert findall(r"^test_phases\.test_call (FAIL|XFAIL) ", result.stdout, MULTILINE) == [expected]
    if detail:
        assert detail in result.stdout


@mark.parametrize(
    ("filename", "settings"),
    [
        ("pytest.ini", "[pytest]\nxfail_strict = true\n"),
        ("pytest.ini", "[pytest]\nstrict_xfail = true\n"),
        ("pytest.ini", "[pytest]\nstrict = true\n"),
        ("pytest.ini", "[pytest]\nstrict = true\nstrict_xfail = false\n"),
        ("pyproject.toml", "[tool.pytest]\nstrict_xfail = true\n"),
        ("pytest.ini", "[pytest]\nrequired_plugins = pytest-asyncio\n"),
        ("pytest.ini", "[pytest]\naddopts = --runxfail\n"),
    ],
)
def test_cli_uses_pytest_xfail_config(tmp_path, monkeypatch, filename, settings):
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    (tmp_path / filename).write_text(settings, encoding="utf-8")
    (tmp_path / "test_config.py").write_text(
        dedent("""\
        from pytest import mark, xfail
        @mark.xfail
        def test_default(): pass
        @mark.xfail(strict=None)
        def test_none(): pass
        @mark.xfail(strict=False)
        def test_optout(): pass
        @mark.xfail(strict=True)
        def test_strict(): pass
        @mark.xfail("config.getini('xfail_strict') is not None and not config.getoption('--runxfail')")
        def test_condition(): assert False
        @mark.xfail("config.getoption('verbose') < 5 and config.getini('python_files')")
        def test_builtin_options(): assert False
        @mark.xfail(run=False)
        def test_not_run(): assert False
        def test_explicit():
            xfail("ignored with runxfail")
            assert False, "after xfail"
        def test_direct(): raise xfail.Exception("direct")
        """),
        encoding="utf-8",
    )
    reference = run_cli("from pytest import main\nraise SystemExit(main(['-q', '-rA', '--color=no']))", tmp_path)
    assert reference.returncode == 1, reference.stdout + reference.stderr
    expected = {name: {"PASSED": "PASS", "FAILED": "FAIL"}.get(outcome, outcome) for outcome, name in findall(r"^(PASSED|FAILED|XFAIL|XPASS) test_config\.py::(test_\w+)", reference.stdout, MULTILINE)}
    result = run_cli(
        "import watchfiles\nfrom pytest import xfail\nfrom hottest.__main__ import main\nwatchfiles.watch = lambda *args, **kwargs: ()\nmain()\nfrom pytest import xfail as restored\nassert restored is xfail",
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(findall(r"^test_config\.(test_\w+) (PASS|FAIL|XFAIL|XPASS) ", result.stdout, MULTILINE)) == expected
