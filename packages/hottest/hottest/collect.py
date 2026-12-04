from collections.abc import Callable
from functools import partial
from importlib import import_module
from inspect import isclass
from pathlib import Path
from typing import Any


def find_test_root(dir_path: Path):
    """Find the root directory containing test files, like pytest does."""
    for test_file in dir_path.rglob("test_*.py"):
        return test_file.parent
    for test_file in dir_path.rglob("*_test.py"):
        return test_file.parent
    return dir_path


def _find_test_files(root_dir: Path):
    return (*root_dir.rglob("test_*.py"), *root_dir.rglob("*_test.py"))


def _find_test_targets(root_dir: Path):
    for file in _find_test_files(root_dir):
        module_name = file.relative_to(root_dir).with_suffix("").as_posix().replace("/", ".")
        module = import_module(module_name)

        for name, obj in module.__dict__.items():
            if callable(obj) and name.startswith("test"):
                yield module, name, None
            elif isclass(obj) and name.startswith("Test"):
                for method_name in dir(obj):
                    if method_name.startswith("test") and callable(getattr(obj, method_name)):
                        yield module, name, method_name


def find_test_functions(root_dir: Path):
    """Find all test functions in test files, mimicking pytest's discovery logic."""
    test_functions: list[Callable[..., Any]] = []

    for module, name, method_name in _find_test_targets(root_dir):
        obj = getattr(module, name)
        if method_name is None:
            test_functions.append(obj)
        else:
            test_functions.append(partial(lambda cls, m: m(cls()), obj, getattr(obj, method_name)))

    return test_functions
