
# Receives the target file or folder from the sender
APP_VERSION = "5.0.0"  # Version of this program
PROTOCOL_VERSION = "5.0.0"  # Version of the transfer format, the same on both sides
HOST_DENIED = "DENIED"
CHUNK_SIZE = 1024 * 1024  # 1 MB
PORT = 12345

# Connection role: "client" connects to the sender, "server" waits for it.
# The sender must use the opposite role.
ROLES = ("server", "client")
DEFAULT_ROLE = "client"
HOST_READY = "READY"  # Sent by a server receiver when it accepts the sender

# What the receiver replies when everything is saved, followed by the number of skipped items
HOST_SAVED = "SAVED"

# What to do with a name that this system can't store
INVALID_NAMES = ("ask", "skip", "default")

# What Windows can't use in a file or folder name, and what the suggested name has instead
WINDOWS_REPLACEMENTS = {
    "<": "-less-",
    ">": "-greater-",
    ":": "-colon-",
    '"': "-quote-",
    "|": "-pipe-",
    "?": "-question-",
    "*": "-asterisk-",
    "\\": "-backslash-",
    **{chr(i): "-control-" for i in range(32)}
}
WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"{device}{n}" for device in ("COM", "LPT") for n in "123456789\u00b9\u00b2\u00b3"}

# Transfer format:
# {10 bytes protocol version}
# {6 bytes type}
# {10 bytes path length}
# {relative path}
# {20 bytes size}
#
# File:
# {file data}
# {32 bytes SHA-256 of the file data}
#
# Folder:
# d + {10 bytes relative path length} + {relative directory path}
# f + {10 bytes filename length} + {filename}
#   + {20 bytes file size} + {file data} + {32 bytes SHA-256 of the file data}
# !
# d = directory, f = file, ! = end of directory
#
# Reply of the receiver, once everything is saved:
# {10 bytes HOST_SAVED}{10 bytes number of skipped items}{32 bytes SHA-256 of the SHA-256s of all received files}

import argparse
import defaults
import hashlib
import io
import re
import secrets
import shutil
import socket
import sys
import os
import time
from network import prepare, recv_some, send_all, wait_for
from progress import end_progress, show_progress

# The temporary files of receive_file()
PART_FILE = re.compile(r"\.fitr-[0-9a-f]{16}\.part")


def format_bytes(bytes_size: int, precision: int = 3) -> str:
    units = ["B", "KB", "MB", "GB", "TB", "PB"]

    size = float(bytes_size)
    for unit in units:
        if abs(size) < 1000 or unit == units[-1]:
            return f"{size:.{precision}f} {unit}"
        size /= 1000

    return f"{size:.{precision}f} {units[-1]}"


def recv_exact(sock: socket.socket, length: int) -> bytes:
    data = bytearray()

    while len(data) < length:
        chunk = recv_some(sock, min(CHUNK_SIZE, length - len(data)))

        if not chunk:
            raise ConnectionError(f"Connection closed while receiving data ({len(data)}/{length} bytes received).")

        data.extend(chunk)

    return bytes(data)


def recv_size(sock: socket.socket, length: int) -> int:
    data = recv_exact(sock, length)

    try:
        size = int(data.decode().strip())
    except ValueError:
        raise ValueError(f"Invalid size received: {data!r}")

    if size < 0:
        raise ValueError(f"Negative size received: {size}")

    return size


def default_name(name: str) -> str:
    """The name itself if this system can store it, otherwise a similar one that it can.

    Windows doesn't always fail by itself: "a:b" writes into a hidden data stream of "a", and "NUL" discards the data.
    """

    if os.name != "nt" or name in ("", ".", ".."):
        return name

    new_name = "".join(WINDOWS_REPLACEMENTS.get(character, character) for character in name)

    # Dots and spaces are only a problem at the end
    stripped = new_name.rstrip(". ")
    new_name = stripped + "".join("-dot-" if character == "." else "-space-" for character in new_name[len(stripped):])

    stem = new_name.split(".")[0]

    if stem.rstrip(" ").upper() in WINDOWS_RESERVED_NAMES:
        new_name = f"{stem}_{new_name[len(stem):]}"

    return new_name


