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

    def __init__(self, error_filter: ErrorFilter, deferred: set[BaseComputation]):
        super().__init__(context=HMR_CONTEXT)
        self.error_filter = error_filter
        self.executions: Counter[BaseComputation] = Counter()
        self.deferred = deferred
        self.resumed = set(deferred)
        self.cycle_error: ReloadCycleError | None = None

    @override
    def schedule(self, callbacks: Iterable[BaseComputation]):
        for computation in callbacks:
            if isinstance(computation, Derived):
                # An import can pull another changed module before its queued turn.
                # Mark it dirty now, then avoid invalidating it a second time later.
                computation.dirty = True
            self.callbacks.add(computation)

    def has_pending_upstream(self, computation: BaseComputation, active: set[BaseComputation]):
        seen: set[object] = {computation}
        dependencies = list(computation.dependencies)
        while dependencies:
            dependency = dependencies.pop()
            if dependency in seen:
                continue
            seen.add(dependency)
            if dependency in self.callbacks and dependency not in active:
                return True
            if isinstance(dependency, BaseComputation):
                dependencies.extend(dependency.dependencies)
        return False

    @override
    def flush(self):
        triggered = set()
        while self.cycle_error is None and (candidates := self.callbacks - (active := set(self.context.leaf.current_computations))):
            # Follow the whole dependency chain, including Name -> module loader.
            # A short import path must not outrun a longer path into the same module.
            computation = next((item for item in candidates if not self.has_pending_upstream(item, active)), next(iter(candidates)))
            self.callbacks.remove(computation)
            if computation in self.resumed and not computation.dependencies:
                continue  # A reload's dispose hook may have removed deferred work.
            if isinstance(computation, Derived):
                if not computation.dirty or not _pulled(computation):
                    continue
                self.executions[computation] += 1
                if self.executions[computation] > 100:
                    # Preserve every pending notification, including effects and
                    # tests that have not yet reached the runner's pending set.
                    self.deferred.update(self.callbacks)
                    self.deferred.add(computation)
                    self.deferred.update(active)  # Nested flushes interrupt these computations too.
                    self.callbacks.clear()
                    msg = "Source updates did not settle after 100 executions of one computation; tests will wait for the next file change."
                    self.cycle_error = ReloadCycleError(msg)
                    raise self.cycle_error
            elif computation in triggered:
                continue
            triggered.add(computation)
            # One broken module must not discard the rest of this file-change batch.
            try:
                if isinstance(computation, Derived):
                    computation()
                else:
                    computation.trigger()
            except ReloadCycleError:
                raise  # An explicit nested flush can abort the whole source round.
            except BaseException:
                with self.error_filter:
                    raise


def reload_sources(files: set[Path], error_filter: ErrorFilter, deferred: set[BaseComputation]):
    def track_loaders():
        for loader in get_module_loaders().values():
            loader.track()

    observer = Effect(track_loaders, call_immediately=False, context=HMR_CONTEXT)
    observer.reactivity_loss_strategy = "ignore"  # An empty suite has no modules.
    batch = ReloadBatch(error_filter, deferred)
    try:
        with observer, batch:
            # Subscribing must not evaluate a dirty module before source invalidation.
            observer()
            loaders = get_module_loaders()
            batch.schedule(deferred)
            deferred.clear()
            batch.schedule(loader for path, loader in loaders.items() if path in files or loader.dirty)
            for path in files - loaders.keys():
                notify(path)
            while True:
                batch.flush()
                if batch.cycle_error is not None:
                    raise batch.cycle_error  # Source code may have caught a nested cycle error.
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
    finally:
        if batch.cycle_error is not None:
            # Source finally blocks can notify more work while the error unwinds.
            deferred.update(batch.callbacks)
    return True
