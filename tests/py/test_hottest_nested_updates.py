from pathlib import Path
from textwrap import dedent

import pytest
from test_hottest import run_hottest


@pytest.mark.parametrize("indirect", (False, True))
@pytest.mark.parametrize("reverse_writes", (False, True))
@pytest.mark.parametrize("notify_importer", (False, True))
def test_hottest_nested_flush_waits_for_active_provider(tmp_path: Path, indirect: bool, reverse_writes: bool, notify_importer: bool):
    source = "bridge" if indirect else "provider"
    consumer = f"from {source} import value\nfrom state import flag\nseen = flag.get()\nimport observation\nobservation.events.append(value)\n"
    body = "flag.set(1)" if notify_importer else "pass"
    changed: dict[str, str | None] = {
        "provider.py": f"from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\nfrom state import flag\nwith HMR_CONTEXT.batch():\n    {body}\nvalue = 2\n",
        "consumer.py": consumer + "updated = True\n",
    }
    if reverse_writes:
        changed = dict(reversed(changed.items()))
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "provider.py": "value = 1\n",
            "bridge.py": "from provider import value\n",
            "consumer.py": consumer,
            "state.py": "from hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\nflag = HMR_CONTEXT.signal(0)\n",
            "observation.py": "events = []\n",
            "test_values.py": """
                import consumer
                import provider

                def test_values():
                    print("BODY values", consumer.value, provider.value)
                    assert consumer.value == provider.value
                """,
        },
        changes=(changed,),
        after="import observation\nassert observation.events == [1, 2], observation.events\n",
    )
    assert "BODY values 1 1" in initial
    assert updated.count("BODY values") == 1
    assert "BODY values 2 2" in updated
    assert "FAIL" not in updated


@pytest.mark.parametrize(("mode", "cascade"), (("ordinary", "direct"), ("ordinary", "effect"), ("ordinary", "memo"), ("manual", "direct"), ("deferred", "direct"), ("outer", "direct")))
def test_hottest_nested_flush_completes_its_name_notifications(tmp_path: Path, mode: str, cascade: str):
    observation = "import provider\nfrom hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\nevents = []\n"
    if cascade == "effect":
        observation += "output = HMR_CONTEXT.signal(1)\ncopy = HMR_CONTEXT.effect(lambda: output.set(provider.value))\nobserver = HMR_CONTEXT.effect(lambda: events.append(output.get()))\n"
    elif cascade == "memo":
        observation += "output = HMR_CONTEXT.derived(lambda: provider.value)\nobserver = HMR_CONTEXT.effect(lambda: events.append(output()))\n"
    else:
        observation += "observer = HMR_CONTEXT.effect(lambda: events.append(provider.value))\n"
    if mode == "manual":
        body = """
            batch = HMR_CONTEXT.batch()
            with batch:
                value = 2
                batch.flush()
                assert observation.events[-1] == 2
                value = 3
            """
        events = [1, 2, 3]
    elif mode == "outer":
        body = """
            batch = HMR_CONTEXT.batch()
            with batch:
                value = 2
                with HMR_CONTEXT.batch():
                    batch.flush()
                    assert observation.events[-1] == 2
                value = 3
            """
        events = [1, 2, 3]
    elif mode == "deferred":
        body = """
            with HMR_CONTEXT.batch():
                with HMR_CONTEXT.batch(force_flush=False):
                    value = 2
                assert observation.events[-1] == 1
                value = 3
            """
        events = [1, 3]
    else:
        body = """
            with HMR_CONTEXT.batch():
                value = 2
            """
        events = [1, 2]
    initial, updated, _ = run_hottest(
        tmp_path,
        {
            "provider.py": "value = 1\nsnapshot = 1\n",
            "observation.py": observation,
            "test_snapshot.py": """
                import provider
                import observation

                def test_snapshot():
                    print("BODY snapshot", provider.snapshot, provider.value)
                    assert provider.snapshot == provider.value
                """,
        },
        changes=({"provider.py": "import observation\nfrom hottest._vendored_reactivity.hmr.core import HMR_CONTEXT\n" + dedent(body) + "snapshot = observation.events[-1]\n"},),
        after=f"import observation\nassert observation.events == {events!r}, observation.events\n",
    )
    assert "BODY snapshot 1 1" in initial
    assert updated.count("BODY snapshot") == 1
    assert f"BODY snapshot {events[-1]} {events[-1]}" in updated
    assert "FAIL" not in updated
