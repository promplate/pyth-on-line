from ast import AsyncFunctionDef, ClassDef, FunctionDef, dump, parse, walk
from collections.abc import Callable
from dataclasses import dataclass
from dis import get_instructions
from functools import cached_property, partial, update_wrapper, wraps
from importlib import import_module
from inspect import getattr_static, isclass, isfunction
from pathlib import Path
from sys import modules, version_info
from types import ClassMethodDescriptorType, CodeType, FunctionType, MethodDescriptorType, MethodType
from typing import Any

from ._vendored_reactivity import derived
from ._vendored_reactivity.hmr.core import HMR_CONTEXT, ReactiveModule
from ._vendored_reactivity.hmr.utils import load, track_global_names
from ._vendored_reactivity.primitives import Derived


def _callable_chain(obj):
    seen = set()
    while obj is not None and id(obj) not in seen:
        seen.add(id(obj))
        yield obj
        if isinstance(obj, partial):
            obj = obj.func
        elif isinstance(obj, MethodType):
            obj = obj.__func__
        else:
            with HMR_CONTEXT.untrack():
                obj = getattr(obj, "__wrapped__", None)


def _code_signature(code: CodeType) -> CodeType:
    constants = tuple(_code_signature(value) if isinstance(value, CodeType) else value for value in code.co_consts)
    return code.replace(co_firstlineno=1, co_linetable=b"", co_consts=constants)


def _global_names(code: CodeType):
    for instruction in get_instructions(code):
        if instruction.opname in {"LOAD_GLOBAL", "LOAD_NAME"}:
            yield instruction.argval
    for value in code.co_consts:
        if isinstance(value, CodeType):
            yield from _global_names(value)


def _attribute_names(code: CodeType):
    for instruction in get_instructions(code):
        if instruction.opname in {"LOAD_ATTR", "LOAD_METHOD"}:
            yield instruction.argval
    for value in code.co_consts:
        if isinstance(value, CodeType):
            yield from _attribute_names(value)


def _class_namespace(cls):
    module = modules.get(cls.__module__) if isinstance(cls.__module__, str) else None
    return vars(module) if module is not None else {}


def _class_module(cls):
    with HMR_CONTEXT.untrack():
        file = _class_namespace(cls).get("__file__")
    return ReactiveModule.instances.get(Path(file).resolve()) if file else None


def _class_ast(module: ReactiveModule, name: str):
    with HMR_CONTEXT.untrack():
        source = Path(module.__dict__["__file__"]).read_text()
    tree = parse(source)
    body = tree.body
    node = None
    for part in name.split("."):
        if part == "<locals>":
            return next((node for node in walk(tree) if isinstance(node, ClassDef) and node.name == name.rsplit(".", 1)[-1]), None)
        if (node := next((node for node in body if isinstance(node, ClassDef) and node.name == part), None)) is None:
            return None
        body = node.body
    return node


def _is_callable(value):
    return isinstance(value, (FunctionType, MethodType, partial)) and value.__module__ != __name__ and (isinstance(value, partial) or getattr(value, "__code__", None) is not None)


def _unwrap_descriptor(value):
    return value.func if isinstance(value, cached_property) else value.__func__ if isinstance(value, (staticmethod, classmethod)) else value.fget if isinstance(value, property) else value


def _class_values(value, seen=None):
    seen = set() if seen is None else seen
    if id(value) in seen:
        return
    seen.add(id(value))
    if isinstance(value, type) or any("__dict__" in vars(base) or "__slots__" in vars(base) for base in type(value).__mro__):
        yield value if isinstance(value, type) else type(value)
        return
    if isinstance(value, dict):
        value = [*value.keys(), *value.values()]
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _class_values(item, seen)


def _closure_items(func: FunctionType):
    for name, cell in zip(func.__code__.co_freevars, func.__closure__ or (), strict=True):
        try:
            value = cell.cell_contents
        except ValueError:  # A deleted variable leaves its cell empty.
            continue
        yield name, value


