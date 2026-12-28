# Approval retry thread crashed the test process (2026-12-28)

CI failed on PR #188 with a unit that ended without a result. Reproduced as a segmentation fault: the approval retry thread was writing while another thread closed the database. `Locked.close` now takes the statement lock, and the approval tests wait for a running retry. The server itself does not call `Store.close`; `doctor`, `events`/`runs` and tests do. Deferred: the CI log cuts a crashed unit to its start and end, so finding which test was running took the full job log.
