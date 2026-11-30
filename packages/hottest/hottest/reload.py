from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import override

from ._vendored_reactivity.hmr.core import HMR_CONTEXT, ErrorFilter, get_module_loaders
from ._vendored_reactivity.hmr.fs import notify
from ._vendored_reactivity.primitives import BaseComputation, Batch, Derived, Effect, _pulled


class ReloadCycleError(RuntimeError):
    pass


class ReloadBatch(Batch):
    # Nested explicit batches belong to the same source-update transaction.
    capture_nested = True

    def __init__(self, error_filter: ErrorFilter):
        super().__init__(context=HMR_CONTEXT)
        self.error_filter = error_filter
        self.executions: Counter[BaseComputation] = Counter()

    @override
    def schedule(self, callbacks: Iterable[BaseComputation]):
        for computation in callbacks:
            if isinstance(computation, Derived):
                # An import can pull another changed module before its queued turn.
                # Mark it dirty now, then avoid invalidating it a second time later.
                computation.dirty = True
            self.callbacks.add(computation)

    def has_pending_upstream(self, computation: BaseComputation):
        seen: set[object] = {computation}
        dependencies = list(computation.dependencies)
        while dependencies:
            dependency = dependencies.pop()
            if dependency in seen:
                continue
            seen.add(dependency)
            if dependency in self.callbacks:
                return True
            if isinstance(dependency, BaseComputation):
                dependencies.extend(dependency.dependencies)
        return False

    @override
    def flush(self):
        while self.callbacks:
            # Follow the whole dependency chain, including Name -> module loader.
            # A short import path must not outrun a longer path into the same module.
            computation = next((item for item in self.callbacks if not self.has_pending_upstream(item)), next(iter(self.callbacks)))
            self.callbacks.remove(computation)
            if isinstance(computation, Derived):
                if not computation.dirty or not _pulled(computation):
                    continue
            elif self.executions[computation]:
                continue  # Preserve the normal batch's once-per-effect behavior.
            self.executions[computation] += 1
            if self.executions[computation] > 100:
                self.callbacks.clear()
                msg = "Source updates did not settle after 100 executions of one computation; tests will wait for the next file change."
                raise ReloadCycleError(msg)
            # One broken module must not discard the rest of this file-change batch.
            with self.error_filter:
                if isinstance(computation, Derived):
                    computation()
                else:
                    computation.trigger()


def reload_sources(files: set[Path], error_filter: ErrorFilter):
    def track_loaders():
        for loader in get_module_loaders().values():
            loader.track()

    observer = Effect(track_loaders, call_immediately=False, context=HMR_CONTEXT)
    observer.reactivity_loss_strategy = "ignore"  # An empty suite has no modules.
    batch = ReloadBatch(error_filter)
    try:
        with observer, batch:
            # Subscribing must not evaluate a dirty module before source invalidation.
            observer()
            loaders = get_module_loaders()
            batch.schedule(loader for path, loader in loaders.items() if path in files or loader.dirty)
            for path in files - loaders.keys():
                notify(path)
            while True:
                batch.flush()
                # A reload can import more modules. Include their pending changes
                # before releasing the temporary subscriptions and running tests.
                observer()
                dirty = [loader for loader in get_module_loaders().values() if loader.dirty]
                if not dirty:
                    break
                batch.schedule(dirty)
    except ReloadCycleError:
        with error_filter:
            raise
        return False
    return True
