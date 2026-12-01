from pathlib import Path

import pytest
from test_hottest import run_hottest


def test_hottest_new_import_does_not_repeat_consumer_side_effects(tmp_path: Path):
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "observation.py": "events = []\n",
            "consumer.py": "value = 1\nimport observation\nobservation.events.append(value)\n",
            "provider.py": "from consumer import value\n",
            "test_values.py": """
                import consumer
                import provider

                def test_values():
                    print("BODY values", consumer.value, provider.value)
                    assert consumer.value == provider.value
                """,
        },
        # The old dependency graph schedules consumer first. Its new import
        # must pull provider without scheduling consumer for a second execution.
        changes=({"consumer.py": "from provider import value\nimport observation\nobservation.events.append(value)\n", "provider.py": "value = 2\n"},),
        after="import observation\nassert observation.events == [1, 2], observation.events\n",
    )
    assert "BODY values 1 1" in initial
    assert updated.count("BODY values") == 1
    assert "BODY values 2 2" in updated
    assert "FAIL" not in updated


@pytest.mark.parametrize("repaired_value", (1, 2))
def test_hottest_retries_failed_import_when_provider_recovers(tmp_path: Path, repaired_value: int):
    initial, broken, recovered, _ = run_hottest(
        tmp_path,
        {
            "consumer.py": "value = 1\n",
            "provider.py": "from consumer import value\n",
            "test_values.py": """
                import consumer
                import provider

                def test_values():
                    print("BODY values", consumer.value, provider.value)
                    assert consumer.value == provider.value
                """,
        },
        changes=(
            {"consumer.py": "from provider import value\nrecovered = True\n", "provider.py": "raise RuntimeError('provider unavailable')\n"},
            {"provider.py": f"value = {repaired_value}\n"},
        ),
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
        after=f"import consumer\nassert consumer.recovered is True\nassert consumer.value == {repaired_value}\n",
    )
    assert "BODY values 1 1" in initial
    assert "RELOAD ERROR RuntimeError provider unavailable" in broken
    assert "RELOAD ERROR" not in recovered
    if repaired_value == 2:
        assert "BODY values 2 2" in recovered
    assert "FAIL" not in recovered


@pytest.mark.parametrize("nested", (False, True))
@pytest.mark.parametrize("repaired_value", (1, 2))
def test_hottest_retries_consumer_after_first_import_fails(tmp_path: Path, nested: bool, repaired_value: int):
    provider = "from leaf import value\n" if nested else f"value = {repaired_value}\n"
    provider += "import observation\nobservation.events.append(('provider', value))\n"
    failed_file = "leaf.py" if nested else "provider.py"
    broken = "raise RuntimeError('first import failed')\n"
    repaired = f"value = {repaired_value}\n" if nested else provider
    initial, failed, failed_again, recovered, unrelated, _ = run_hottest(
        tmp_path,
        {
            "observation.py": "events = []\n",
            "consumer.py": "value = 1\n",
            "provider.py": provider if nested else broken,
            "leaf.py": broken,
            "test_values.py": """
                import consumer

                def test_value():
                    print("BODY value", consumer.value)
                    assert consumer.value == 1
                """,
        },
        changes=(
            {"consumer.py": "from provider import value\nrecovered = True\nimport observation\nobservation.events.append(('consumer', value))\n"},
            {failed_file: "raise RuntimeError('still broken')\n"},
            {failed_file: repaired},
            {"unrelated.txt": "next round\n"},
        ),
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
        after=f"import consumer, observation\nfrom hottest._vendored_reactivity.hmr.core import _loader\nassert consumer.recovered is True\nassert consumer.value == {repaired_value}\nassert observation.events == [('provider', {repaired_value}), ('consumer', {repaired_value})], observation.events\nassert not _loader._failed_imports, _loader._failed_imports\n",
    )
    assert "BODY value 1" in initial
    assert "RELOAD ERROR RuntimeError first import failed" in failed
    assert "RELOAD ERROR RuntimeError still broken" in failed_again
    assert "RELOAD ERROR" not in recovered
    if repaired_value == 2:
        assert recovered.count("BODY value 2") == 1
        assert "test_values.test_value FAIL" in recovered
        assert "test_values.test_value FAIL" in unrelated and "(cached)" in unrelated
    assert "BODY value" not in unrelated


