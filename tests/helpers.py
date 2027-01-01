# What the tests share: temporary folders, running a sender and a receiver, and a fake sender

import contextlib
import hashlib
import io
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)
os.environ["FITR_NO_DEFAULTS"] = "1"  # The tests must not depend on, or change, saved defaults

import receiver
import sender

HOST = "127.0.0.1"

_connect = socket.create_connection


def _patient_connect(*args, **kwargs):
    """The two sides start at the same time here, so the one that connects may be early."""

    end = time.monotonic() + 10

    while True:
        try:
            return _connect(*args, **kwargs)
        except ConnectionRefusedError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


socket.create_connection = _patient_connect


class Terminal(io.StringIO):
    """A standard input that says it is a terminal."""

    def isatty(self):
        return True


def in_thread(function, *args, **kwargs):
    """Run a function in the background. Returns a function that waits for its result or exception."""

    result = []

    def run():
        try:
            result.append(function(*args, **kwargs))
        except BaseException as e:
            result.append(e)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def wait(timeout=30):
        thread.join(timeout)

        if thread.is_alive():
            raise AssertionError("It did not finish in time.")

        return result[0]

    wait.done = lambda: bool(result)
    return wait


class Case(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="fitr-test-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.src = os.path.join(self.root, "src")
        self.dst = os.path.join(self.root, "dst")
        os.makedirs(self.src)
        os.makedirs(self.dst)

        self.output = io.StringIO()  # Everything that was printed
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

        stdin = sys.stdin
        sys.stdin = io.StringIO()  # Not a terminal, so nothing waits for an answer
        self.addCleanup(setattr, sys, "stdin", stdin)

    def write(self, path, data=b"data"):
        os.makedirs(os.path.dirname(path), exist_ok=True)

        with open(path, "wb") as f:
            f.write(data)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def tree(self, folder):
        """The files below a folder, each with the SHA-256 of its content."""

        return {
            os.path.relpath(os.path.join(parent, name), folder).replace(os.sep, "/"):
                hashlib.sha256(self.read(os.path.join(parent, name))).hexdigest()
            for parent, _, names in os.walk(folder)
            for name in names
        }

    def sample(self):
        """A folder "d" to send."""

        self.write(os.path.join(self.src, "d", "big.bin"), os.urandom(3_000_000))
        self.write(os.path.join(self.src, "d", "empty.txt"), b"")
        self.write(os.path.join(self.src, "d", "sub", "deeper", "Файл.txt"), b"hello" * 1000)
        os.makedirs(os.path.join(self.src, "d", "empty_dir"))

    def transfer(self, name, **receive_options):
        """Send src/name to dst. Returns the results of send() and recv()."""

        wait = in_thread(sender.send, self.src, name, HOST)
        received = receiver.recv(self.dst, HOST, **receive_options)
        return wait(), received


def field(data: bytes, width: int) -> bytes:
    return str(len(data)).ljust(width).encode() + data


def folder_entry(path: str) -> bytes:
    return b"d" + field(path.encode(), 10)


def file_data(data: bytes) -> bytes:
    return str(len(data)).ljust(20).encode() + data + hashlib.sha256(data).digest()


def file_entry(name: str, data: bytes = b"data") -> bytes:
    return b"f" + field(name.encode(), 10) + file_data(data)


def stream(tp: str, path: str, *entries: bytes) -> bytes:
    """What a sender sends, for names that this system's sender could not have."""

    start = sender.PROTOCOL_VERSION.ljust(10).encode() + tp.ljust(6).encode() + field(path.encode(), 10)

    if tp == "file":
        return start + file_data(b"data")

    return start + b"100".ljust(20) + folder_entry("") + b"".join(entries) + b"!"


class FakeSenderCase(Case):
    def receive(self, data: bytes, **options) -> bool:
        """Run the receiver against a sender that sends exactly these bytes."""

        server = socket.socket()
        server.bind((HOST, sender.PORT))
        server.listen(1)

        def run():
            conn, _ = server.accept()

            with conn:
                try:
                    conn.sendall(data)
                    conn.recv(100)  # The reply
                except OSError:
                    pass  # The receiver gave up

        wait = in_thread(run)

        try:
            return receiver.recv(self.dst, HOST, **options)
        finally:
            wait()
            server.close()