def choose_name(name: str, log: bool, invalid_names: str, folder: str = "", taken=lambda new_name: False) -> str | None:
    """The name to save a file or folder from the sender under, or None to skip it.

    That is its own name, if this system can store it. Otherwise invalid_names decides. "ask" uses
    the suggested name if there is no terminal to ask in, or with --nolog.
    folder is where it is saved, and taken() tells which names are already in use.
    """

    suggested = default_name(name)

    if suggested == name:
        return name

    if invalid_names == "skip":
        if log:
            end_progress()
            print(f"Skipped {folder + name!r}: Windows can't store that name")
        return None

    if invalid_names == "default" or not (log and sys.stdin is not None and sys.stdin.isatty()):
        if log:
            end_progress()
            print(f"Warning: Windows can't store the name {folder + name!r}, saving it as {folder + suggested!r}")
        return suggested

    end_progress()
    print(f"Windows can't store the name {folder + name!r}")

    while True:
        try:
            new_name = input(f"New name (Enter for {suggested!r}, Ctrl+C to cancel): ").strip() or suggested
        except EOFError:  # On Windows, Ctrl+C during input() can show up as this
            time.sleep(0.1)  # Lets the Ctrl+C arrive here, not later
            raise KeyboardInterrupt

        if new_name in (".", "..") or "/" in new_name or default_name(new_name) != new_name:
            print("Windows can't use that as a name.")
        elif taken(new_name):
            print("Another file of this transfer already has that name.")
        else:
            return new_name


def choose_path(path: str, chosen: dict[str, str | None], log: bool, invalid_names: str) -> str | None:
    """choose_name() for every part of a relative path with "/" between them. None to skip it.

    chosen remembers the answers, so that a folder is asked about only once.
    """

    parts = path.split("/")
    saved = []

    for i, name in enumerate(parts):
        key = "/".join(parts[:i + 1])

        if key not in chosen:
            chosen[key] = choose_name(name, log, invalid_names, "".join(f"{part}/" for part in saved))

        if chosen[key] is None:
            return None

        saved.append(chosen[key])

    return "/".join(saved)


def check_file(sock: socket.socket, file_hash, checksum, name: str):
    """Compare the SHA-256 of the received data with the sender's, which follows the data.

    checksum is the SHA-256 of the whole transfer, made of those of its files.
    """

    if recv_exact(sock, file_hash.digest_size) != file_hash.digest():
        raise ValueError(f"Checksum mismatch for {name!r}: the data arrived damaged.")

    checksum.update(file_hash.digest())


def discard(sock: socket.socket, size: int, checksum):
    """Receive the data of a skipped file without saving it."""

    file_hash = hashlib.sha256()

    while size > 0:
        chunk = recv_exact(sock, min(CHUNK_SIZE, size))
        file_hash.update(chunk)
        size -= len(chunk)

    check_file(sock, file_hash, checksum, "a skipped file")


def lock(file):
    """Mark a temporary file as being written. Windows needs no mark: it can't remove an open file."""

    if os.name != "nt":
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Fails if it is locked already


def remove_leftovers(folder: str, log: bool):
    """Remove the temporary files that a killed receiver left in a folder.

    The ones that another receiver is writing right now are locked, and stay.
    """

    for name in os.listdir(folder):
        if not PART_FILE.fullmatch(name):
            continue

        path = os.path.join(folder, name)

        try:
            if os.name == "nt":
                os.remove(path)
            else:
                with open(path, "rb") as f:
                    lock(f)
                    os.remove(path)
        except OSError:
            continue

        if log:
            end_progress()
            print(f"Removed a leftover temporary file: {path!r}")


