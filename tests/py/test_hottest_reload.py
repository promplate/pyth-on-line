from pathlib import Path

import pytest
from test_hottest import run_hottest


def test_hottest_processes_all_changed_files_after_reload_error(tmp_path: Path):
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        {
            "a_broken.py": "value = 1\n",
            "z_independent.py": "value = 1\n",
            "test_values.py": """
                import a_broken
                import z_independent

                def test_broken():
                    assert a_broken.value == 1

                def test_independent():
                    print("BODY independent", z_independent.value)
                    assert z_independent.value == 1
                """,
        },
        changes=(
            {"a_broken.py": "raise RuntimeError('broken import')\n", "z_independent.py": "value = 2\n"},
            {"a_broken.py": "value = 1\n", "z_independent.py": "value = 1\n"},
        ),
        setup="""
            import sys
            from hottest._vendored_reactivity.hmr.core import BaseReloader

            class OrderedPaths(set):
                def __iter__(self):
                    return iter(sorted(set.__iter__(self)))

            def ordered_events(self, events):
                # Exercise a valid watcher order with the broken module first.
                self.on_changes(OrderedPaths(Path(file).resolve() for _, file in events))

            BaseReloader.on_events = ordered_events
            sys.excepthook = lambda kind, error, traceback: print("RELOAD ERROR", kind.__name__, error)
            """,
    )
    assert "test_values.test_independent PASS" in initial
    assert "RELOAD ERROR RuntimeError broken import" in failed
    assert "BODY independent 2" in failed
    assert "test_values.test_independent FAIL" in failed
    assert "BODY independent 1" in recovered
    assert "test_values.test_independent PASS" in recovered


@pytest.mark.parametrize("nested_batch", (False, True))
def test_hottest_settles_unequal_import_paths_before_testing(tmp_path: Path, nested_batch: bool):
    def upstream(value: int):
        return f"from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\nwith HMR_CONTEXT.batch():\n    value = {value}\n" if nested_batch else f"value = {value}\n"

    initial, updated, repeated, _ = run_hottest(
        tmp_path,
        {
            "upstream.py": "value = 1\n",
            "short.py": "from upstream import value\n",
            "first.py": "from upstream import value\n",
            "second.py": "from first import value\n",
            "long.py": "from second import value\n",
            "state.py": "pair = (0, 0)\n",
            "dormant.py": "from short import value as left\nfrom long import value as right\nimport state\nstate.pair = (left, right)\n",
            "test_pair.py": """
                import dormant
                import state

                def test_pair():
                    print("BODY pair", state.pair)
                    assert state.pair[0] == state.pair[1]
                """,
        },
        changes=({"upstream.py": upstream(2)}, {"upstream.py": upstream(3)}),
    )
    for output, value in zip((initial, updated, repeated), (1, 2, 3), strict=True):
        assert output.count("BODY pair") == 1
        assert f"BODY pair ({value}, {value})" in output
        assert "test_pair.test_pair PASS" in output
        assert "FAIL" not in output


def test_hottest_reloads_edited_dirty_module_once(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": "value = 1\n",
            "observation.py": "events = []\n",
            "dormant.py": "from state import value\nimport observation\nobservation.events.append(1)\n",
            "test_mutation.py": """
                import dormant
                import observation
                import state

                def test_mutation():
                    print("BODY mutation")
                    assert observation.events == [1]
                    state.value = 2
                """,
        },
        changes=({"dormant.py": "from state import value\nimport observation\nobservation.events.append(2)\n"},),
        after="import observation\nassert observation.events == [1, 2], observation.events\n",
    )
    assert initial.count("BODY mutation") == 1
    assert "BODY mutation" not in updated


def test_hottest_new_import_pulls_changed_module_once(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "observation.py": "events = []\n",
            "consumer.py": "value = 1\n",
            "provider.py": "from consumer import value\nimport observation\nobservation.events.append(value)\n",
            "test_values.py": """
                import consumer
                import provider

                def test_values():
                    print("BODY values", consumer.value, provider.value)
                    assert consumer.value == provider.value
                """,
        },
        # The previous graph orders consumer before provider. The new source
        # reverses that edge, pulling provider before its scheduled execution.
        changes=({"consumer.py": "from provider import value\n", "provider.py": "value = 2\nimport observation\nobservation.events.append(value)\n"},),
        after="import observation\nassert observation.events == [1, 2], observation.events\n",
    )
    assert "BODY values 1 1" in initial
    assert updated.count("BODY values") == 1
    assert "BODY values 2 2" in updated
    assert "test_values.test_values PASS" in updated


def test_hottest_settles_convergent_circular_imports(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "left.py": "value = 0\n",
            "right.py": "value = 0\n",
            "test_pair.py": """
                import left
                import right

                def test_pair():
                    print("BODY pair", left.value, right.value)
                    assert left.value == right.value
                """,
        },
        changes=({"left.py": "from right import value\nvalue = min(value + 1, 3)\n", "right.py": "from left import value\nvalue = min(value + 1, 3)\n"},),
    )
    assert "BODY pair 0 0" in initial
    assert updated.count("BODY pair") == 1
    assert "BODY pair 3 3" in updated
    assert "test_pair.test_pair PASS" in updated


def test_hottest_skips_nonconvergent_source_update_and_recovers(tmp_path: Path):
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        {
            "left.py": "value = 0\n",
            "right.py": "value = 0\n",
            "test_pair.py": """
                import left
                import right

                def test_pair():
                    print("BODY pair", left.value, right.value)
                    assert left.value == right.value
                """,
        },
        changes=(
            {"left.py": "from right import value\nvalue += 1\n", "right.py": "from left import value\nvalue += 1\n"},
            {"left.py": "value = 5\n", "right.py": "value = 5\n"},
        ),
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
    )
    assert "BODY pair 0 0" in initial
    assert "RELOAD ERROR ReloadCycleError" in failed
    assert "did not settle" in failed
    assert "BODY pair" not in failed
    assert "test_pair.test_pair PASS" in failed and "(cached)" in failed
    assert recovered.count("BODY pair") == 1
    assert "BODY pair 5 5" in recovered
    assert "test_pair.test_pair PASS" in recovered
    assert "RELOAD ERROR" not in recovered
