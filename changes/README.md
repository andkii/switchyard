# One file per change

Each change writes its changelog entry to its own file here, so that two branches under way at the same time do not conflict in [`CHANGELOG.md`](../CHANGELOG.md).

## File name

`changes/<ticket key>.md`, for example `changes/SWYD-65.md`. A change without a ticket uses `changes/<slug>.md`, a short name for the change.

## What a file holds

The entry as it would have stood under "Unreleased" in `CHANGELOG.md`: a list item that begins with `- `, with no heading above it. A test fails on an empty file and on one that does not begin with `- `.

## At a release

By hand; there is no script.

1. In `CHANGELOG.md`, add the heading of the release.
2. Move under it the entry of every file here and the entries that are still under "Unreleased".
3. Delete the files here, except this README.
4. Commit these together.
