import sys
from contextlib import suppress
from inspect import getsourcefile
from pathlib import Path
from typing import override

from . import find_fixtures, find_test_functions, find_test_root, run_test
from ._vendored_reactivity.hmr.core import ReactiveModule, SyncReloader
from ._vendored_reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
from ._vendored_reactivity.primitives import BaseComputation
from .reload import reload_sources
from .runner import TestRunner


def _collect_tests(rootdir: Path):
    fixtures = find_fixtures(rootdir)
    runner = TestRunner()

    for func in find_test_functions(rootdir):

        def _(func=func):
            file = getsourcefile(func)
            assert file is not None
            module = ReactiveModule.instances[Path(file).resolve()]
            assert isinstance(module, ReactiveModule)
            func = getattr(module, func.__name__)

            run_test(func, fixtures)

        runner.add(f"{func.__module__}.{func.__qualname__}", _)

    return runner


class Reloader(SyncReloader):
    def __init__(self):
        rootdir = find_test_root(Path.cwd())
        if str(rootdir) not in sys.path:
            sys.path.insert(0, str(rootdir))
        super().__init__("")
        self.runner = _collect_tests(rootdir)
        self.deferred_reloads: set[BaseComputation] = set()

    @override
    def run_entry_file(self):
        self.runner.run_pending()

    @override
    def on_changes(self, files: set[Path]):
        print("\033c", end="", flush=True)
        call_pre_reload_hooks()
        if reload_sources(files, self.error_filter, self.deferred_reloads):
            self.run_entry_file()
        else:
            self.runner.render(set())
        call_post_reload_hooks()
        self.runner.report_pending()

    @override
    def keep_watching_until_interrupt(self):
        try:
            with suppress(KeyboardInterrupt):
                call_pre_reload_hooks()
                self.run_entry_file()
                call_post_reload_hooks()
                self.runner.report_pending()
                self.start_watching()
        finally:
            self.runner.dispose()
            self.deferred_reloads.clear()


def main():
    Reloader().keep_watching_until_interrupt()


if __name__ == "__main__":
    main()