def receive_file(
    sock: socket.socket,
    path: str,
    size: int,
    log: bool,
    name: str,
    checksum,
    progress: dict | None = None
):
    """Receive a file to disk in chunks.

    The data goes into a temporary file, which replaces path only when all of it has
    arrived and has the right checksum. A failed transfer therefore leaves an existing file as it was.
    """

    if os.path.islink(path):
        path = os.path.realpath(path)  # Write to what the link points to, and keep the link

    temp_path = os.path.join(os.path.dirname(path), f".fitr-{secrets.token_hex(8)}.part")
    received = 0
    file_hash = hashlib.sha256()  # Filled chunk by chunk, so the file is never in memory as a whole

    def show():
        if not log:
            return

        amounts = f"{format_bytes(received)}/{format_bytes(size)}"

        if progress is None:
            show_progress("Receiving", received, size, f"({amounts})", name)
            return

        done = progress["received"]
        total = progress["total"] if done <= progress["total"] else None  # The size estimate was too small
        folder_amounts = f"{format_bytes(done)}/{'unknown' if total is None else format_bytes(total)}"

        if progress["detailed"]:
            show_progress("Receiving", received, size, f"({amounts}, folder {folder_amounts})", name)
        else:
            show_progress("Receiving folder", done, total, f"({folder_amounts})")

    try:
        with open(temp_path, "xb") as f:
            try:
                lock(f)
            except OSError:
                pass  # A file system without locks: remove_leftovers() can't lock it either

            while received < size:
                chunk = recv_exact(sock, min(CHUNK_SIZE, size - received))
                f.write(chunk)
                file_hash.update(chunk)
                received += len(chunk)

                if progress is not None:
                    progress["received"] += len(chunk)

                show()

            check_file(sock, file_hash, checksum, name)

        # Keep the permissions of the file being replaced, for example "executable".
        if os.name != "nt" and os.path.isfile(path):
            shutil.copymode(path, temp_path)

        os.replace(temp_path, path)

    finally:
        if os.path.exists(temp_path):  # Still there only if something failed
            os.remove(temp_path)

    if size == 0:
        show()

    if progress is None or progress["detailed"]:
        end_progress()  # Keep the finished line. One line for a whole folder is redrawn instead

    return received


def file_id(path: str) -> tuple[int, int] | None:
    """Which file on disk a path leads to, or None if there is none or it can't be told."""

    try:
        info = os.stat(path)
    except OSError:
        return None

    return (info.st_dev, info.st_ino) if info.st_ino else None


def receive_folder(
    sock: socket.socket,
    destination: str | None,
    size: int,
    checksum,
    log: bool,
    invalid_names: str,
    detailed_log: bool = False
) -> tuple[dict, int]:
    """Receive a recursive folder structure with aggregate progress.

    Returns the progress and the number of skipped items. A destination of None skips everything.
    """

    if destination is not None:
        destination = os.path.abspath(destination)
        os.makedirs(destination, exist_ok=True)

    progress = {
        "received": 0,
        "total": size,
        "detailed": detailed_log
    }

    directories = []  # None for a skipped one
    written = set()  # file_id() of the files received so far
    chosen = {}  # The names the folders are saved under, see choose_path()
    skipped_files = 0

    if log: print(f"Receiving estimated {format_bytes(size)} bytes of folder data...")

    while True:
        marker = recv_exact(sock, 1)

        if marker == b"d":
            path_length = recv_size(sock, 10)

            if path_length > 4096:
                raise ValueError("Directory path too long.")

            relative_path = recv_exact(sock, path_length).decode()

            if not directories:
                if relative_path != "":
                    raise ValueError("Expected an empty root directory path.")

                directory_path = destination

            else:
                if not relative_path:
                    raise ValueError("Unexpected empty nested directory path.")

                saved_path = None

                if directories[-1] is not None:  # Nothing inside a skipped folder is asked about
                    saved_path = choose_path(relative_path, chosen, log, invalid_names)

                directory_path = None

                if saved_path is not None:
                    directory_path = os.path.abspath(os.path.join(destination, saved_path))

                    if os.path.commonpath([destination, directory_path]) != destination:
                        raise ValueError(f"Directory path escapes destination: {relative_path}")

            if directory_path is not None:
                os.makedirs(directory_path, exist_ok=True)
                remove_leftovers(directory_path, log)

            directories.append(directory_path)

        elif marker == b"f":
            if not directories:
                raise ValueError("Received a file outside a directory.")

            name_length = recv_size(sock, 10)

            if not 1 <= name_length <= 4096:
                raise ValueError("Invalid filename length.")

            name = recv_exact(sock, name_length).decode()

            # A "\\" is a normal character on the sender if it is still here. Windows gets it replaced.
            if name in ("", ".", "..") or "/" in name or "\x00" in name or ("\\" in name and os.name != "nt"):
                raise ValueError(f"Invalid filename received: {name!r}")

            file_size = recv_size(sock, 20)
            saved_name = None

            if directories[-1] is not None:
                folder = os.path.relpath(directories[-1], destination).replace(os.sep, "/")
                saved_name = choose_name(
                    name,
                    log,
                    invalid_names,
                    "" if folder == "." else f"{folder}/",
                    taken=lambda new_name: file_id(os.path.join(directories[-1], new_name)) in written
                )

                if saved_name is None:
                    skipped_files += 1

            if saved_name is None:
                discard(sock, file_size, checksum)
                progress["total"] = max(progress["total"] - file_size, 0)
                continue

            file_path = os.path.join(directories[-1], saved_name)

            shown_name = os.path.relpath(file_path, destination).replace(os.sep, "/")

            # For example "A.txt" and "a.txt" on a system that ignores the case of names
            if file_id(file_path) in written:
                raise ValueError(f"Two files from the sender would be saved as the same file: {shown_name!r}")

            receive_file(sock, file_path, file_size, log, shown_name, checksum, progress)

            identity = file_id(file_path)

            if identity is not None:
                written.add(identity)

        elif marker == b"!":
            if not directories:
                raise ValueError("Unexpected directory end marker.")

            directories.pop()

            if not directories:
                break

        else:
            raise ValueError(f"Unknown folder structure marker: {marker!r}")
        
    end_progress()
    return progress, skipped_files + list(chosen.values()).count(None)


