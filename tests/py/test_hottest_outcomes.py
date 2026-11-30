from asyncio import CancelledError
from pathlib import Path

import pytest
from test_hottest import run_hottest


def test_hottest_recovers_from_pytest_fail_after_an_edit(tmp_path: Path):
    source = "import pytest\ndef test_value():\n    print('BODY value')\n"
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        {"test_value.py": source},
        changes=(
            {"test_value.py": source + "    pytest.fail('edited')\n"},
            {"test_value.py": source},
        ),
    )
    assert "test_value.test_value PASS" in initial
    assert "test_value.test_value FAIL" in failed
    assert "Failed: edited" in failed
    assert 'File "' in failed and "test_value.py" in failed
    assert "test_value.test_value PASS" in recovered
    assert "FAIL" not in recovered
    for output in initial, failed, recovered:
        assert output.count("BODY value\n") == 1


def test_hottest_initial_pytest_failure_does_not_abort_other_tests(tmp_path: Path):
    initial, _ = run_hottest(
        tmp_path,
        {
            "test_outcomes.py": """
                import pytest

                def test_failure():
                    pytest.fail("initial")

                def test_success():
                    print("BODY success")
                """,
        },
    )
    assert "test_outcomes.test_failure FAIL" in initial
    assert "test_outcomes.test_success PASS" in initial
    assert initial.count("BODY success\n") == 1
    assert "1 passed, 1 failed" in initial


def test_hottest_reports_explicit_skip_and_xfail_and_recovers(tmp_path: Path):
    source = "import pytest\ndef test_skip(): pytest.skip('skip reason')\ndef test_xfail(): pytest.xfail('xfail reason')\n"
    initial, recovered, _ = run_hottest(
        tmp_path,
        {"test_outcomes.py": source},
        changes=({"test_outcomes.py": "def test_skip(): pass\ndef test_xfail(): pass\n"},),
    )
    assert "test_outcomes.test_skip SKIP" in initial
    assert "test_outcomes.test_xfail XFAIL" in initial
    assert "skip reason" in initial
    assert "xfail reason" in initial
    assert "0 passed, 0 failed, 1 skipped, 1 xfailed" in initial
    assert "test_outcomes.test_skip PASS" in recovered
    assert "test_outcomes.test_xfail PASS" in recovered
    assert "2 passed, 0 failed" in recovered


@pytest.mark.parametrize("exception", [KeyboardInterrupt(), SystemExit(7), CancelledError(), pytest.exit.Exception("stop", returncode=8)])
def test_hottest_propagates_abort_exceptions(exception: BaseException, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "packages" / "hottest"))
    from hottest import run_test
    from hottest.runner import TestRunner

    @pytest.mark.xfail
    def abort():
        raise exception

    runner = TestRunner()
    runner.add("abort", lambda: run_test(abort, {}))
    calls = []
    runner.add("later", lambda: calls.append("later"))
    try:
        with pytest.raises(type(exception)) as caught:
            runner.run_pending()
        assert caught.value is exception
        assert not calls
        assert not runner.running
        assert not runner.results
    finally:
        runner.dispose()
