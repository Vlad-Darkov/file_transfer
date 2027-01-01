
# Receives the target file or folder from the sender
APP_VERSION = "3.0.0"  # Version of this program
PROTOCOL_VERSION = "3.0.0"  # Version of the transfer format, the same on both sides
HOST_DENIED = "DENIED"
CHUNK_SIZE = 1024 * 1024  # 1 MB
PORT = 12345

# Connection role: "client" connects to the sender, "server" waits for it.
# The sender must use the opposite role.
ROLES = ("server", "client")
DEFAULT_ROLE = "client"
HOST_READY = "READY"  # Sent by a server receiver when it accepts the sender

# Transfer format:
# {10 bytes protocol version}
# {6 bytes type}
# {10 bytes path length}
# {relative path}
# {20 bytes size}
#
# File:
# {file data}
#
# Folder:
# d + {10 bytes relative path length} + {relative directory path}
# f + {10 bytes filename length} + {filename}
#   + {20 bytes file size} + {file data}
# !
# d = directory, f = file, ! = end of directory

import argparse
import defaults
import io
import socket
import sys
import os
from progress import show_progress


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
        chunk = sock.recv(min(CHUNK_SIZE, length - len(data)))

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


def receive_file(
    sock: socket.socket,
    path: str,
    size: int,
    log: bool,
    progress: dict | None = None
):
    """Receive a file directly to disk in chunks."""

    received = 0

    with open(path, "wb") as f:
        while received < size:
            chunk = recv_exact(sock, min(CHUNK_SIZE, size - received))
            f.write(chunk)
            received += len(chunk)

            if progress is not None:
                progress["received"] += len(chunk)

                if log:
                    done, total = progress["received"], progress["total"]
                    show_progress("Receiving folder", done, total, f"({format_bytes(done)}/{format_bytes(total)})")

            elif log:
                show_progress("Receiving", received, size, f"({format_bytes(received)}/{format_bytes(size)})")

    return received


def receive_folder(
    sock: socket.socket,
    destination: str,
    size: int,
    log: bool
):
    """Receive a recursive folder structure with aggregate progress."""

    destination = os.path.abspath(destination)
    os.makedirs(destination, exist_ok=True)

    progress = {
        "received": 0,
        "total": size
    }

    directories = []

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

                directory_path = os.path.abspath(os.path.join(destination, relative_path))

                if os.path.commonpath([destination, directory_path]) != destination:
                    raise ValueError(f"Directory path escapes destination: {relative_path}")

            os.makedirs(directory_path, exist_ok=True)
            directories.append(directory_path)

        elif marker == b"f":
            if not directories:
                raise ValueError("Received a file outside a directory.")

            name_length = recv_size(sock, 10)

            if not 1 <= name_length <= 4096:
                raise ValueError("Invalid filename length.")

            name = recv_exact(sock, name_length).decode()

            if name in ("", ".", "..") or "/" in name or "\\" in name or "\x00" in name:
                raise ValueError(f"Invalid filename received: {name!r}")

            file_size = recv_size(sock, 20)
            file_path = os.path.join(directories[-1], name)

            receive_file(sock, file_path, file_size, log, progress)

        elif marker == b"!":
            if not directories:
                raise ValueError("Unexpected directory end marker.")

            directories.pop()

            if not directories:
                break

        else:
            raise ValueError(f"Unknown folder structure marker: {marker!r}")
        
    return progress


def accept(server_socket: socket.socket):
    """accept() that can be stopped with Ctrl+C, which a blocking call ignores on Windows."""

    server_socket.settimeout(0.5)

    while True:
        try:
            return server_socket.accept()
        except TimeoutError:
            pass


def open_connection(host: str, role: str, log: bool) -> socket.socket | None:
    """Connect to the sender in the given role. Returns None if the connection is rejected."""

    if role == "client":
        conn = socket.create_connection((host, PORT))
        if log: print(f"Connected to server at {host}:{PORT}")
        return conn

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

    conn.sendall(HOST_READY.ljust(10).encode())
    return conn


def recv(
    global_dir: str,
    host: str,
    nolog: bool = False,
    forced_relative_path: str | None = None,
    role: str = DEFAULT_ROLE
) -> bool:

    if role not in ROLES:
        raise ValueError(f"Unknown connection role: {role!r}")

    log = not nolog

    if log: print(f"Receiver app version: {APP_VERSION}, protocol version: {PROTOCOL_VERSION}")

    try:
        connection = open_connection(host, role, log)

        if connection is None:
            return False

        with connection as client_socket:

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

            relative_path = forced_relative_path if forced_relative_path is not None else sender_relative_path

            if os.path.isabs(relative_path):
                raise ValueError(f"Absolute destination path not allowed: {relative_path}")

            size = recv_size(client_socket, 20)

            if log: print(f"Receiving {tp} '{relative_path}'...")

            destination = os.path.abspath(os.path.join(global_dir, relative_path))
            global_dir_absolute = os.path.abspath(global_dir)

            if os.path.commonpath([global_dir_absolute, destination]) != global_dir_absolute:
                raise ValueError("Destination path escapes global directory.")

            if tp == "file":
                parent = os.path.dirname(destination)
                os.makedirs(parent, exist_ok=True)

                if log: print(f"Receiving {format_bytes(size)} bytes of file data...")

                received = receive_file(client_socket, destination, size, log)

                progress = {
                    "received": received,
                    "total": size
                }

            elif tp == "folder":
                progress = receive_folder(client_socket, destination, size, log)

            else:
                raise ValueError(f"Unknown transfer type received: {tp!r}")

            if log: print(f"\n{tp.capitalize()} '{relative_path}' with size {format_bytes(progress['received'])} received from {host}")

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
            "host": "sender to connect to (client), or the only IP allowed to connect (server)"
        },
        options={"forced_relative_path": None, "role": DEFAULT_ROLE, "nolog": False}
    )
    parser.add_argument("--forced_relative_path", help="save under this path, whatever the sender says")
    parser.add_argument("--role", choices=ROLES, help=f"default: {DEFAULT_ROLE}")
    parser.add_argument("--nolog", action="store_true", default=None, help="print nothing")
    parser.add_argument("--log", dest="nolog", action="store_false", help="print, even if --nolog is a saved default")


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
            role=args.role
        )
    except KeyboardInterrupt:
        if not args.nolog: print("\nCancelled.")
        return 130

    return 0 if received else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Receive a file or folder. Receiver app version: {APP_VERSION}, protocol version: {PROTOCOL_VERSION}")
    add_arguments(parser)
    return run(defaults.parse_args(parser, argv))


if __name__ == "__main__":
    raise SystemExit(main())
