# <img src="docs/assets/logo.png" alt="" height="80" align="absbottom"> Switchyard

A dashboard for your coding agents, running on your own machine.

One page shows your Claude Code sessions (and which ones are waiting for you), your tracker's tasks, your open pull requests with their checks, and how much of your Claude and Codex plan you've used. Open a session to use its terminal in the page (sessions started with `claude --bg`) or to read its conversation. You can also ask it questions, like "which tasks are in review, and do any of their PRs fail checks?"

Switchyard uses your existing subscriptions: no API keys, and it never reads your logins. It is plain Python with no dependencies. Plane is the supported tracker; others can be added with a small adapter.

Next: starting an agent on a task from the page, ending in a pull request for you to review.

## Install

You need Linux or WSL, Python 3.11+, `git`, and `gh` and `claude` signed in.

```bash
pipx install "git+https://github.com/andkii/switchyard@main"
switchyard init      # writes your config
switchyard doctor    # checks your setup
switchyard serve     # starts the dashboard
```

Open the link `serve` prints once. After that, `http://127.0.0.1:8790/` is enough. For another browser, `switchyard url` prints the full link.

For Plane, declare `env = ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"]` and `secrets = ["PLANE_API_KEY"]` in `[trackers.plane]` and enter the three values under Settings in the page (stored in `<state_dir>/credentials.json`, mode 0600), or set them where `serve` runs: a value stored on the page wins. The rest of the config can be edited on the same page: changes are saved to `<state_dir>/settings.json` over your file (which is never written) and applied by `Restart now`.

To run it in the background, use `switchyard service install` (needs systemd).

To use Switchyard's data in your own Claude Code: `claude mcp add switchyard -- switchyard mcp`.

## More

- Design and settings: [`docs/designs/switchyard.md`](docs/designs/switchyard.md)
- Changes: [`CHANGELOG.md`](CHANGELOG.md)
- The rules its agents follow: [eng-laws](https://github.com/andkii/eng-laws)
- Tests: `python3 -m unittest discover -s tests`
- Git hooks (refuse a push to, and a commit on, `main`): `git config core.hooksPath .githooks`. Switchyard refuses to start a run in a repository without a `core.hooksPath`.
