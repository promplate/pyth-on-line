import sys
from pathlib import Path
from typing import override

from pytest import Config, PytestPluginManager

from . import find_fixtures, find_test_root
from ._vendored_reactivity.hmr.core import ReactiveModule, SyncReloader
from ._vendored_reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
from .collect import _find_test_targets
from .run import _run_test
from .runner import TestRunner


def _read_pytest_config(rootdir: Path):
    manager = PytestPluginManager()
    config = Config(manager)
    for name in ("main", "helpconfig", "skipping"):
        manager.import_plugin(name)
    config.option.disable_plugin_autoload = True
    config.option.noconftest = True
    try:
        config.parse([str(rootdir)], addopts=False)
    finally:
        config._ensure_unconfigure()  # noqa: SLF001
    return config


def _collect_tests(rootdir: Path):
    runner = TestRunner()
    try:
        config = _read_pytest_config(rootdir)
        fixtures = find_fixtures(rootdir)

        for module, name, method_name in _find_test_targets(rootdir):

            def _(module=module, name=name, method_name=method_name):
                assert isinstance(module, ReactiveModule)
                func = getattr(module, name)
                if method_name is not None:
                    return _run_test(getattr(func(), method_name), fixtures, func, module, config=config)
                return _run_test(func, fixtures, module, config=config)

            test_name = name if method_name is None else f"{name}.{method_name}"
            runner.add(f"{module.__name__}.{test_name}", _)
    except BaseException:
        runner.dispose()
        raise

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
