import sys
from functools import wraps
from inspect import isgeneratorfunction
from pathlib import Path
from types import ModuleType
from typing import override

from _pytest.config import get_config
from pytest import Config

from . import find_fixtures, find_test_root
from ._vendored_reactivity.hmr.core import ReactiveModule, SyncReloader
from ._vendored_reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
from .collect import _find_test_files, _find_test_targets
from .run import _run_test
from .runner import TestRunner


def _reactive_hook(module: ReactiveModule, name: str):
    original = getattr(module, name)
    if isgeneratorfunction(original):

        @wraps(original)
        def wrapper(*args, **kwargs):
            return (yield from getattr(module, name)(*args, **kwargs))

        return wrapper

    @wraps(original)
    def hook(*args, **kwargs):
        return getattr(module, name)(*args, **kwargs)

    return hook


def _read_pytest_config(rootdir: Path):
    config = get_config()
    register = config.pluginmanager.register

    def register_plugin(plugin: object, name: str | None = None):
        if isinstance(plugin, ReactiveModule):
            snapshot = ModuleType(plugin.__name__)
            snapshot.__dict__.update(plugin.__dict__)
            snapshot.__dict__.update({attribute: _reactive_hook(plugin, attribute) for attribute in snapshot.__dict__ if config.pluginmanager.parse_hookimpl_opts(snapshot, attribute) is not None})
            plugin = snapshot
        return register(plugin, name)

    config.pluginmanager.register = register_plugin
    try:
        config.parse([str(rootdir), "--assert=plain", "--import-mode=importlib"])
    except BaseException:
        config._ensure_unconfigure()  # noqa: SLF001
        raise
    return config


def _collect_tests(rootdir: Path, config: Config):
    runner = TestRunner()
    try:
        manager = config.pluginmanager
        for test_file in _find_test_files(rootdir):
            if ".venv" not in test_file.parts and "site-packages" not in test_file.parts:
                manager._loadconftestmodules(test_file, config.option.importmode, config.rootpath, consider_namespace_packages=config.getini("consider_namespace_packages"))  # noqa: SLF001
        for module in manager._conftest_plugins:  # noqa: SLF001
            file = Path(getattr(module, "__file__"))
            if file.is_relative_to(rootdir):
                sys.modules[file.relative_to(rootdir).with_suffix("").as_posix().replace("/", ".")] = module
        fixtures = find_fixtures(rootdir)

        for module, name, method_name in _find_test_targets(rootdir):
            test_path = Path(getattr(module, "__file__"))

            def _(module=module, name=name, method_name=method_name, test_path=test_path):
                assert isinstance(module, ReactiveModule)
                namespace_hook = manager.subset_hook_caller(
                    "pytest_markeval_namespace",
                    remove_plugins=[plugin for name, plugin in manager.list_name_plugin() if Path(name).name == "conftest.py" and Path(name).parent not in test_path.parents],
                )
                func = getattr(module, name)
                if method_name is not None:
                    return _run_test(getattr(func(), method_name), fixtures, func, module, config=config, namespace_hook=namespace_hook)
                return _run_test(func, fixtures, module, config=config, namespace_hook=namespace_hook)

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
            self.config._do_configure()  # noqa: SLF001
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
