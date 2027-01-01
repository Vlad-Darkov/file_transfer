import argparse
import io
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from http.client import HTTPException

SERVER_PORT = 8021
NO_UPDATE = "FITR_NO_UPDATE"  # Set this environment variable to stop automatic updates
UPDATE_ERRORS = (OSError, ValueError, HTTPException)


def program_path() -> str | None:
    """The file of the running built fitr, or None when running from the source files."""

    path = os.path.realpath(sys.argv[0])
    return path if zipfile.is_zipfile(path) else None


def installed_from(path: str) -> str | None:
    """The server address this copy was downloaded from, if it was downloaded."""

    with zipfile.ZipFile(path) as archive:
        return archive.comment.decode(errors="replace") or None


def version_of(path: str) -> str:
    """The app version of a built fitr. Read from the file, as an update replaces it while the old one runs."""

    try:
        with zipfile.ZipFile(path) as archive:
            source = archive.read("sender.py").decode()
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return "unknown"

    match = re.search(r'^APP_VERSION = "([^"]*)"', source, re.MULTILINE)
    return match[1] if match else "unknown"


def update(path: str, address: str, timeout: float) -> bool:
    """Replace the program with the server's build if they differ. Returns True if replaced."""

    address = address.removeprefix("http://").rstrip("/")

    if ":" not in address:
        address = f"{address}:{SERVER_PORT}"

    with open(path, "rb") as f:
        current = f.read()

    name = "fitr.cmd" if current.startswith(b"@") else "fitr"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # The server is local

    with opener.open(f"http://{address}/get/dist/{name}", timeout=timeout) as response:
        latest = response.read()

    if latest == current:
        return False

    if latest[:2] != current[:2] or not zipfile.is_zipfile(io.BytesIO(latest)):
        raise ValueError("The server did not return a fitr program.")

    # Write next to the program and then swap, so that a failure can't leave half a file.
    handle, temp_path = tempfile.mkstemp(dir=os.path.dirname(path))

    try:
        with os.fdopen(handle, "wb") as f:
            f.write(latest)

        os.chmod(temp_path, os.stat(path).st_mode)
        os.replace(temp_path, path)

    finally:
        if os.path.exists(temp_path):  # Still there only if the swap failed
            os.chmod(temp_path, 0o600)  # Windows can't remove a read-only file
            os.remove(temp_path)

    return True


def auto_update(argv: list[str], quiet: bool) -> int | None:
    """Update and run the new version with the same arguments.

    Returns its exit code, or None if the current version should carry on.
    """

    path = program_path()

    if os.environ.get(NO_UPDATE) or not path:
        return None

    address = installed_from(path)

    if not address:
        return None

    try:
        if not update(path, address, timeout=1):
            return None
    except PermissionError:
        if not quiet: print(f"fitr can't update itself: no permission to write {path}")
        return None
    except UPDATE_ERRORS:
        return None

    if not quiet: print(f"fitr was updated to version {version_of(path)}.", flush=True)

    process = subprocess.Popen([sys.executable, path, *argv], env={**os.environ, NO_UPDATE: "1"})

    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:  # The new program gets Ctrl+C too and exits by itself
            pass


def _ask_address() -> str | None:
    try:
        return input("Address of the download server (empty to cancel): ").strip() or None
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Define the arguments of "fitr update"."""

    parser.add_argument("address", nargs="?", help="download server, if it isn't the one fitr came from")


def run(args: argparse.Namespace) -> int:
    path = program_path()

    if not path:
        print("Only the built fitr can update itself.")
        return 1

    address = args.address or installed_from(path) or _ask_address()

    while address:
        try:
            updated = update(path, address, timeout=10)
        except PermissionError:
            print(f"No permission to write {path}")
            return 1
        except UPDATE_ERRORS as e:
            print(f"Could not update from {address}: {e}")

            if args.address:
                break

            address = _ask_address()
            continue

        version = version_of(path)
        print(f"fitr was updated to version {version}." if updated else f"fitr is up to date, version {version}.")
        return 0

    return 1
