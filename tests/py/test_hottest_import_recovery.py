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