def open_connection(host: str, role: str, log: bool) -> socket.socket:
    """Connect to the sender in the given role."""

    if role == "client":
        conn = socket.create_connection((host, PORT))
        if log: print(f"Connected to server at {host}:{PORT}")
        prepare(conn)
        return conn

    conn = wait_for(host, PORT, HOST_DENIED.ljust(10).encode(), log)
    prepare(conn)
    send_all(conn, HOST_READY.ljust(10).encode())
    return conn


def recv(
    global_dir: str,
    host: str,
    nolog: bool = False,
    forced_relative_path: str | None = None,
    role: str = DEFAULT_ROLE,
    invalid_names: str = "ask",
    detailed_log: bool = False
) -> bool:

    if role not in ROLES:
        raise ValueError(f"Unknown connection role: {role!r}")

    if invalid_names not in INVALID_NAMES:
        raise ValueError(f"Unknown choice for invalid names: {invalid_names!r}")

    log = not nolog

    if log: print(f"Receiver app version: {APP_VERSION}, protocol version: {PROTOCOL_VERSION}")

    try:
        with open_connection(host, role, log) as client_socket:

            # The sender's protocol version, or HOST_DENIED in its place
            sender_protocol_version = recv_exact(client_socket, 10).decode().strip()

            if sender_protocol_version == HOST_DENIED:
                if log: print("Transfer rejected: this receiver host is not allowed by the sender.")
                return False

            if sender_protocol_version != PROTOCOL_VERSION:
                if log: print(f"Protocol version mismatch: sender {sender_protocol_version} != receiver {PROTOCOL_VERSION}. Closing connection.")
                return False

            if log: print(f"Sender protocol version: {sender_protocol_version}")
            if log: print("Receiving transfer information...")

            tp = recv_exact(client_socket, 6).decode().strip()

            path_length = recv_size(client_socket, 10)

            if not 1 <= path_length <= 4096:
                raise ValueError("Invalid transfer path length.")

            sender_relative_path = recv_exact(client_socket, path_length).decode()

            relative_path = sender_relative_path  # The sender puts "/" between the parts

            if forced_relative_path is not None:
                relative_path = forced_relative_path.replace(os.sep, "/")

            if os.path.isabs(relative_path):
                raise ValueError(f"Absolute destination path not allowed: {relative_path}")

            saved_path = choose_path(relative_path, {}, log, invalid_names)  # None to skip everything
            size = recv_size(client_socket, 20)
            destination = None

            if saved_path is not None:
                relative_path = saved_path

                if log: print(f"Receiving {tp} '{relative_path}'...")

                destination = os.path.abspath(os.path.join(global_dir, relative_path))
                global_dir_absolute = os.path.abspath(global_dir)

                if os.path.commonpath([global_dir_absolute, destination]) != global_dir_absolute:
                    raise ValueError("Destination path escapes global directory.")

            skipped = 0
            checksum = hashlib.sha256()

            if tp == "file":
                if destination is None:
                    discard(client_socket, size, checksum)
                    received = 0

                else:
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    remove_leftovers(os.path.dirname(destination), log)

                    if log: print(f"Receiving {format_bytes(size)} bytes of file data...")

                    received = receive_file(client_socket, destination, size, log, relative_path, checksum)

            elif tp == "folder":
                progress, skipped = receive_folder(client_socket, destination, size, checksum, log, invalid_names, detailed_log)
                received = progress["received"]

            else:
                raise ValueError(f"Unknown transfer type received: {tp!r}")

            if destination is None:
                skipped = 1

            # Only now does the sender report success
            try:
                send_all(client_socket, HOST_SAVED.ljust(10).encode() + str(skipped).ljust(10).encode() + checksum.digest())
            except OSError:
                if log: print("The sender is gone and could not be told that the transfer is saved.")

            if log: print("Checksums match (SHA-256).")

            if destination is not None:
                if log: print(f"{tp.capitalize()} '{relative_path}' with size {format_bytes(received)} received from {host}")

            if skipped:
                if log: print(f"Items skipped: {skipped}, see above.")

            return True

    except (OSError, ValueError, ConnectionError) as e:
        if log: print(f"\nTransfer failed: {e}")
        return False


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Define the receiver's command line arguments. Used here and by "fitr receive"."""

    defaults.add_arguments(
        parser,
        "receive",
        positionals={
            "global_dir": "directory to save into",
            "host": "sender to connect to (client), or the only one allowed to connect (server): its name or IP address"
        },
        options={"forced_relative_path": None, "role": DEFAULT_ROLE, "nolog": False, "invalid_names": "ask", "detailed_log": False}
    )
    parser.add_argument("--forced_relative_path", help="save under this path, whatever the sender says")
    parser.add_argument("--role", choices=ROLES, help=f"default: {DEFAULT_ROLE}")
    parser.add_argument("--nolog", action="store_true", default=None, help="print nothing")
    parser.add_argument("--log", dest="nolog", action="store_false", help="print, even if --nolog is a saved default")
    parser.add_argument(
        "--detailed-log", action=argparse.BooleanOptionalAction,
        help="show a progress line for each file of a folder, not one for the whole folder"
    )

    names = parser.add_mutually_exclusive_group()
    names.add_argument(
        "--invalid-names-skip", dest="invalid_names", action="store_const", const="skip",
        help="don't save files and folders whose names this system can't store"
    )
    names.add_argument(
        "--invalid-names-default", dest="invalid_names", action="store_const", const="default",
        help="save them under the suggested names without asking"
    )
    names.add_argument(
        "--invalid-names-ask", dest="invalid_names", action="store_const", const="ask",
        help="ask for their names, which is what happens without these options, even if another is a saved default"
    )


def run(args: argparse.Namespace) -> int:
    """Receive according to parsed arguments and return the exit code."""

    exit_code = defaults.save(args)

    if exit_code is not None:
        return exit_code

    # Don't crash on a console that can't print the progress bar characters.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")

    try:
        received = recv(
            args.global_dir,
            args.host,
            nolog=args.nolog,
            forced_relative_path=args.forced_relative_path or None,
            role=args.role,
            invalid_names=args.invalid_names,
            detailed_log=args.detailed_log
        )
    except KeyboardInterrupt:
        if not args.nolog: print("\nCancelled.")
        return 130

    return 0 if received else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Receive a file or folder. Receiver app version: {APP_VERSION}, protocol version: {PROTOCOL_VERSION}")
    parser.add_argument("--version", action="version", version=f"Receiver app version {APP_VERSION}, protocol version {PROTOCOL_VERSION}")
    add_arguments(parser)
    return run(defaults.parse_args(parser, argv))


if __name__ == "__main__":
    raise SystemExit(main())
