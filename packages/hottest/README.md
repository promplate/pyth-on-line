# Hottest 🔥

The hottest test framework with [Vitest](https://vitest.dev/guide/features.html)-like Hot Reloading (HMR) development experience!

## Test scheduling

Hottest tracks the reactive values read by each test. On a file-change round, it first settles updates across already imported reactive modules, then runs the affected tests once each in collection order. This includes imported modules that no test currently reads directly, so their module-level side effects are applied before testing. It can also settle dormant module loaders dirtied by an earlier runtime write.

Fixture setup, test bodies, and teardown can write reactive state without scheduling another test attempt. Application effects still respond to those writes. The temporary subscription used to settle imported modules is removed before testing, preserving normal lazy module evaluation during test execution. File changes received by the watcher are handled in the next round.

The report shows the last completed result for every collected test. Results reused from an earlier round are marked `cached`, so an unaffected failure remains visible when another test reruns. Reload/import errors are reported separately; these cached results describe previous executions, not validation of a failed source update.
