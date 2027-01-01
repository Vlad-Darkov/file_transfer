# Sends the target file or folder to the receiver
APP_VERSION = "4.0.0"  # Version of this program
PROTOCOL_VERSION = "4.0.0"  # Version of the transfer format, the same on both sides
HOST_DENIED = "DENIED"
CHUNK_SIZE = 1024 * 1024  # 1 MB
PORT = 12345

# Connection role: "server" waits for the receiver, "client" connects to it.
# The receiver must use the opposite role.
ROLES = ("server", "client")
DEFAULT_ROLE = "server"
HOST_READY = "READY"  # Sent by a server receiver when it accepts the sender
HOST_SAVED = "SAVED"  # Sent by the receiver when everything is saved, followed by the number of skipped items
# Format: {10-bytes protocol version}{6 bytes-type}{10 bytes-length of next element}{relative_path or empty}{20 bytes-size of file}{file data}

import argparse
import defaults
import io
import socket
import stat
import sys
import os.path
from progress import end_progress, show_progress


def format_bytes(bytes_size: int, precision: int = 3) -> str:
    units = ["B", "KB", "MB", "GB", "TB", "PB"]

    size = float(bytes_size)
    for unit in units:
        if abs(size) < 1000 or unit == units[-1]:
            return f"{size:.{precision}f} {unit}"
        size /= 1000
    return "{size:.{precision}f} {units[-1]}"  # Fallback, should not reach here

def accept(server_socket: socket.socket):
    """accept() that can be stopped with Ctrl+C, which a blocking call ignores on Windows."""

    server_socket.settimeout(0.5)

    while True:
        try:
            return server_socket.accept()
        except TimeoutError:
            pass


def send_file(
    conn: socket.socket,
    path: str,
    log: bool,
    name: str,
    header: bytes = b"",
    folder: dict | None = None
) -> int:
    """Send the header, the size and the data of one file, in chunks. Returns the size.

    Fails if the file changes while it is read. The last chunk is then not sent,
    so the receiver can't take the incomplete file for a complete one.
    """

    # Checked before opening: opening a pipe would wait forever.
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError(f"Not a regular file: {path}")

    def progress(done: int):
        if not log:
            return

        amounts = f"{format_bytes(done)}/{format_bytes(size)}"

        if folder is None:
            show_progress("Sending", done, size, f"({amounts})", name)
            return

        total_sent = folder["sent"] + done
        total = folder["total"] if total_sent <= folder["total"] else None  # The size estimate was too small
        folder_amounts = f"{format_bytes(total_sent)}/{'unknown' if total is None else format_bytes(total)}"

        if folder["detailed"]:
            show_progress("Sending", done, size, f"({amounts}, folder {folder_amounts})", name)
        else:
            show_progress("Sending folder", total_sent, total, f"({folder_amounts})")

    # Opened before anything is sent, so a file that can't be opened leaves no half-sent header.
    with open(path, "rb") as f:
        before = os.fstat(f.fileno())
        size = before.st_size
        conn.sendall(header + str(size).ljust(20).encode())
        sent = 0

        while sent < size:
            chunk = f.read(min(CHUNK_SIZE, size - sent))

            if not chunk:
                raise OSError(f"File got shorter while being sent: {path}")

            if sent + len(chunk) == size:  # The last chunk
                after = os.fstat(f.fileno())

                if (after.st_size, after.st_mtime_ns) != (size, before.st_mtime_ns):
                    raise OSError(f"File changed while being sent: {path}")

            conn.sendall(chunk)
            sent += len(chunk)
            progress(sent)

    if size == 0:
        progress(0)

    if folder is None or folder["detailed"]:
        end_progress()  # Keep the finished line. One line for a whole folder is redrawn instead

    if folder is not None:
        folder["sent"] += sent

    return sent


def get_folder_size(path: str, max_level: int = 10, level: int = 0) -> tuple[int, bool]:
    """Estimate the size of a folder. The second value is False if it was too deep to count it all."""

    if level > max_level:
        return 0, False

    size_estimate = 0
    complete = True

    for name in os.listdir(path):
        full_path = os.path.join(path, name)

        try:
            info = os.stat(full_path)
        except OSError:  # For example a broken link. Sending the folder deals with it.
            continue

        if stat.S_ISDIR(info.st_mode):
            fs = get_folder_size(full_path, max_level, level + 1)
            size_estimate += fs[0]
            complete &= fs[1]
        elif stat.S_ISREG(info.st_mode):
            size_estimate += info.st_size

    return size_estimate, complete