def callable_signature(obj, seen=None):
    seen = set() if seen is None else seen
    if id(obj) in seen:
        return ()
    seen.add(id(obj))
    parts = []
    for func in _callable_chain(obj):
        if isinstance(func, partial):
            parts.append((func.args, func.keywords.copy()))
        elif isinstance(func, FunctionType):
            if func.__module__ == __name__ and func.__qualname__ == "TestRef.resolve.<locals>.run_method":
                break
            if version_info >= (3, 14):
                from annotationlib import Format, get_annotations

                annotations = get_annotations(func, format=Format.STRING)
            else:
                annotations = repr(func.__annotations__)
            closure = []
            for name, value in _closure_items(func):
                captured = value if isinstance(value, (str, int, float, bool, bytes, type(None))) else callable_signature(value, seen) if _is_callable(value) else repr(value)
                closure.append((name, captured))
            closure = tuple(closure)
            parts.append((_code_signature(func.__code__), func.__defaults__, func.__kwdefaults__, annotations, closure))
            if module := ReactiveModule.instances.get(Path(func.__code__.co_filename).resolve()):
                names = set(_global_names(func.__code__)) - set(func.__code__.co_freevars)
                parts.append(tuple((name, callable_signature(value, seen)) for name in sorted(names) if _is_callable(value := vars(module).get(name))))
    return tuple(parts)


def _class_signature(module: ReactiveModule, name: str):
    node = _class_ast(module, name)
    if node is None:
        return None
    node.body = [child for child in node.body if not (isinstance(child, (FunctionDef, AsyncFunctionDef)) and child.name.startswith("test"))]
    return dump(node, include_attributes=False)


def _class_dependencies(cls, attributes=None, seen=None):
    names = set()
    for base in cls.__mro__:
        for name, value in vars(base).items():
            if name in names or (attributes is not None and "*" not in attributes and name not in attributes):
                continue
            names.add(name)
            callable_value = _unwrap_descriptor(value)
            if _is_callable(callable_value):
                if not name.startswith("test") or (attributes is not None and name in attributes):
                    yield name, callable_signature(callable_value)
            elif type(value).__name__ in {"member_descriptor", "getset_descriptor", "wrapper_descriptor"} or name in {"__dict__", "__weakref__"}:
                yield name, type(value).__qualname__
            elif callable_value is value and not name.startswith("__"):
                yield name, _snapshot(value, seen)


def _class_snapshot(cls, seen=None):
    identity = id(cls)
    seen = set() if seen is None else seen
    if identity in seen:
        return cls.__module__, cls.__qualname__
    seen.add(identity)
    if (module := _class_module(cls)) is None:
        return cls.__module__, cls.__qualname__
    with HMR_CONTEXT.untrack():
        return _class_signature(module, cls.__qualname__), tuple((base.__qualname__, tuple(_class_dependencies(base, seen=seen))) for base in cls.__mro__)


def _instance_type_snapshot(cls, seen):
    return tuple(_class_snapshot(base, seen) for base in cls.__mro__ if base is not object)


def _referenced_class_signatures(obj, cls=None):
    return tuple((value.__qualname__, _class_snapshot(value)) for value in _reachable_classes(obj, cls) if value is not cls)


def _reachable_classes(obj, cls=None, seen=None):
    seen = set() if seen is None else seen
    if id(obj) in seen:
        return
    seen.add(id(obj))
    for func in _callable_chain(obj):
        if isinstance(func, FunctionType):
            class_code = next((value for value in func.__code__.co_consts if isinstance(value, CodeType) and value.co_name == func.__name__), None)
            if class_code:
                names = set(_global_names(class_code)) | {instruction.argval for instruction in get_instructions(class_code) if instruction.opname == "LOAD_CLASSDEREF"}
                for name in names:
                    if isinstance(value := func.__globals__.get(name), type):
                        yield value
            for _, value in _closure_items(func):
                if isinstance(value, type):
                    yield value
                elif _is_callable(value):
                    yield from _reachable_classes(value, cls, seen)
                else:
                    yield from (class_value for class_value in _class_values(value) if _class_module(class_value) is not None)
            for default in [*(func.__defaults__ or ()), *(func.__kwdefaults__ or {}).values()]:
                yield from (class_value for class_value in _class_values(default) if _class_module(class_value) is not None)
            if not (module := ReactiveModule.instances.get(Path(func.__code__.co_filename).resolve())):
                continue
            for name in set(_global_names(func.__code__)) - set(func.__code__.co_freevars):
                value = vars(module).get(name)
                if isinstance(value, type):
                    yield value
                    yield from _reachable_classes(value, cls, seen)
                elif _is_callable(value):
                    yield from _reachable_classes(value, cls, seen)
                elif value is not None:
                    yield from (class_value for class_value in _class_values(value) if _class_module(class_value) is not None)
    if isinstance(obj, type):
        for base in obj.__mro__:
            for member in vars(base).values() if base is not object else ():
                if isinstance(member, type):
                    yield member
                else:
                    yield from _class_values(_unwrap_descriptor(member), seen)


