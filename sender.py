# Sends the target file or folder to the receiver
VERSION = "3.0.0"
HOST_DENIED = "DENIED"
CHUNK_SIZE = 1024 * 1024  # 1 MB
PORT = 12345

# Connection role: "server" waits for the receiver, "client" connects to it.
# The receiver must use the opposite role.
ROLES = ("server", "client")
DEFAULT_ROLE = "server"
HOST_READY = "READY"  # Sent by a server receiver when it accepts the sender
# Format: {10-bytes version string}{6 bytes-type}{10 bytes-length of next element}{relative_path or empty}{20 bytes-size of file}{file data}

import argparse
import defaults
import io
import socket
import sys
import os.path
import threading
import queue


class QueueSender:
    def __init__(
        self,
        conn: socket.socket,
        complete_size: int = -1,
        log_fn=lambda x, y: None,
        chunk_size: int = CHUNK_SIZE
    ):
        self.conn = conn
        self.log_fn = log_fn
        self.complete_size = complete_size
        self.chunk_size = chunk_size
        self.queue = queue.Queue()
        self.error = None
        self.finished = False
        self.sent = 0

        self.sender_thread = threading.Thread(
            target=self._sender
        )
        self.sender_thread.start()

    def send(self, data: bytes, count: bool = True):
        """Queue data for sending. Pass count=False for data that isn't part of the progress."""

        if self.finished:
            raise RuntimeError("Cannot send after finish().")

        if self.error is not None:
            raise self.error

        self.queue.put((data, count))

    def _sender(self):
        try:
            while True:
                item = self.queue.get()

                try:
                    if item is None:
                        break

                    data, count = item

                    for i in range(0, len(data), self.chunk_size):
                        chunk = data[i:i + self.chunk_size]
                        self.conn.sendall(chunk)

                        if count:
                            self.sent += len(chunk)
                            self.log_fn(self.sent, self.complete_size)

                finally:
                    self.queue.task_done()

        except Exception as e:
            self.error = e

    def finish(self):
        if self.finished:
            return

        self.finished = True

        # Signal that no more data will be queued.
        self.queue.put(None)

        # Wait until the sender thread has transmitted everything.
        self.sender_thread.join()

        # Close the connection only after transmission finishes.
        self.conn.close()

        if self.error is not None:
            raise self.error

        return self.sent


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
    role: str = DEFAULT_ROLE
) -> bool:
    if role not in ROLES:
        raise ValueError(f"Unknown connection role: {role!r}")

    log = not nolog
    if log: print(f"Sender version: {VERSION}")

    t = f" as '{remote_relative_path}'" if remote_relative_path is not None else ""

    if log: print(f"File/folder '{relative_path}' will be sent{t} soon")

    conn = open_connection(host, role, log)
    if conn is None:
        return False

    conn.sendall(VERSION.ljust(10).encode())

    tp = "file"
    if os.path.isdir(os.path.join(global_dir, relative_path)):
        tp = "folder"

    conn.sendall(tp.ljust(6).encode())

    target_path = relative_path if remote_relative_path is None else remote_relative_path
    relative_path_bytes = target_path.replace(os.sep, "/").encode()
    conn.sendall(str(len(relative_path_bytes)).ljust(10).encode())
    conn.sendall(relative_path_bytes)
    
    if log: print(f"Sending {tp} '{relative_path}' to {host}{t}...")

    sent = 0

    if tp == "file":
        size = os.path.getsize(os.path.join(global_dir, relative_path))
        conn.sendall(str(size).ljust(20).encode())

        if log: print(f"Sending {format_bytes(size)} bytes of file data...")

        with open(os.path.join(global_dir, relative_path), 'rb') as f:
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                conn.sendall(chunk)
                sent += len(chunk)
                percent = sent*100//size if size > 0 else 0
                if log: print(f"\rSending {'▬'*int(percent)+' '*int(100-int(percent))} {percent}% ({format_bytes(sent)}/{format_bytes(size)}) of file data...          ", end="", flush=True)

    elif tp == "folder":
        def get_folder_size(path: str, max_level=10, level: int=0) -> tuple[int, bool]:
            if level > max_level:
                return 0, False
            size_estimate = 0
            complete = True
            for name in os.listdir(path):
                full_path = os.path.join(path, name)
                if os.path.isdir(full_path):
                    fs = get_folder_size(full_path, max_level, level + 1)
                    size_estimate += fs[0]
                    complete &= fs[1]
                else:
                    size_estimate += os.path.getsize(full_path)
            return size_estimate, complete
        size_estimate, complete_size_estimate = get_folder_size(os.path.join(global_dir, relative_path))
        conn.sendall(str(size_estimate).ljust(20).encode())

        def log_fn(sent: int, complete_size: int):
            if not log:
                return

            if sent > complete_size:  # The size estimate was incomplete, so the total is unknown.
                print(f"\rSending {' '*100} ({format_bytes(sent)}/unknown) of folder data...          ", end="", flush=True)
                return

            percent = sent*100//complete_size if complete_size > 0 else 100
            print(f"\rSending {'▬'*percent}{' '*(100-percent)} {percent}% ({format_bytes(sent)}/{format_bytes(complete_size)}) of folder data...          ", end="", flush=True)

        sender = QueueSender(conn, complete_size=size_estimate, log_fn=log_fn)
        
        def send_structure(path: str, conn: socket.socket, relative_path: str = ""):
            sender.send(b"d", count=False)

            path_bytes = relative_path.replace(os.sep, "/").encode()
            sender.send(str(len(path_bytes)).ljust(10).encode(), count=False)
            sender.send(path_bytes, count=False)

            for name in os.listdir(path):
                full_path = os.path.join(path, name)

                if os.path.isdir(full_path):
                    send_structure(
                        full_path,
                        conn,
                        os.path.join(relative_path, name)
                    )
                else:
                    name_bytes = name.encode()

                    sender.send(b"f", count=False)
                    sender.send(str(len(name_bytes)).ljust(10).encode(), count=False)
                    sender.send(name_bytes, count=False)
                    sender.send(str(os.path.getsize(full_path)).ljust(20).encode(), count=False)

                    with open(full_path, 'rb') as f:
                        sender.send(f.read())

            sender.send(b"!", count=False)


        if log: print(f"Sending {'' if complete_size_estimate else 'more than '}{format_bytes(size_estimate)} bytes of folder data...")
        try:
            send_structure(os.path.join(global_dir, relative_path), conn)
        finally:
            sent = sender.finish()
 
    else:
        if log: print(f"Unknown type '{tp}' to send. Closing connection.")
        conn.close()
        return False
    
    if log: print(f"\n{tp.capitalize()} '{relative_path}' with size {format_bytes(sent) if sent is not None else 'error'} sent to {host}{t}")
    conn.close()
    return True


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Define the sender's command line arguments. Used here and by "fitr send"."""

    defaults.add_arguments(
        parser,
        "send",
        positionals={
            "global_dir": "base directory on this machine",
            "relative_path": "file or folder to send, relative to global_dir",
            "host": "receiver to connect to (client), or the only IP allowed to connect (server)"
        },
        options={"remote_relative_path": None, "role": DEFAULT_ROLE, "nolog": False}
    )
    parser.add_argument("--remote_relative_path", help="save under this path on the receiver")
    parser.add_argument("--role", choices=ROLES, help=f"default: {DEFAULT_ROLE}")
    parser.add_argument("--nolog", action="store_true", default=None, help="print nothing")
    parser.add_argument("--log", dest="nolog", action="store_false", help="print, even if --nolog is a saved default")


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
            role=args.role
        )
    except OSError as e:
        if not args.nolog: print(f"\nTransfer failed: {e}")
        return 1
    except KeyboardInterrupt:
        if not args.nolog: print("\nCancelled.")
        return 130

    return 0 if sent else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Send a file or folder. Sender version: {VERSION}")
    add_arguments(parser)
    return run(defaults.parse_args(parser, argv))


if __name__ == "__main__":
    raise SystemExit(main())
