"""switchyard serve | mcp | init | doctor | selftest | url | service install   (design section 9.6, 10)"""
import argparse
import sys

from .configuration import config as config_module
from .cli import doctor, service
from .core import endpoint
from .configuration import init, settings, setup
from .agents import mcp, selftest
from .runs.collector import Collector
from .web import serve


def main(argv=None):
    parser = argparse.ArgumentParser(prog="switchyard")
    commands = parser.add_subparsers(dest="command", required=True)
    config_help = f"path of switchyard.toml (default {config_module.DEFAULT_PATH})"
    for name, text in (("serve", "run the dashboard on 127.0.0.1"),
                       ("mcp", "MCP server on stdio for a running serve"),
                       ("init", "write a new config from a few questions"),
                       ("doctor", "check what Switchyard needs, one line each"),
                       ("selftest", "try every blocked action in a scratch repository with a real claude (uses plan turns)"),
                       ("url", "print the page's URL with the token, for a new browser")):
        commands.add_parser(name, help=text).add_argument("--config", default=config_module.DEFAULT_PATH, help=config_help)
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
        print(f"switchyard: invalid config: {err}", file=sys.stderr)
        return 2
    if args.command == "selftest":
        return selftest.run(config)
    if args.command == "url":
        kept = endpoint.read(config.server.state_dir)
        if not kept:
            print(f"switchyard: no endpoint file at {endpoint.path(config.server.state_dir)}: start switchyard serve",
                  file=sys.stderr)
            return 1
        print(f"{kept['url']}/#{kept['token']}")
        return 0
    try:
        serve(config, Collector(config), args.config, merged, setup=setup_mode, draft_error=draft_error)
    except OSError as err:
        print(f"switchyard: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