def _mark_signature(marks):
    return [(mark.name, _snapshot(mark.args), _snapshot(mark.kwargs)) for mark in marks if mark.name in {"skip", "skipif", "xfail"}]


def _snapshot(value, seen=None):
    if isinstance(value, (str, int, float, bool, bytes, type(None), MethodDescriptorType, ClassMethodDescriptorType)):
        return value
    if isinstance(value, (FunctionType, MethodType, partial)):
        return callable_signature(value)
    if isinstance(value, type):
        return _class_snapshot(value, seen)
    seen = set() if seen is None else seen
    if id(value) in seen:
        return type(value).__qualname__, "<cycle>"
    seen.add(id(value))
    if isinstance(value, dict):
        return type(value).__name__, tuple((_snapshot(key, seen), _snapshot(item, seen)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return type(value).__name__, tuple(_snapshot(item, seen) for item in value)
    if isinstance(value, (set, frozenset)):
        return type(value).__name__, sorted((_snapshot(item, seen) for item in value), key=repr)
    attributes = dict(vars(value)) if hasattr(value, "__dict__") else {}
    for base in type(value).__mro__:
        slots = getattr(base, "__slots__", ())
        for name in (slots,) if isinstance(slots, str) else slots:
            if name not in {"__dict__", "__weakref__"} and hasattr(value, name):
                attributes[name] = getattr(value, name)
    if _class_module(type(value)) is not None:
        return _instance_type_snapshot(type(value), seen), tuple(sorted((name, _snapshot(item, seen)) for name, item in attributes.items()))
    if attributes:
        return type(value).__qualname__, tuple(sorted((name, _snapshot(item, seen)) for name, item in attributes.items()))
    return object()  # Unknown values must not silently compare equal after reload.


def _class_attribute_names(code: CodeType, cls, instance=None):
    instance = code.co_varnames[0] if instance is None and code.co_varnames else instance or "self"
    instances = {instance}
    constants = {}
    with HMR_CONTEXT.untrack():
        class_names = {name for name, value in _class_namespace(cls).items() if value is cls}
    previous = None
    instructions = list(get_instructions(code))
    for index, instruction in enumerate(instructions):
        if instruction.opname == "LOAD_SUPER_ATTR":
            if isinstance(instruction.argval, str):
                yield instruction.argval
            else:
                yield from (name for name in instruction.argval if isinstance(name, str))
        if instruction.opname.startswith("STORE_") and previous is not None and previous.opname == "LOAD_CONST" and isinstance(previous.argval, str):
            for name in instruction.argval if isinstance(instruction.argval, tuple) else (instruction.argval,):
                constants[name] = previous.argval
        if instruction.opname == "LOAD_CONST" and isinstance(instruction.argval, str):
            names = (instruction.argval,)
        elif isinstance(instruction.argval, tuple):
            names = tuple(constants.get(name) for name in instruction.argval)
        else:
            names = (
                (constants.get(instruction.argval),)
                if instruction.opname != "LOAD_GLOBAL"
                or not any(item.opname in {"LOAD_GLOBAL", "LOAD_NAME"} and item.argval in {"getattr", "vars", "getattribute"} for item in instructions[max(0, index - 3) : index])
                else (constants.get(instruction.argval, "*"),)
            )
        for name in names:
            if not isinstance(name, str):
                continue
            if not (instruction.opname == "LOAD_CONST" or instruction.opname.startswith("LOAD_FAST") or instruction.opname == "LOAD_DEREF" or instruction.opname in {"LOAD_GLOBAL", "LOAD_NAME"}):
                continue
            previous_instructions = instructions[max(0, index - 3) : index]
            if any(item.opname in {"LOAD_GLOBAL", "LOAD_NAME"} and item.argval in {"getattr", "vars", "getattribute"} for item in previous_instructions) or (
                previous is not None and (previous.opname == "LOAD_ATTR" and previous.argval == "__dict__")
            ):
                yield name
        if instruction.opname.startswith("STORE_") and any(
            (item.opname in {"LOAD_GLOBAL", "LOAD_NAME"} and item.argval == cls.__name__) or (item.opname.startswith("LOAD_FAST") and item.argval in instances)
            for item in instructions[max(0, index - 4) : index]
        ):
            instances.update(instruction.argval if isinstance(instruction.argval, tuple) else (instruction.argval,))
        if (
            instruction.opname in {"LOAD_ATTR", "LOAD_METHOD"}
            and previous is not None
            and (
                ((previous.opname.startswith("LOAD_FAST") or previous.opname.startswith("STORE_FAST") or previous.opname == "LOAD_DEREF") and previous.argval in instances)
                or (previous.opname == "LOAD_FAST" and previous.argval in instances)
                or (previous.opname.startswith("STORE_FAST") and set(previous.argval if isinstance(previous.argval, tuple) else (previous.argval,)) & instances)
                or (previous.opname in {"LOAD_GLOBAL", "LOAD_NAME"} and previous.argval in class_names)
                or (previous.opname == "LOAD_ATTR" and previous.argval == "__class__")
                or (previous.opname == "CALL" and any(item.opname in {"LOAD_GLOBAL", "LOAD_NAME"} and item.argval == "type" for item in instructions[max(0, index - 3) : index]))
                or (previous.opname == "CALL" and any(item.opname in {"LOAD_GLOBAL", "LOAD_NAME"} and item.argval == "super" for item in instructions[max(0, index - 3) : index]))
            )
        ):
            yield instruction.argval
        previous = instruction
    for value in code.co_consts:
        if isinstance(value, CodeType):
            yield from _class_attribute_names(value, cls, instance)


def _implicit_dunder_names(code: CodeType):
    comparisons = {"==": "__eq__", "!=": "__ne__", "<": "__lt__", "<=": "__le__", ">": "__gt__", ">=": "__ge__"}
    binary = {"+": "add", "-": "sub", "*": "mul", "@": "matmul", "/": "truediv", "//": "floordiv", "%": "mod", "**": "pow", "<<": "lshift", ">>": "rshift", "&": "and", "|": "or", "^": "xor"}
    operations = {
        "BINARY_SUBSCR": "__getitem__",
        "GET_ITER": "__iter__",
        "GET_LEN": "__len__",
        "CONTAINS_OP": "__contains__",
        "UNARY_NOT": "__bool__",
        "TO_BOOL": "__bool__",
        "STORE_ATTR": "__setattr__",
        "DELETE_ATTR": "__delattr__",
        "STORE_SUBSCR": "__setitem__",
        "DELETE_SUBSCR": "__delitem__",
        "UNARY_INVERT": "__invert__",
        "UNARY_NEGATIVE": "__neg__",
        "UNARY_POSITIVE": "__pos__",
    }
    for instruction in get_instructions(code):
        if instruction.opname == "COMPARE_OP" and (operator := instruction.argrepr.removeprefix("bool(").removesuffix(")")) in comparisons:
            yield comparisons[operator]
        if instruction.opname in operations:
            yield operations[instruction.opname]
        if instruction.opname == "BINARY_OP" and instruction.argrepr == "[]":
            yield "__getitem__"
        if instruction.opname == "BINARY_OP" and (operator := instruction.argrepr.removesuffix("=")) in binary:
            yield from (f"__{binary[operator]}__", f"__r{binary[operator]}__", f"__i{binary[operator]}__")
        if instruction.opname == "CALL":
            yield "__call__"
        if instruction.opname == "LOAD_SPECIAL":
            yield instruction.argrepr
        if instruction.opname in {"BEFORE_WITH", "BEFORE_ASYNC_WITH"}:
            yield from ("__enter__", "__exit__") if instruction.opname == "BEFORE_WITH" else ("__aenter__", "__aexit__")
    for value in code.co_consts:
        if isinstance(value, CodeType):
            yield from _implicit_dunder_names(value)


def _reachable_class_members(cls, obj):
    attributes, helpers, seen = set(), [], set()
    # Iterating builtins such as list(self) do not expose GET_ITER to the caller's bytecode.
    implicit = {"__init__", "__new__", "__bool__", "__len__", "__iter__", "__setattr__", "__getattribute__", "__getattr__", "__str__", "__repr__", "__hash__", "__format__"}
    pending = [obj, *(value for name in implicit if (value := _unwrap_descriptor(getattr_static(cls, name, None))) is not None and _is_callable(value))]
    attributes.update(implicit)
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        helpers.append(value)
        for func in _callable_chain(value):
            if not isinstance(func, FunctionType):
                continue
            attributes_found = set(_class_attribute_names(func.__code__, cls))
            names = attributes_found | set(_implicit_dunder_names(func.__code__))
            if attributes_found:
                names |= {"__getattr__", "__getattribute__"}
            names = {name for name in names if isinstance(name, str)}
            for name in names:
                attributes.add(name)
                if (base := next((base for base in cls.__mro__ if name in vars(base)), None)) is not None and _is_callable(helper := _unwrap_descriptor(vars(base)[name])):
                    pending.append(helper)
    return attributes, helpers


def track_callable_globals(obj, seen=None, exclude=None):
    seen = set() if seen is None else seen
    if id(obj) in seen or obj is exclude:
        return
    seen.add(id(obj))
    if isinstance(obj, type):
        for base in obj.__mro__:
            for member in vars(base).values():
                track_callable_globals(_unwrap_descriptor(member), seen, exclude)
        return
    for value in _reachable_classes(obj):
        if id(value) in seen or value is exclude:
            continue
        class_seen = seen
        class_seen.add(id(value))
        for base in value.__mro__:
            for member in vars(base).values():
                track_callable_globals(_unwrap_descriptor(member), class_seen, exclude)
    for target in _callable_chain(obj):
        if not isinstance(target, FunctionType) or not (module := ReactiveModule.instances.get(Path(target.__code__.co_filename).resolve())):
            continue
        names = tuple(set(_global_names(target.__code__)) - set(target.__code__.co_freevars))
        track_global_names(module, (name for name in names if not _is_callable(vars(module).get(name)) and not isinstance(vars(module).get(name), type)))
        for name in names:
            if _is_callable(value := vars(module).get(name)):
                track_callable_globals(value, seen, exclude)
        for _, value in _closure_items(target):
            if _is_callable(value):
                track_callable_globals(value, seen, exclude)


@dataclass(frozen=True)
class TestRef:
    module: str
    name: str
    method: str | None = None
    fixture_values: Callable = lambda _: {}

    @property
    def nodeid(self):
        return f"{self.module}::{self.name}" + (f"::{self.method}" if self.method else "")

    def resolve(self):
        obj = getattr(import_module(self.module), self.name)
        if name := self.method:
            method = getattr(obj, name)
            if isfunction(getattr_static(obj, name)):
                method = MethodType(method, obj)  # Expose the bound signature without constructing an instance until the test runs.

            @wraps(method)
            def run_method(*args, **kwargs):
                return getattr(obj(), name)(*args, **kwargs)

            return run_method
        if not hasattr(obj, "__qualname__"):
            func = update_wrapper(partial(obj), obj)
            func.__module__, func.__qualname__ = self.module, self.name
            return func
        return obj

    def signature(self):
        with HMR_CONTEXT.untrack():
            cls = getattr(import_module(self.module), self.name)
            obj = cls
            attributes = None
            if self.method:
                obj = getattr(obj, self.method)
                attributes, _ = _reachable_class_members(cls, obj)
            fixture_values = self.fixture_values(self.resolve() if self.method else obj)
            fixtures = tuple((name, callable_signature(fixture)) for name, fixture in fixture_values.items())
            marks = _mark_signature(getattr(obj, "pytestmark", []))
            helpers = _reachable_class_members(cls, obj)[1] if self.method else []
            dependencies = [obj, *helpers, *fixture_values.values()]
            classes = tuple(_referenced_class_signatures(dependency, cls) for dependency in dependencies)
            method = (type(getattr_static(cls, self.method)), tuple(_class_dependencies(cls, attributes))) if self.method else ()
            return callable_signature(obj), fixtures, marks, classes, method

    def track_globals(self, func):
        cls = None
        if self.method:
            module = import_module(self.module)
            cls = module.__dict__[self.name] if isinstance(module, ReactiveModule) else getattr(module, self.name)
        track_callable_globals(func, exclude=cls)
        if self.method:
            assert cls is not None
            _, helpers = _reachable_class_members(cls, func)
            for helper in helpers:
                track_callable_globals(helper, exclude=cls)
            for helper in [func, *helpers]:
                for target in _callable_chain(helper):
                    if isinstance(target, FunctionType):
                        for name in _class_attribute_names(target.__code__, cls):
                            if (base := next((base for base in cls.__mro__ if name in vars(base)), None)) is not None:
                                for value in _class_values(vars(base)[name]):
                                    track_callable_globals(value, set(), cls)
        try:
            fixtures = self.fixture_values(func)
        except Exception:
            # Signature inspection failed during collection. Let the runner report the error for this test.
            return
        for fixture in fixtures.values():
            track_callable_globals(fixture)


def collect_module(module_name: str, fixture_values=lambda _: {}):
    module = import_module(module_name)
    if isinstance(module, ReactiveModule):
        load(module)
        names = ReactiveModule.__dir__(module)
    else:
        names = vars(module)
    for name in names:
        if name.startswith("test") and callable(getattr(module, name)):
            yield TestRef(module_name, name, fixture_values=fixture_values)
        elif name.startswith("Test") and isclass(obj := getattr(module, name)):
            for method_name in dir(obj):
                if method_name.startswith("test") and callable(getattr(obj, method_name)):
                    yield TestRef(module_name, name, method_name, fixture_values)


class ReactiveCollector:
    def __init__(self, run: Callable[[Callable[[], Any]], Any], fixture_values=lambda _: {}):
        self.run = run
        self.fixture_values = fixture_values
        self.tests: dict[str, Derived] = {}
        self.signatures = {}

    def update(self, refs):
        discovered = {ref.nodeid: ref for ref in refs}
        for nodeid in self.tests.keys() - discovered.keys():
            self.tests.pop(nodeid).dispose()
            self.signatures.pop(nodeid)
        for nodeid, ref in discovered.items():
            try:
                signature = ref.signature()
                changed = nodeid in self.tests and self.signatures[nodeid] != signature
            except Exception:
                # Reading annotations and comparing defaults can run user code. Rerun this test if comparison fails.
                signature = object()
                changed = nodeid in self.tests
            if changed:
                self.tests[nodeid].invalidate()
            self.signatures[nodeid] = signature
            if nodeid not in self.tests:
                self.tests[nodeid] = self.make_test(ref)
                yield self.tests[nodeid]

    def make_test(self, ref: TestRef):
        @derived(check_equality=False, context=HMR_CONTEXT)
        def test():
            with HMR_CONTEXT.untrack():  # Replacing a test's function object must not rerun it; only its reactive dependencies should.
                func = ref.resolve()
            ref.track_globals(func)
            self.run(func)

        test.reactivity_loss_strategy = "ignore"  # Tests without reactive globals still have a valid dependency-free body.
        return test
