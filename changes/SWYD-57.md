### Fixed
- A killed process that was being reaped (state `X` in `/proc/<pid>/stat`) counted as alive. Two kill tests failed now and then because of it (SWYD-57).
