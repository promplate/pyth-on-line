# Hottest 🔥

The hottest test framework with [Vitest](https://vitest.dev/guide/features.html)-like Hot Reloading (HMR) development experience!

## Test scheduling

Hottest tracks the reactive values read by each test. On a file-change round, it marks changed module loaders dirty before evaluating them and processes pending upstream dependencies first. It then runs the affected tests once each in collection order. This includes imported modules that no test currently reads directly, so their module-level side effects are applied before testing. It can also settle dormant module loaders dirtied by an earlier runtime write.

Fixture setup, test bodies, and teardown can write reactive state without scheduling another test attempt. Application effects still respond to those writes. The temporary subscription used to settle imported modules is removed before testing, preserving normal lazy module evaluation during test execution. File changes received by the watcher are handled in the next round.

The report shows the last completed result for every collected test. Results reused from an earlier round are marked `cached`, so an unaffected failure remains visible when another test reruns. Reload/import errors are reported separately; these cached results describe previous executions, not validation of a failed source update.

Each module-load error is isolated so other changes in the same batch are still processed. A failed import retains its dependency: repairing the provider retries the interrupted consumer even if the provider restores the same value. If the first import fails before exported names can be read, its inputs temporarily keep the importer subscribed for a retry through normal import. The loader retains the failed module's identity for circular aliases and reactive readers, then releases that recovery reference after a successful import. Registered dispose hooks clean up the failed attempt immediately.

Explicit nested batches flush their own application memo and effect notifications before returning to the module body. They leave older source work queued, and automatically queued module loaders wait for active providers to finish. Explicit reads retain normal pull semantics. Invalidations received during a source computation are preserved so it can run again to settle. If a derived computation exceeds 100 scheduled evaluations in one source round, hottest reports the cycle and defers unfinished source work and test notifications until the next file change. This includes computations interrupted by a nested batch.

`post_reload` hooks run after the test pass. Tests invalidated by those hooks are queued for the next file change, and the report prints the pending count. Each test still executes at most once per file-change round.

Explicit `pytest.fail()`, `pytest.skip()`, and `pytest.xfail()` calls are recorded as `FAIL`, `SKIP`, and `XFAIL` outcomes. Interrupts, cancellation, `SystemExit`, and `pytest.exit()` retain their control-flow behavior.
