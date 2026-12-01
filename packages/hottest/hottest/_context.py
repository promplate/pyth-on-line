from collections.abc import Callable
from concurrent.futures.thread import _worker, _WorkItem
from threading import Thread
from threading import __dict__ as _threading

from ._vendored_reactivity.hmr.core import HMR_CONTEXT, _loading
from ._vendored_reactivity.primitives import read_observer

_variables = (read_observer, _loading, HMR_CONTEXT.async_execution_context)
_users = 0
_restore: Callable[[], None]


def _run(state, fn, *args, **kwargs):
    if state[0] is not None and not state[0].active:
        state = (None, None, None)
    observer_token = read_observer.set(state[0])
    loading_token = _loading.set(state[1])
    context_token = HMR_CONTEXT.async_execution_context.set(state[2])
    try:
        return fn(*args, **kwargs)
    finally:
        HMR_CONTEXT.async_execution_context.reset(context_token)
        _loading.reset(loading_token)
        read_observer.reset(observer_token)


def _install():
    # CPython looks up these hooks at call time, including for previously bound submit/start methods.
    original_init = _WorkItem.__init__
    original_run = _WorkItem.run
    start_name = "_start_joinable_thread" if "_start_joinable_thread" in _threading else "_start_new_thread"
    original_start = _threading[start_name]

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        if read_observer.get() is not None:
            self._hottest_context = tuple(variable.get() for variable in _variables)

    def run(self, *args, **kwargs):
        state = vars(self).pop("_hottest_context", None)
        return original_run(self, *args, **kwargs) if state is None else _run(state, original_run, self, *args, **kwargs)

    def start(bootstrap, *args, **kwargs):
        thread = getattr(bootstrap, "__self__", None)
        if not isinstance(thread, Thread):
            return original_start(bootstrap, *args, **kwargs)
        state = tuple(variable.get() for variable in _variables)
        worker = getattr(thread, "_target", None) is _worker
        if state[0] is None and not worker:
            return original_start(bootstrap, *args, **kwargs)
        if worker:
            if (context := getattr(thread, "_context", None)) is not None:
                for variable in _variables:
                    context.run(variable.set, None)
            return _run((None, None, None), original_start, bootstrap, *args, **kwargs)

        original = thread.run
        had_run = "run" in vars(thread)

        def restore_run():
            if had_run:
                thread.run = original
            else:
                del thread.run

        def invoke():
            try:
                return _run(state, original)
            finally:
                restore_run()

        thread.run = invoke
        try:
            return original_start(bootstrap, *args, **kwargs)
        except BaseException:
            restore_run()
            raise

    def restore():
        _WorkItem.__init__ = original_init
        _WorkItem.run = original_run
        _threading[start_name] = original_start

    _WorkItem.__init__ = init
    _WorkItem.run = run
    _threading[start_name] = start
    return restore


def install_context():
    global _users, _restore
    if not _users:
        _restore = _install()
    _users += 1
    active = True

    def restore():
        nonlocal active
        global _users
        if active:
            active = False
            _users -= 1
            if not _users:
                _restore()

    return restore
