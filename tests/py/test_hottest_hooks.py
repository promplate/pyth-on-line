from pathlib import Path

from test_hottest import run_hottest


def test_hottest_reload_hooks_enclose_loading_and_testing(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": "value = 1\n",
            "seed.py": "value = 1\n",
            "dormant.py": "from seed import value\nprint('MODULE dormant', value)\n",
            "test_hooks.py": """
                import dormant
                import seed
                import state
                from hottest._vendored_reactivity.hmr.hooks import pre_reload, post_reload

                @pre_reload
                def before():
                    print("HOOK pre")

                @post_reload
                def after():
                    print("HOOK post")

                def test_value():
                    print("BODY value", state.value)
                    if state.value == 1:
                        # This dirties an imported loader with no active readers.
                        # It should settle in the next reload, after the pre hook.
                        seed.value = 2
                """,
        },
        changes=({"state.py": "value = 2\n"},),
    )
    assert initial.index("HOOK pre") < initial.index("BODY value 1") < initial.index("HOOK post")
    assert "MODULE dormant 2" not in initial
    assert updated.index("HOOK pre") < updated.index("MODULE dormant 2") < updated.index("BODY value 2") < updated.index("HOOK post")


def test_hottest_reports_tests_invalidated_by_post_reload(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "state.py": "value = 1\n",
            "test_hooks.py": """
                import state
                from hottest._vendored_reactivity.hmr.hooks import post_reload

                @post_reload
                def after():
                    state.value += 1

                def test_value():
                    print("BODY value", state.value)
                """,
        },
        changes=({"unrelated.txt": "next round"},),
        after="import state\nassert state.value == 3\n",
    )
    for output, value in zip((initial, updated), (1, 2), strict=True):
        assert output.count("BODY value") == 1
        assert f"BODY value {value}" in output
        assert "1 test(s) queued for the next file change." in output
