from concurrent.futures import ThreadPoolExecutor
from os import environ, pathsep
from pathlib import Path
from re import MULTILINE, findall
from subprocess import run
from sys import executable
from textwrap import dedent, indent

from hottest import run_test
from pytest import exit, fail, mark, raises, skip, xfail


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


def test_cli_matches_pytest_and_retains_marked_outcomes(tmp_path):
    cases = [
        ("passed", "", "from other import value\nassert value >= 0"),
        ("matched", "@mark.xfail(raises=ValueError, reason='expected')", "from config import broken\nif broken: raise ValueError('expected')"),
        ("unexpected_pass", "@mark.xfail", "pass"),
        ("wrong_exception", "@mark.xfail(raises=ValueError)", "raise TypeError('unexpected')"),
        ("ordinary_failure", "", "assert False, 'ordinary failure'"),
        ("strict", "@mark.xfail(strict=True, reason='must fail')", "pass"),
        ("disabled", "@mark.xfail(False, reason='disabled')", "assert False"),
        ("not_run", "@mark.xfail(run=False)", "raise KeyboardInterrupt('must not run')"),
        ("pytest_failure", "@mark.xfail(raises=None)", "fail('expected')"),
        ("explicit", "@mark.xfail(raises=ValueError)", "xfail('explicit')"),
        ("tuple", "@mark.xfail(raises=(ValueError, TypeError))", "raise TypeError('expected')"),
        ("string_condition", "@mark.xfail('sys.version_info >= (3, 12)')", "assert False"),
    ]
    source = "from pytest import fail, mark, xfail\n"
    source += "\n\n".join(f"{decorator}\ndef test_{name}():\n{indent(body, '    ')}" for name, decorator, body in cases)
    (tmp_path / "test_sample.py").write_text(source, encoding="utf-8")
    (tmp_path / "config.py").write_text("broken = True\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("value = 0\n", encoding="utf-8")
    packages = Path(__file__).resolve().parents[2] / "packages"
    env = {**environ, "PYTHONPATH": pathsep.join(str(packages / name) for name in ("hottest", "hmr")), "NO_COLOR": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    reference = run([executable, "-m", "pytest", "-q", "-rA", "--color=no", "test_sample.py"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert reference.returncode == 1, reference.stdout + reference.stderr
    reference_outcomes = {
        name: {"PASSED": "PASS", "FAILED": "FAIL"}.get(outcome, outcome) for outcome, name in findall(r"^(PASSED|FAILED|XFAIL|XPASS) test_sample\.py::(test_\w+)", reference.stdout, MULTILINE)
    }
    script = dedent("""\
        from pathlib import Path
        import watchfiles
        from watchfiles import Change
        from hottest.__main__ import main

        def watch(*args, **kwargs):
            for filename, source in (("other.py", "value = 1\\n"), ("config.py", "broken = False\\n")):
                file = Path(filename).resolve()
                file.write_text(source, encoding="utf-8")
                yield {(Change.modified, str(file))}

        watchfiles.watch = watch
        main()
        """)
    result = run([executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    frames = result.stdout.split("Last completed test results:")[1:]
    outcomes = [dict(findall(r"^test_sample\.(test_\w+) (PASS|FAIL|XFAIL|XPASS) ", frame, MULTILINE)) for frame in frames]
    assert outcomes == [reference_outcomes, reference_outcomes, reference_outcomes | {"test_matched": "XPASS"}]
    cached = [set(findall(r"^test_sample\.(test_\w+) \w+ .* \(cached\)$", frame, MULTILINE)) for frame in frames]
    assert cached == [set(), reference_outcomes.keys() - {"test_passed"}, reference_outcomes.keys() - {"test_matched"}]
    for frame, xfailed, xpassed in zip(frames, (6, 6, 5), (1, 1, 2), strict=True):
        assert f"1 passed, 4 failed, {xfailed} xfailed, {xpassed} xpassed;" in frame
