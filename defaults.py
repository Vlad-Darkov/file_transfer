# Saved default arguments (--set_defaults) and positional argument order (--set_format)
# of "send" and "receive".
# They are kept in the settings store of the system, so this program edits no files itself:
#   Windows: the registry    macOS: "defaults"    Linux: "dconf"

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys

NO_DEFAULTS = "FITR_NO_DEFAULTS"  # Set this environment variable to ignore the saved defaults
KEEP = "-"  # Given instead of a positional argument, or left out at the end: use the saved one

REGISTRY_KEY = r"Software\fitr"
MACOS_DOMAIN = "fitr"
DCONF_PATH = "/fitr/"

LETTERS = {"global_dir": "g", "relative_path": "r", "host": "o"}  # The names used in --set_format


def _tool(*command: str) -> subprocess.CompletedProcess:
    if not shutil.which(command[0]):
        raise OSError(f"the \"{command[0]}\" program is not installed")

    return subprocess.run(command, capture_output=True, text=True, timeout=10)


def _check(result: subprocess.CompletedProcess):
    if result.returncode:
        raise OSError(result.stderr.strip() or f"\"{result.args[0]}\" failed")


def _read(command: str) -> str | None:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
                return winreg.QueryValueEx(key, command)[0]
        except FileNotFoundError:
            return None

    if sys.platform == "darwin":
        result = _tool("defaults", "read", MACOS_DOMAIN, command)
    else:
        result = _tool("dconf", "read", DCONF_PATH + command)

    # Base64, so that neither tool has anything to quote or escape
    text = result.stdout.strip().strip("'")
    return base64.b64decode(text).decode() if result.returncode == 0 and text else None


def _write(command: str, text: str | None):
    """Store the text for a command, or remove it if the text is None."""

    if sys.platform == "win32":
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
            if text is not None:
                winreg.SetValueEx(key, command, 0, winreg.REG_SZ, text)
                return

            try:
                winreg.DeleteValue(key, command)
            except FileNotFoundError:
                pass

        return

    encoded = None if text is None else base64.b64encode(text.encode()).decode()

    if sys.platform == "darwin":
        if encoded is not None:
            _check(_tool("defaults", "write", MACOS_DOMAIN, command, "-string", encoded))
        else:
            _tool("defaults", "delete", MACOS_DOMAIN, command)  # Fails if there is nothing, which is fine
    elif encoded is not None:
        _check(_tool("dconf", "write", DCONF_PATH + command, f"'{encoded}'"))
    else:
        _check(_tool("dconf", "reset", DCONF_PATH + command))


def load(command: str) -> dict:
    """The saved arguments of a command. Empty if there are none or they can't be read."""

    if os.environ.get(NO_DEFAULTS):
        return {}

    try:
        saved = json.loads(_read(command) or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}

    return saved if isinstance(saved, dict) else {}


def load_order(command: str, names: list[str]) -> list[str]:
    """The names of the positional arguments in the saved order, or as given if none is saved."""

    if os.environ.get(NO_DEFAULTS):
        return names

    try:
        letters = (_read(f"{command}_format") or "").split()
    except (OSError, ValueError, subprocess.SubprocessError):
        return names

    by_letter = {LETTERS[name]: name for name in names}

    if sorted(letters) != sorted(by_letter):
        return names

    return [by_letter[letter] for letter in letters]


def add_arguments(
    parser: argparse.ArgumentParser,
    command: str,
    positionals: dict[str, str],
    options: dict[str, object]
):
    """Add the positional arguments, --set_defaults and --set_format.

    positionals maps each name to its help, in the standard order. options maps each option's name to its
    built-in value.
    The options themselves are added by the caller, with default=None.
    """

    standard = " ".join(LETTERS[name] for name in positionals)
    order = load_order(command, list(positionals))
    names = " ".join(order)
    parser.usage = f"%(prog)s [options] {names}"
    parser.add_argument(
        "values",
        nargs="*",
        metavar=names,
        help="; ".join(f"{name}: {positionals[name]}" for name in order)
    )
    parser.add_argument(
        "--set_defaults",
        "--set-defaults",
        action="store_true",
        help=f"don't {command}, but save the arguments given here as defaults. They replace the ones saved "
             f"before, so with no arguments the defaults are cleared. Use \"{KEEP}\" to skip a positional one. "
             f"Later, \"{KEEP}\" or leaving it out at the end of the line uses the saved value"
    )
    letters = ", ".join(f"{LETTERS[name]} = {name}" for name in positionals)
    parser.add_argument(
        "--set_format",
        nargs="*",
        metavar="LETTER",
        help=f"don't {command}, but save the order of the positional arguments: {letters}. "
             f"The standard order is \"{standard}\", and no letters brings it back"
    )
    parser.set_defaults(
        default_command=command,
        positionals=order,
        options=options,
        arg_parser=parser
    )


