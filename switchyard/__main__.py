"""switchyard serve | mcp | init | doctor | selftest | url | events | runs | service install   (design section 9.6, 10)"""
import argparse
import socket
import sys

from .configuration import config as config_module
from .cli import doctor, history, service
from .core import endpoint, logs
from .configuration import init, settings, setup
from .agents import mcp, selftest
from .runs.collector import Collector
from .runs.store import EVENT_KINDS, OUTCOMES
from .web import serve


def main(argv=None):
    parser = argparse.ArgumentParser(prog="switchyard")
    commands = parser.add_subparsers(dest="command", required=True)
    config_help = f"path of switchyard.toml (default {config_module.DEFAULT_PATH})"
    for name, text in (("serve", "run the dashboard (127.0.0.1 unless [server] local_network is on)"),
                       ("mcp", "MCP server on stdio for a running serve"),
                       ("init", "write a new config from a few questions"),
                       ("doctor", "check what Switchyard needs, one line each"),
                       ("selftest", "try every blocked action in a scratch repository with a real claude (uses plan turns)"),
                       ("url", "print the page's URL with the token, for a new browser")):
        commands.add_parser(name, help=text).add_argument("--config", default=config_module.DEFAULT_PATH, help=config_help)
    events_parser = commands.add_parser("events", help="print the recorded events, newest first (the server need not run)")
    runs_parser = commands.add_parser("runs", help="print the recorded runs, newest first (the server need not run)")
    for listing, limit in ((events_parser, 50), (runs_parser, 20)):
        listing.add_argument("--config", default=config_module.DEFAULT_PATH, help=config_help)
        listing.add_argument("--task", metavar="KEY", help="only this task")
        listing.add_argument("--since", type=history.when, metavar="WHEN",
                             help="only since then: 30m, 2h, 7d, 2026-12-18 or 2026-12-18T10:00 (local time)")
        listing.add_argument("--limit", type=history.limit, default=limit, metavar="N", help=f"at most N, 1 or more (default {limit}, at most 500)")
        listing.add_argument("--json", action="store_true", help="one JSON object per line")
    events_parser.add_argument("--run", type=history.run_id, metavar="ID", help="only this run: its id or the first 4 or more digits of it")
    events_parser.add_argument("--kind", action="append", choices=sorted(EVENT_KINDS), metavar="KIND", help="only this kind of event; may be repeated")
    events_parser.add_argument("--errors", action="store_true", help="only events of level error")
    runs_parser.add_argument("--project", metavar="ID", help="only this project")
    runs_parser.add_argument("--outcome", choices=[*OUTCOMES, "running", "waiting"], metavar="NAME", help="only this outcome, or running or waiting")
    service_parser = commands.add_parser("service", help="write a systemd user service (action: install)")
    service_parser.add_argument("action", choices=["install"])
    service_parser.add_argument("--config", default=config_module.DEFAULT_PATH, help=config_help)
    args = parser.parse_args(argv)

    if args.command == "mcp":
        mcp.config_path = args.config
        mcp.main()
        return 0
    if args.command == "init":
        return init.run(args.config)
    if args.command == "doctor":
        return doctor.run(args.config)
    if args.command == "service":
        return service.install(args.config)
    setup_mode, draft_error = False, None
    try:
        merged = config_module.load_layers(args.config)[2]
        try:
            config = config_module.parse(merged)
        except config_module.Incomplete:           # nothing is wrong, something is not set yet: the page sets it up (5C.3)
            if args.command == "serve":
                state_dir = config_module.parse_server(merged.get("server", {})).state_dir
                try:
                    config = config_module.parse_partial(settings.merge(merged, setup.read_draft(state_dir)))
                except config_module.ConfigError as err:      # the page is the only place to fix setup: it opens and says so
                    draft_error = str(err)
                    config = config_module.parse_partial(merged)
                setup_mode = True
            elif args.command == "url":
                config = config_module.parse_partial(merged)
            else:
                print(f"switchyard {args.command}: not set up yet: run `switchyard serve` and open the page", file=sys.stderr)
                return 1
    except config_module.ConfigError as err:
        if args.command == "serve":
            logs.logger("web").error(f"switchyard: invalid config: {err}")     # not `print`, as for an OSError below
        else:
            print(f"switchyard: invalid config: {err}", file=sys.stderr)
        return 2
    if args.command == "selftest":
        return selftest.run(config)
    if args.command == "events":
        return history.events(config.server.state_dir, args)
    if args.command == "runs":
        return history.runs(config.server.state_dir, args)
    if args.command == "url":
        kept = endpoint.read(config.server.state_dir)
        if not kept:
            print(f"switchyard: no endpoint file at {endpoint.path(config.server.state_dir)}: start switchyard serve",
                  file=sys.stderr)
            return 1
        print(f"{kept['url']}/#{kept['token']}")
        if config.server.public_origin:
            print(f"{config.server.public_origin}/#{kept['token']}")
        if config.server.local_network:          # the loopback link above is no use on another device
            port = kept["url"].rsplit(":", 1)[1]
            print(f"http://{socket.gethostname()}:{port}/#{kept['token']}")
        return 0
    try:
        serve(config, Collector(config), args.config, merged, setup=setup_mode, draft_error=draft_error)
    except OSError as err:
        logs.logger("web").error(f"switchyard: {err}")     # not `print`: a full stderr nobody reads would keep the process
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