def test_hottest_disposes_effects_from_failed_first_import(tmp_path: Path):
    provider = (
        "import state\n"
        "from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\n"
        "from hottest._vendored_reactivity.hmr.hooks import on_dispose\n"
        "observer = HMR_CONTEXT.effect(lambda: state.observed.append(state.value.get()))\n"
        "on_dispose(observer.dispose)\n"
    )
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        {
            "state.py": "from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\nvalue = HMR_CONTEXT.signal(0)\nobserved = []\n",
            "consumer.py": "value = 1\n",
            "provider.py": provider + "raise RuntimeError('first import failed')\n",
            "test_values.py": """
                import consumer

                def test_value():
                    print("BODY value", consumer.value)
                    assert consumer.value == 1
                """,
        },
        changes=({"consumer.py": "from provider import value\n"}, {"provider.py": provider + "value = 2\n"}),
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
        after="import state\nstate.value.set(1)\nassert state.observed == [0, 0, 1], state.observed\n",
    )
    assert "BODY value 1" in initial
    assert "RELOAD ERROR RuntimeError first import failed" in failed
    assert recovered.count("BODY value 2") == 1
    assert "test_values.test_value FAIL" in recovered


def test_hottest_discovers_submodules_after_failed_package_import(tmp_path: Path):
    _, failed, recovered, _ = run_hottest(
        tmp_path,
        {
            "consumer.py": "plugins = []\n",
            "plugins/__init__.py": "raise RuntimeError('package unavailable')\n",
            "plugins/example.py": "",
            "test_plugins.py": """
                import consumer

                def test_plugins():
                    assert consumer.plugins == ["example"]
                """,
        },
        changes=(
            {"consumer.py": "import plugins\nfrom pkgutil import iter_modules\nplugins = [item.name for item in iter_modules(plugins.__spec__.submodule_search_locations)]\n"},
            {"plugins/__init__.py": ""},
        ),
        setup="import sys\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
    )
    assert "RELOAD ERROR RuntimeError package unavailable" in failed
    assert "test_plugins.test_plugins PASS" in recovered


@pytest.mark.parametrize("module_alias", (False, True))
def test_hottest_recovers_completed_circular_importers_after_first_import_fails(tmp_path: Path, module_alias: bool):
    bridge = "from provider import value\n"
    after = "assert bridge.value == 2\n"
    if module_alias:
        bridge = "import provider\nfrom hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\nobserved = []\nobserver = HMR_CONTEXT.effect(lambda: observed.append(provider.value))\n"
        after = "assert bridge.provider is provider\nassert bridge.observed == [1, 2], bridge.observed\n"
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        {
            "consumer.py": "value = 1\n",
            "provider.py": "value = 1\nimport bridge\nraise RuntimeError('first import failed')\n",
            "bridge.py": bridge,
            "test_values.py": """
                import consumer

                def test_value():
                    print("BODY value", consumer.value)
                    assert consumer.value == 1
                """,
        },
        changes=({"consumer.py": "from provider import value\n"}, {"provider.py": "value = 2\nimport bridge\n"}),
        setup="import gc, sys\nfrom hottest._vendored_reactivity.hmr.hooks import post_reload\npost_reload(gc.collect)\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
        after="import consumer, provider, bridge\nassert consumer.value == provider.value == 2\n" + after,
    )
    assert "BODY value 1" in initial
    assert "RELOAD ERROR RuntimeError first import failed" in failed
    assert recovered.count("BODY value 2") == 1
    assert "test_values.test_value FAIL" in recovered


def test_hottest_preserves_effect_name_dependencies_across_failed_import_gc(tmp_path: Path):
    initial, failed, recovered, _ = run_hottest(
        tmp_path,
        {
            "consumer.py": "value = 1\n",
            "provider.py": "value = 1\nimport bridge\nraise RuntimeError('first import failed')\n",
            "bridge.py": """
                from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT

                observed = []

                @HMR_CONTEXT.effect
                def observe():
                    from provider import value
                    observed.append(value)
                """,
            "test_values.py": """
                import consumer

                def test_value():
                    print("BODY value", consumer.value)
                    assert consumer.value == 1
                """,
        },
        changes=({"consumer.py": "from provider import value\n"}, {"provider.py": "value = 2\nimport bridge\n"}),
        setup="import gc, sys\nfrom hottest._vendored_reactivity.hmr.hooks import post_reload\npost_reload(gc.collect)\nsys.excepthook = lambda kind, error, traceback: print('RELOAD ERROR', kind.__name__, error)\n",
        after="import bridge\nfrom hottest._vendored_reactivity.hmr.core import _loader\nassert bridge.observed == [1, 2], bridge.observed\nassert not _loader._failed_imports, _loader._failed_imports\n",
    )
    assert "BODY value 1" in initial
    assert "RELOAD ERROR RuntimeError first import failed" in failed
    assert recovered.count("BODY value 2") == 1
    assert "test_values.test_value FAIL" in recovered
