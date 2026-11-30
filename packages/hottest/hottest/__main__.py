import sys
from contextlib import suppress
from inspect import getsourcefile
from pathlib import Path
from typing import override

from . import find_fixtures, find_test_functions, find_test_root, run_test
from ._vendored_reactivity.hmr.core import HMR_CONTEXT, ReactiveModule, SyncReloader, get_path_module_map
from ._vendored_reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
from ._vendored_reactivity.hmr.utils import load
from ._vendored_reactivity.primitives import Effect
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

    @override
    def run_entry_file(self):
        self.runner.run_pending()

    def load_modules(self):
        seen: set[ReactiveModule] = set()
        while modules := set(get_path_module_map().values()) - seen:
            for module in modules:
                # A failed module must not prevent the other loaders from being
                # tracked. The error remains visible above the last test results.
                with self.error_filter:
                    load(module)
            seen.update(modules)

    @override
    def on_changes(self, files: set[Path]):
        print("\033c", end="", flush=True)
        call_pre_reload_hooks()
        observer = Effect(self.load_modules, call_immediately=False, context=HMR_CONTEXT)
        observer.reactivity_loss_strategy = "ignore"  # An empty suite has no modules to track.
        with observer:
            # Keep even dormant imported loaders pulled during the source update.
            # This settles their changes before any test runs. Dispose the observer
            # before testing so runtime writes do not make dormant loaders eager.
            observer()
            self._reload_files(files)
        self.run_entry_file()
        call_post_reload_hooks()

    @override
    def keep_watching_until_interrupt(self):
        try:
            with suppress(KeyboardInterrupt):
                call_pre_reload_hooks()
                self.run_entry_file()
                call_post_reload_hooks()
                self.start_watching()
        finally:
            self.runner.dispose()


def main():
    Reloader().keep_watching_until_interrupt()


if __name__ == "__main__":
    main()
