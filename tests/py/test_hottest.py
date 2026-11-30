import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

_CYCLE_END = "--- hottest cycle finished ---\n"


def run_hottest(tmp_path: Path, files: dict[str, str], changes: tuple[dict[str, str | None], ...] = (), after: str = "", *, setup: str = ""):
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source), encoding="utf-8")

    # Drive the real CLI through its watcher without filesystem timing races.
    # A None source delivers an event for an edit already made by a test.
    script = (
        dedent(f"""
        import runpy
        from pathlib import Path

        import watchfiles

        def watch(*args, **kwargs):
            print({_CYCLE_END!r}, end="", flush=True)
            for changes in {changes!r}:
                for name, source in changes.items():
                    if source is not None:
                        Path(name).write_text(source, encoding="utf-8")
                yield {{(watchfiles.Change.modified, str(Path(name).resolve())) for name in changes}}
                print({_CYCLE_END!r}, end="", flush=True)

        watchfiles.watch = watch
        """)
        + dedent(setup)
        + '\nrunpy.run_module("hottest", run_name="__main__")\n'
        + dedent(after)
    )
    package = str(Path(__file__).resolve().parents[2] / "packages" / "hottest")
    env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, (package, os.environ.get("PYTHONPATH")))), "NO_COLOR": "1"}
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not result.stderr, result.stdout + result.stderr
    return result.stdout.replace("\033c", "").split(_CYCLE_END)


def test_hottest_does_not_reenter_mutating_test(tmp_path: Path):
    initial, final = run_hottest(
        tmp_path,
        {
            "state.py": "counter = 0\n",
            "test_counter.py": """
                import state

                def test_increment():
                    print("BODY increment")
                    old = state.counter
                    state.counter = old + 1
                    assert state.counter == old + 1
                """,
        },
        after="import state\nassert state.counter == 1\n",
    )
    assert initial.count("BODY increment") == 1
    assert "test_counter.test_increment PASS" in initial
    assert "FAIL" not in initial
    assert not final


def test_hottest_monkeypatch_setup_and_teardown_do_not_schedule_tests(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": "flag = False\n",
            "test_patch.py": """
                import state

                def test_observe():
                    print("BODY observe")
                    assert state.flag is False

                def test_patch(monkeypatch):
                    print("BODY patch")
                    monkeypatch.setattr(state, "flag", True)
                    assert state.flag is True
                """,
        },
        changes=({"unrelated.txt": "changed"},),
        after="import state\nassert state.flag is False\n",
    )
    assert initial.count("BODY observe") == 1
    assert initial.count("BODY patch") == 1
    assert "test_patch.test_observe PASS" in initial
    assert "test_patch.test_patch PASS" in initial
    assert "FAIL" not in initial
    assert "BODY" not in updated


def test_hottest_preserves_application_effects(tmp_path: Path):
    initial, _ = run_hottest(
        tmp_path,
        {
            "state.py": "counter = 0\n",
            "test_effect.py": """
                import state
                from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT

                def test_effect():
                    print("BODY effect")
                    observed = []
                    with HMR_CONTEXT.effect(lambda: observed.append(state.counter)):
                        state.counter += 1
                        assert observed == [0, 1]
                """,
        },
        after="import state\nassert state.counter == 1\n",
    )
    assert initial.count("BODY effect") == 1
    assert "test_effect.test_effect PASS" in initial
    assert "FAIL" not in initial


def test_hottest_tracks_selective_and_conditional_dependencies(tmp_path: Path):
    cycles = run_hottest(
        tmp_path,
        {
            "state.py": "a = 1\nb = 10\nleft = True\n",
            "test_values.py": """
                import state

                def test_left():
                    print("BODY left", state.a)

                def test_right():
                    print("BODY right", state.b)

                def test_dynamic():
                    print("BODY dynamic", state.a if state.left else state.b)
                """,
        },
        changes=(
            {"state.py": "a = 2\nb = 10\nleft = True\n"},
            {"state.py": "a = 2\nb = 20\nleft = True\n"},
            {"state.py": "a = 2\nb = 20\nleft = False\n"},
            {"state.py": "a = 3\nb = 20\nleft = False\n"},
            {"state.py": "a = 3\nb = 30\nleft = False\n"},
        ),
    )
    expected = [
        ["BODY left 1", "BODY right 10", "BODY dynamic 1"],
        ["BODY left 2", "BODY dynamic 2"],
        ["BODY right 20"],
        ["BODY dynamic 20"],
        ["BODY left 3"],
        ["BODY right 30", "BODY dynamic 30"],
    ]
    assert len(cycles) == len(expected) + 1
    for output, bodies in zip(cycles, expected, strict=False):
        # The old CLI printed a test name before its body; retain only the marker.
        actual = [line[line.index("BODY ") :] for line in output.splitlines() if "BODY " in line]
        assert actual == bodies, output
        assert "FAIL" not in output


