import sys
from pathlib import Path
from types import ModuleType
from typing import override

from _pytest.config import get_config
from _pytest.skipping import pytest_configure as configure_skipping
from pytest import Config

from . import find_fixtures, find_test_root
from ._vendored_reactivity.hmr.core import ReactiveModule, SyncReloader
from ._vendored_reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
from .collect import _find_test_targets
from .run import _run_test
from .runner import TestRunner


def _read_pytest_config(rootdir: Path):
    config = get_config()
    register = config.pluginmanager.register

    def register_plugin(plugin: object, name: str | None = None):
        if isinstance(plugin, ReactiveModule):
            snapshot = ModuleType(plugin.__name__)
            snapshot.__dict__.update(plugin.__dict__)
            plugin = snapshot
        return register(plugin, name)

    config.pluginmanager.register = register_plugin
    try:
        config.parse([str(rootdir), "--assert=plain"])
    finally:
        config._ensure_unconfigure()  # noqa: SLF001
    return config


def _collect_tests(rootdir: Path, config: Config):
    runner = TestRunner()
    try:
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
        self.config = _read_pytest_config(rootdir)
        try:
            if self.config.option.runxfail:
                configure_skipping(self.config)
            self.runner = _collect_tests(rootdir, self.config)
        except BaseException:
            self.config._ensure_unconfigure()  # noqa: SLF001
            raise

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
            try:
                self.runner.dispose()
            finally:
                self.config._ensure_unconfigure()  # noqa: SLF001


def main():
    Reloader().keep_watching_until_interrupt()


if __name__ == "__main__":
    main()
