# The "fitr" command: fitr send, fitr receive, fitr update
import argparse
import sys

import defaults
import receiver
import sender
import update


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fitr", description="Send files and folders between two machines.")
    version = f"fitr app version {sender.APP_VERSION}, protocol version {sender.PROTOCOL_VERSION}"
    parser.add_argument("--version", action="version", version=version)
    commands = parser.add_subparsers(dest="command", required=True)

    for name, aliases, module, summary in (
        ("send", ["s"], sender, "send a file or folder"),
        ("receive", ["r", "recv"], receiver, "receive a file or folder"),
        ("update", [], update, "get the newest fitr from the download server"),
    ):
        description = summary.capitalize() + "."

        if aliases:
            description += f" Short: {', '.join(f'fitr {alias}' for alias in aliases)}"

        subparser = commands.add_parser(name, aliases=aliases, help=summary, description=description)
        subparser.add_argument("--version", action="version", version=version)
        module.add_arguments(subparser)
        subparser.set_defaults(run=module.run)

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = defaults.parse_args(_build_parser(), argv)

    if args.command != "update":
        exit_code = update.auto_update(argv, quiet=args.nolog)

        if exit_code is not None:  # The updated program has already done the work
            return exit_code

    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
