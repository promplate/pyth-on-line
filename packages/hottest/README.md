# Hottest 🔥

The hottest test framework with [Vitest](https://vitest.dev/guide/features.html)-like Hot Reloading (HMR) development experience!

## Test runs

Reactive notifications queue tests. After the existing HMR file update, queued tests run once each in collection order. Writes during fixtures, test bodies, or teardown still update application effects but do not schedule additional test attempts.

The report retains each test's last completed result and full failure traceback. Results reused from an earlier round are marked `cached`; they describe that earlier execution, including when a source update fails.

During a test, reading a binding from a failed module keeps the test queued and preserves its cached result. Editing the test can add or remove dependencies normally; unrelated tests continue to run.

The round keeps the order `pre_reload → source update → tests → post_reload`. Tests invalidated by post-reload hooks remain queued for the next file event, and the report shows the pending count.