def send_folder(conn: socket.socket, root: str, size_estimate: int, log: bool, detailed_log: bool = False) -> tuple[int, int]:
    """Send a folder and everything in it. Returns the bytes sent and the number of skipped items."""

    folder = {"sent": 0, "total": size_estimate, "detailed": detailed_log}
    skipped = 0

    def skip(path: str, reason: str):
        nonlocal skipped
        skipped += 1
        if log:
            end_progress()
            print(f"Skipped '{path}': {reason}")

    def send_structure(path: str, relative_path: str, parents: set[str]):
        path_bytes = relative_path.replace(os.sep, "/").encode()
        conn.sendall(b"d" + str(len(path_bytes)).ljust(10).encode() + path_bytes)

        parents = parents | {os.path.realpath(path)}

        for name in os.listdir(path):
            full_path = os.path.join(path, name)

            try:
                mode = os.stat(full_path).st_mode
            except OSError as e:
                # The entry is there, but what it links to isn't.
                if not (os.path.islink(full_path) or (isinstance(e, FileNotFoundError) and os.path.lexists(full_path))):
                    raise

                skip(full_path, "broken link")
                continue

            if stat.S_ISDIR(mode):
                if os.path.realpath(full_path) in parents:
                    skip(full_path, "link back to a parent folder")
                else:
                    send_structure(full_path, os.path.join(relative_path, name), parents)

            elif stat.S_ISREG(mode):
                name_bytes = name.encode()
                header = b"f" + str(len(name_bytes)).ljust(10).encode() + name_bytes
                shown_name = os.path.join(relative_path, name).replace(os.sep, "/")
                send_file(conn, full_path, log, shown_name, header, folder)

            else:
                skip(full_path, "not a regular file")

        conn.sendall(b"!")

    send_structure(root, "", set())
    end_progress()
    return folder["sent"], skipped


def wait_for_receiver(conn: socket.socket, log: bool) -> int:
    """Wait until the receiver has saved everything. Returns the number of items it skipped.

    That can take a while: the receiver may be asking its user for a name.
    """

    if log: print("Waiting for the receiver to save everything...")

    conn.settimeout(0.5)  # A blocking recv() ignores Ctrl+C on Windows
    reply = bytearray()

    while len(reply) < 20:
        try:
            chunk = conn.recv(20 - len(reply))
        except TimeoutError:
            continue
        except ConnectionError:
            chunk = b""

        if not chunk:
            break

        reply.extend(chunk)

    if len(reply) < 20 or reply[:10].decode(errors="replace").strip() != HOST_SAVED:
        raise ConnectionError("The receiver did not confirm that it saved everything. It was cancelled, it failed or it has another version.")

    return int(reply[10:])


def open_connection(host: str, role: str, log: bool) -> socket.socket | None:
    """Connect to the receiver in the given role. Returns None if the connection is rejected."""

    if role == "server":
        with socket.socket() as server_socket:
            server_socket.bind(('0.0.0.0', PORT))
            server_socket.listen(1)
            if log: print(f"Listening for a client on port {PORT}...")
            conn, addr = accept(server_socket)

        if log: print(f"Connection from {addr[0]}:{addr[1]} established.")

        if addr[0] != host:
            if log: print(f"Connection from {addr[0]} is not allowed (host {host} is not {addr[0]}). Closing connection.")
            with conn:
                conn.sendall(HOST_DENIED.ljust(10).encode())
            return None

        if log: print(f"Connection from {addr[0]} is allowed. Sending transfer information...")
        return conn

    conn = socket.create_connection((host, PORT))
    if log: print(f"Connected to server at {host}:{PORT}")

    # Wait for the receiver to accept us before sending anything.
    reply = bytearray()

    while len(reply) < 10:
        chunk = conn.recv(10 - len(reply))

        if not chunk:
            conn.close()
            raise ConnectionError("Connection closed before the receiver accepted the transfer.")

        reply.extend(chunk)

    status = reply.decode(errors="replace").strip()

    if status == HOST_READY:
        return conn

    conn.close()

    if status == HOST_DENIED:
        if log: print("Transfer rejected: this sender host is not allowed by the receiver.")
        return None

    raise ConnectionError(f"Unexpected reply from the receiver: {status!r}")


