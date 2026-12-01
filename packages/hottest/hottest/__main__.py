import sys
from functools import partial
from inspect import getsourcefile
from pathlib import Path
from typing import override

from . import find_fixtures, find_test_functions, find_test_root, run_test
from ._vendored_reactivity.hmr.core import ReactiveModule, SyncReloader
from ._vendored_reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
from .runner import TestRunner


def _collect_tests(rootdir: Path):
    fixtures = find_fixtures(rootdir)
    runner = TestRunner()

    for collected in find_test_functions(rootdir):
        cls, func = collected.args if isinstance(collected, partial) else (None, collected)

        def _(func=func, cls=cls):
            file = getsourcefile(func if cls is None else cls)
            assert file is not None
            module = ReactiveModule.instances[Path(file).resolve()]
            assert isinstance(module, ReactiveModule)
            target = module if cls is None else getattr(module, cls.__name__)()
            run_test(getattr(target, func.__name__), fixtures)

        owner = func if cls is None else cls
        name = func.__qualname__ if cls is None else f"{cls.__qualname__}.{func.__name__}"
        runner.add(f"{owner.__module__}.{name}", _)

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

    @override
    def on_changes(self, files: set[Path]):
        print("\033c", end="", flush=True)
        self._reload_files(files)
        self.run_entry_file()
        call_post_reload_hooks()
        self.runner.report_pending()

    @override
    def keep_watching_until_interrupt(self):
        try:
            call_pre_reload_hooks()
            self.run_entry_file()
            call_post_reload_hooks()
            self.runner.report_pending()
            self.start_watching()
        except* KeyboardInterrupt:
            pass
        finally:
            self.runner.dispose()


def main():
    Reloader().keep_watching_until_interrupt()


if __name__ == "__main__":
    main()
