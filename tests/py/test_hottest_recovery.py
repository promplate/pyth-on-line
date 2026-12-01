from pathlib import Path
from textwrap import dedent

import pytest
from test_hottest import run_hottest


@pytest.mark.parametrize("indirect", (False, True))
def test_hottest_preserves_test_notifications_when_reload_cycle_aborts(tmp_path: Path, indirect: bool):
    files = {
        "left.py": "value = 0\ntag = 1\n",
        "right.py": "value = 0\n",
        "test_tag.py": f"""
            import left
            import right
            {"import bridge" if indirect else ""}

            def test_tag():
                tag = {"bridge.output.get()" if indirect else "left.tag"}
                print("BODY tag", tag)
                assert tag == 1
            """,
    }
    if indirect:
        files["bridge.py"] = """
            import left
            from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT

            memo = HMR_CONTEXT.derived(lambda: left.tag)
            output = HMR_CONTEXT.signal(1)
            observer = HMR_CONTEXT.effect(lambda: output.set(memo()))
            """
    initial, failed, recovered, unrelated, _ = run_hottest(
        tmp_path,
        files,
        changes=(
            {"left.py": "tag = 2\nfrom right import value\nvalue += 1\n", "right.py": "from left import value\nvalue += 1\n"},
            {"left.py": "tag = 2\nvalue = 5\n", "right.py": "value = 5\n"},
            {"unrelated.txt": "next round"},
        ),
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
    )
    assert "BODY tag 1" in initial
    assert "test_tag.test_tag PASS" in initial
    assert "RELOAD ERROR ReloadCycleError" in failed
    assert "BODY tag" not in failed
    # Repairing the cycle leaves the tag at 2, so no new tag notification occurs.
    # The previously deferred attempt must survive to replace the old cached PASS.
    assert recovered.count("BODY tag") == 1
    assert "BODY tag 2" in recovered
    assert "test_tag.test_tag FAIL" in recovered
    assert "BODY tag" not in unrelated
    assert "test_tag.test_tag FAIL" in unrelated and "(cached)" in unrelated


@pytest.mark.parametrize(("lazy_pull", "catch_cycle"), ((False, False), (True, False), (False, True)))
def test_hottest_resumes_loaders_interrupted_by_nested_reload_abort(tmp_path: Path, lazy_pull: bool, catch_cycle: bool):
    entry = "driver" if lazy_pull else "trigger"
    files = {
        f"{entry}.py": "completed = 0\n",
        "seed.py": "enabled = False\n",
        "left.py": "import seed\nif seed.enabled:\n    from right import value\n    value += 1\nelse:\n    value = 0\n",
        "right.py": "import seed\nif seed.enabled:\n    from left import value\n    value += 1\nelse:\n    value = 0\n",
        "test_completed.py": f"""
            import {entry} as entry
            import left
            import right

            def test_completed():
                print("BODY completed", entry.completed)
                assert entry.completed == 0
            """,
    }
    # The cycle starts from a notification created inside this batch. Its loaders
    # have no dependency on the active entry, so its unfinished body cannot block it.
    batch = "with HMR_CONTEXT.batch(): seed.enabled = True"
    if catch_cycle:
        batch = f"try:\n    {batch}\nexcept RuntimeError:\n    print('CAUGHT nested cycle')"
    trigger_source = f"import seed\nfrom hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\n{batch}\ncompleted = 2\n"
    changed: dict[str, str | None] = {"trigger.py": trigger_source}
    if lazy_pull:
        # Driver's new import first loads trigger during reload. Its loader has no
        # queued turn, so saving pending callbacks alone cannot resume this chain.
        files["trigger.py"] = trigger_source
        del changed["trigger.py"]
        changed["driver.py"] = "from trigger import completed\n"
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        files,
        changes=(changed, {"left.py": "value = 5\n", "right.py": "value = 5\n"}),
        after=f"import {entry}\nassert {entry}.completed == 2\n",
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
    )
    assert "BODY completed 0" in initial
    assert "test_completed.test_completed PASS" in initial
    assert failed.count("RELOAD ERROR ReloadCycleError") == 1
    assert ("CAUGHT nested cycle" in failed) is catch_cycle
    assert "BODY completed" not in failed
    # Only the cyclic files change again. The interrupted loaders must be retained
    # so their unfinished assignments resume and invalidate the old cached PASS.
    assert recovered.count("BODY completed") == 1
    assert "BODY completed 2" in recovered
    assert "test_completed.test_completed FAIL" in recovered


def test_hottest_settles_loader_invalidated_during_its_own_execution(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": "value = 0\n",
            "consumer.py": "import state\nseen = state.value\n",
            "test_values.py": """
                import consumer
                import state

                def test_values():
                    print("BODY values", consumer.seen, state.value)
                    assert consumer.seen == state.value
                """,
        },
        changes=({"consumer.py": "import state\nseen = state.value\nif seen == 0:\n    state.value = 1\n"},),
    )
    assert "BODY values 0 0" in initial
    assert updated.count("BODY values") == 1
    assert "BODY values 1 1" in updated
    assert "test_values.test_values PASS" in updated
    assert "FAIL" not in updated


def test_hottest_flushes_application_effects_before_nested_batch_returns(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": """
                from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT

                value = HMR_CONTEXT.signal(0)
                observed = []
                observer = HMR_CONTEXT.effect(lambda: observed.append(value.get()))
                """,
            "consumer.py": """
                from state import value, observed
                from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT

                with HMR_CONTEXT.batch():
                    value.set(1)
                first = observed[-1]
                with HMR_CONTEXT.batch():
                    value.set(2)
                snapshot = (first, observed[-1])
                """,
            "test_snapshot.py": """
                import consumer
                import state

                def test_snapshot():
                    print("BODY snapshot", consumer.snapshot, state.value.get())
                    assert consumer.snapshot == (state.value.get() - 1, state.value.get())
                """,
        },
        changes=(
            {
                "consumer.py": dedent("""
                    from state import value, observed
                    from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT

                    with HMR_CONTEXT.batch():
                        value.set(3)
                    first = observed[-1]
                    with HMR_CONTEXT.batch():
                        value.set(4)
                    snapshot = (first, observed[-1])
                    """),
            },
        ),
    )
    assert "BODY snapshot (1, 2) 2" in initial
    assert updated.count("BODY snapshot") == 1
    assert "BODY snapshot (3, 4) 4" in updated
    assert "test_snapshot.test_snapshot PASS" in updated
    assert "FAIL" not in updated
