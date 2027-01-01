# Connecting, sending and receiving that Ctrl+C can stop, and that notices when the other machine is gone

import os
import socket

POLL_SECONDS = 0.5  # A blocking call ignores Ctrl+C on Windows, so every wait is split into these

# A silent connection is checked after IDLE seconds, then every INTERVAL seconds.
# It counts as lost after COUNT checks without an answer. Windows always uses 10.
KEEPALIVE_IDLE = 30
KEEPALIVE_INTERVAL = 5
KEEPALIVE_COUNT = 10


def prepare(conn: socket.socket):
    """Set up a connection for recv_some() and send_all().

    There is no time limit for the other side: it may be busy, or asking its user something.
    The system's checks are answered then too, and only stop being answered if the machine
    is switched off or the network is gone.
    """

    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    if hasattr(socket, "SIO_KEEPALIVE_VALS"):  # Windows
        conn.ioctl(socket.SIO_KEEPALIVE_VALS, (1, KEEPALIVE_IDLE * 1000, KEEPALIVE_INTERVAL * 1000))
    else:
        for option, value in (
            ("TCP_KEEPIDLE", KEEPALIVE_IDLE),
            ("TCP_KEEPALIVE", KEEPALIVE_IDLE),  # The name of TCP_KEEPIDLE on macOS
            ("TCP_KEEPINTVL", KEEPALIVE_INTERVAL),
            ("TCP_KEEPCNT", KEEPALIVE_COUNT)
        ):
            if hasattr(socket, option):
                conn.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)

    conn.settimeout(POLL_SECONDS)


def _wait(call, argument):
    """Repeat a socket call until it no longer runs into the POLL_SECONDS timeout."""

    while True:
        try:
            return call(argument)
        except TimeoutError as e:
            if e.errno is not None:  # Not our timeout: the system gave up on the connection
                raise ConnectionError("Connection lost: the other machine stopped answering.") from e


def recv_some(conn: socket.socket, length: int) -> bytes:
    """Like recv(). Empty if the other side closed the connection."""

    return _wait(conn.recv, length)


def send_all(conn: socket.socket, data: bytes):
    """Like sendall()."""

    rest = memoryview(data)

    while rest:
        rest = rest[_wait(conn.send, rest):]


def addresses_of(host: str) -> set[str]:
    """The IPv4 addresses that a computer name or an address stands for."""

    try:
        return {info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)}
    except socket.gaierror as e:
        raise ConnectionError(f"Unknown host: {host!r}") from e


def wait_for(host: str, port: int, refusal: bytes, log: bool) -> socket.socket:
    """Wait for host to connect. Anyone else gets the refusal and is turned away."""

    allowed = addresses_of(host)  # Before listening, so that a mistyped name is reported at once

    with socket.socket() as server_socket:
        if os.name != "nt":  # Else the port stays blocked for a while after a transfer. Windows needs no help
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        server_socket.bind(("0.0.0.0", port))
        server_socket.listen()
        server_socket.settimeout(POLL_SECONDS)
        if log: print(f"Listening for {host} on port {port}...")

        while True:
            try:
                conn, addr = server_socket.accept()
            except TimeoutError:
                continue

            if addr[0] in allowed:
                if log: print(f"Connection from {addr[0]}:{addr[1]} established.")
                return conn

            if log: print(f"Turned away {addr[0]}, which is not {host}. Still waiting...")

            with conn:
                try:
                    conn.settimeout(POLL_SECONDS)
                    conn.sendall(refusal)
                except OSError:
                    pass  # It has already left