def send(
    global_dir: str,
    relative_path: str,
    host: str,
    nolog: bool = False,
    remote_relative_path: str | None = None,
    role: str = DEFAULT_ROLE,
    detailed_log: bool = False
) -> bool:
    if role not in ROLES:
        raise ValueError(f"Unknown connection role: {role!r}")

    log = not nolog
    if log: print(f"Sender app version: {APP_VERSION}, protocol version: {PROTOCOL_VERSION}")

    t = f" as '{remote_relative_path}'" if remote_relative_path is not None else ""

    if log: print(f"File/folder '{relative_path}' will be sent{t} soon")

    conn = open_connection(host, role, log)
    if conn is None:
        return False

    with conn:  # Closed on errors too, so the receiver doesn't keep waiting
        conn.sendall(PROTOCOL_VERSION.ljust(10).encode())

        source_path = os.path.join(global_dir, relative_path)
        tp = "folder" if os.path.isdir(source_path) else "file"

        conn.sendall(tp.ljust(6).encode())

        target_path = relative_path if remote_relative_path is None else remote_relative_path
        relative_path_bytes = target_path.replace(os.sep, "/").encode()
        conn.sendall(str(len(relative_path_bytes)).ljust(10).encode())
        conn.sendall(relative_path_bytes)

        if log: print(f"Sending {tp} '{relative_path}' to {host}{t}...")

        skipped = 0

        if tp == "file":
            sent = send_file(conn, source_path, log, relative_path)

        else:
            size_estimate, complete_size_estimate = get_folder_size(source_path)
            conn.sendall(str(size_estimate).ljust(20).encode())

            if log: print(f"Sending {'' if complete_size_estimate else 'more than '}{format_bytes(size_estimate)} bytes of folder data...")
            sent, skipped = send_folder(conn, source_path, size_estimate, log, detailed_log)

        skipped_by_receiver = wait_for_receiver(conn, log)

    if log: print(f"{tp.capitalize()} '{relative_path}' with size {format_bytes(sent)} sent to {host}{t}")

    if skipped:
        if log: print(f"Items skipped: {skipped}, see above.")

    if skipped_by_receiver:
        if log: print(f"Items the receiver skipped: {skipped_by_receiver}, see its output.")

    if skipped or skipped_by_receiver:
        return False

    return True


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Define the sender's command line arguments. Used here and by "fitr send"."""

    defaults.add_arguments(
        parser,
        "send",
        positionals={
            "global_dir": "base directory on this machine",
            "host": "receiver to connect to (client), or the only IP allowed to connect (server)",
            "relative_path": "file or folder to send, relative to global_dir"
        },
        options={"remote_relative_path": None, "role": DEFAULT_ROLE, "nolog": False, "detailed_log": False}
    )
    parser.add_argument("--remote_relative_path", help="save under this path on the receiver")
    parser.add_argument("--role", choices=ROLES, help=f"default: {DEFAULT_ROLE}")
    parser.add_argument("--nolog", action="store_true", default=None, help="print nothing")
    parser.add_argument("--log", dest="nolog", action="store_false", help="print, even if --nolog is a saved default")
    parser.add_argument(
        "--detailed-log", action=argparse.BooleanOptionalAction,
        help="show a progress line for each file of a folder, not one for the whole folder"
    )


def run(args: argparse.Namespace) -> int:
    """Send according to parsed arguments and return the exit code."""

    exit_code = defaults.save(args)

    if exit_code is not None:
        return exit_code

    # Don't crash on a console that can't print the progress bar characters.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")

    try:
        sent = send(
            args.global_dir,
            args.relative_path,
            args.host,
            nolog=args.nolog,
            remote_relative_path=args.remote_relative_path or None,
            role=args.role,
            detailed_log=args.detailed_log
        )
    except (OSError, ValueError) as e:  # ValueError: for example a name that isn't valid text
        if not args.nolog: print(f"\nTransfer failed: {e}")
        return 1
    except KeyboardInterrupt:
        if not args.nolog: print("\nCancelled.")
        return 130

    return 0 if sent else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Send a file or folder. Sender app version: {APP_VERSION}, protocol version: {PROTOCOL_VERSION}")
    parser.add_argument("--version", action="version", version=f"Sender app version {APP_VERSION}, protocol version {PROTOCOL_VERSION}")
    add_arguments(parser)
    return run(defaults.parse_args(parser, argv))


if __name__ == "__main__":
    raise SystemExit(main())