def parse_args(parser: argparse.ArgumentParser, argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line and fill what was left out from the saved defaults."""

    args, extras = parser.parse_known_args(argv)

    if not hasattr(args, "default_command"):  # A command without defaults
        if extras:
            parser.error(f"unrecognized arguments: {' '.join(extras)}")
        return args

    # argparse leaves over the positional arguments that come after an option
    end = extras.index("--") if "--" in extras else len(extras)
    unknown = [extra for extra in extras[:end] if extra.startswith("-") and extra != KEEP]

    if unknown:
        args.arg_parser.error(f"unrecognized arguments: {' '.join(unknown)}")

    args.values = args.values + extras[:end] + extras[end + 1:]

    if len(args.values) > len(args.positionals):
        args.arg_parser.error(f"unrecognized arguments: {' '.join(args.values[len(args.positionals):])}")

    if args.set_format is not None:
        others = args.values or args.set_defaults or any(getattr(args, name) is not None for name in args.options)

        if others:
            args.arg_parser.error("--set_format can't be combined with other arguments")
    elif not args.set_defaults:
        _fill(args)

    return args


def _fill(args: argparse.Namespace):
    saved = load(args.default_command)
    names = args.positionals
    literal = bool(os.environ.get(NO_DEFAULTS))  # Then "-" is an ordinary name

    # In order. The ones left out at the end of the line are the same as "-": the saved value is used
    given = {name: value for name, value in zip(names, args.values) if value != KEEP or literal}
    merged = {**saved, **given}
    required = [name for name in names if name not in merged]

    if required:
        args.arg_parser.error(
            f"the following arguments are required: {', '.join(required)} (or save them with --set_defaults)"
        )

    for name in names:
        setattr(args, name, merged[name])

    for name, builtin in args.options.items():
        if getattr(args, name) is None:
            setattr(args, name, saved.get(name, builtin))


def save(args: argparse.Namespace) -> int | None:
    """Do --set_defaults or --set_format and return the exit code. None if neither was given."""

    if args.set_format is not None:
        return _save_format(args)

    if args.set_defaults:
        return _save_defaults(args)

    return None


def _save_format(args: argparse.Namespace) -> int:
    command = args.default_command
    letters = " ".join(args.set_format).split()  # Quoted as one string or not
    allowed = sorted(LETTERS[name] for name in args.positionals)

    if letters and sorted(letters) != allowed:
        args.arg_parser.error(f"the format needs each of these once, separated by spaces: {' '.join(allowed)}")

    try:
        _write(f"{command}_format", " ".join(letters) or None)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"Could not save the format: {e}")
        return 1

    if not letters:
        print(f"\"{command}\" uses the standard order again.")
        return 0

    by_letter = {LETTERS[name]: name for name in args.positionals}
    print(f"Saved the order of \"{command}\": {' '.join(by_letter[letter] for letter in letters)}")
    return 0


def _save_defaults(args: argparse.Namespace) -> int:
    saved = {name: value for name, value in zip(args.positionals, args.values) if value != KEEP}
    saved.update({name: getattr(args, name) for name in args.options if getattr(args, name) is not None})

    if "global_dir" in saved:  # Must mean the same directory wherever the command is run later
        saved["global_dir"] = os.path.abspath(saved["global_dir"])

    command = args.default_command

    try:
        _write(command, json.dumps(saved) if saved else None)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"Could not save the defaults: {e}")
        return 1

    if not saved:
        print(f"Cleared the defaults of \"{command}\".")
        return 0

    print(f"Saved the defaults of \"{command}\":")

    for name, value in saved.items():
        print(f"  {name}: {value}")

    return 0