def test_hottest_retains_unaffected_failures(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "failing.py": "value = 0\n",
            "passing.py": "value = 1\n",
            "test_values.py": """
                import failing
                import passing

                def test_failure():
                    print("BODY failure")
                    assert failing.value == 1

                def test_success():
                    print("BODY success")
                    assert passing.value > 0
                """,
        },
        changes=({"passing.py": "value = 2\n"},),
    )
    assert initial.count("BODY failure") == 1
    assert initial.count("BODY success") == 1
    assert "BODY failure" not in updated
    assert updated.count("BODY success") == 1
    failure_line = next(line for line in updated.splitlines() if line.startswith("test_values.test_failure FAIL"))
    assert failure_line.endswith(" (cached)")
    assert "assert failing.value == 1" in updated
    assert "test_values.test_success PASS" in updated


def test_hottest_coalesces_a_batch_of_source_changes(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "left.py": "value = 1\n",
            "right.py": "value = 10\n",
            "test_pair.py": """
                import left
                import right

                def test_pair():
                    print("BODY pair", left.value, right.value)
                """,
        },
        changes=({"left.py": "value = 2\n", "right.py": "value = 20\n"},),
    )
    assert initial.count("BODY pair") == 1
    assert "BODY pair 1 10" in initial
    assert updated.count("BODY pair") == 1
    assert "BODY pair 2 20" in updated


def test_hottest_preserves_dependencies_when_test_fails_early(tmp_path: Path):
    initial, failed, retried, _ = run_hottest(
        tmp_path,
        {
            "state.py": "fail = False\n",
            "dependency.py": "value = 1\n",
            "test_failure.py": """
                import dependency
                import state

                def test_failure():
                    print("BODY attempt")
                    assert not state.fail
                    assert dependency.value == 1
                """,
        },
        changes=({"state.py": "fail = True\n"}, {"dependency.py": "value = 2\n"}),
    )
    assert initial.count("BODY attempt") == 1
    assert "test_failure.test_failure PASS" in initial
    for output in failed, retried:
        assert output.count("BODY attempt") == 1
        assert "test_failure.test_failure FAIL" in output


def test_hottest_handles_next_file_event_after_test_execution(tmp_path: Path):
    initial, edited, queued, _ = run_hottest(
        tmp_path,
        {
            "state.py": "value = 1\n",
            "test_edit.py": """
                from pathlib import Path
                import state

                def test_edit():
                    print("BODY value", state.value)
                    if state.value == 2:
                        Path("state.py").write_text("value = 3\\n", encoding="utf-8")
                """,
        },
        changes=({"state.py": "value = 2\n"}, {"state.py": None}),
    )
    for output, value in zip((initial, edited, queued), (1, 2, 3), strict=True):
        assert output.count("BODY value") == 1
        assert f"BODY value {value}" in output
        assert "FAIL" not in output


def test_hottest_settles_dormant_import_side_effects_before_tests(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "upstream.py": "value = 1\n",
            "state.py": "observed = 0\n",
            "dormant.py": "from upstream import value\nimport state\nstate.observed = value\n",
            "test_observer.py": """
                import dormant
                import state

                def test_observer():
                    print("BODY observer", state.observed)
                    assert state.observed > 0
                """,
        },
        changes=({"upstream.py": "value = 2\n"},),
    )
    assert initial.count("BODY observer") == 1
    assert "BODY observer 1" in initial
    assert updated.count("BODY observer") == 1
    assert "BODY observer 2" in updated
    assert "test_observer.test_observer PASS" in updated
    assert "FAIL" not in updated


def test_hottest_keeps_dormant_modules_lazy_during_async_runtime_writes(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": "value = 1\n",
            "observation.py": "events = []\n",
            "dormant.py": "from state import value\nimport observation\nobservation.events.append(value)\n",
            "test_mutation.py": """
                import asyncio
                import dormant
                import observation
                import state

                async def test_mutation():
                    print("BODY mutation")
                    old = state.value
                    events = observation.events[:]
                    await asyncio.sleep(0)
                    state.value = old + 1
                    assert state.value == old + 1
                    assert observation.events == events
                """,
        },
        changes=({"state.py": "value = 3\n"},),
        after="import observation, state\nassert state.value == 4\nassert observation.events[-1] == 3\n",
    )
    for output in initial, updated:
        assert output.count("BODY mutation") == 1
        assert "test_mutation.test_mutation PASS" in output
        assert "FAIL" not in output
