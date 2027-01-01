import os
import socket
import subprocess
import sys
import time
import unittest

from helpers import HOST, PROJECT, Case, field, in_thread
import network
import receiver
import sender

STRANGER = "127.0.0.2"  # Another address of this computer. Not there on macOS
LEFTOVER = ".fitr-0123456789abcdef.part"


def connect_from(address, port):
    end = time.monotonic() + 10

    while True:
        conn = socket.socket()
        conn.bind((address, 0))

        try:
            conn.connect((HOST, port))
            return conn
        except ConnectionRefusedError:
            conn.close()

            if time.monotonic() > end:
                raise

            time.sleep(0.05)


class Hosts(Case):
    def test_computer_name_in_server_mode(self):
        self.write(os.path.join(self.src, "a.txt"))

        # The sender waits
        sent = in_thread(sender.send, self.src, "a.txt", "localhost", role="server")
        self.assertTrue(receiver.recv(self.dst, HOST, role="client"))
        self.assertIs(sent(), True)

        # The receiver waits
        received = in_thread(receiver.recv, self.dst, "localhost", role="server")
        self.assertIs(sender.send(self.src, "a.txt", HOST, role="client"), True)
        self.assertIs(received(), True)

    def test_unknown_name(self):
        with self.assertRaisesRegex(ConnectionError, "Unknown host"):
            sender.send(self.src, "a.txt", "no-such-computer.invalid")

    @unittest.skipIf(sys.platform == "darwin", "macOS has only one loopback address")
    def test_a_stranger_is_turned_away_and_the_wait_goes_on(self):
        self.write(os.path.join(self.src, "a.txt"))

        for waiting in ("sender", "receiver"):
            with self.subTest(waiting=waiting):
                if waiting == "sender":
                    wait = in_thread(sender.send, self.src, "a.txt", HOST, role="server")
                else:
                    wait = in_thread(receiver.recv, self.dst, HOST, role="server")

                with connect_from(STRANGER, sender.PORT) as stranger:
                    self.assertEqual(stranger.recv(10).strip(), b"DENIED")

                self.assertFalse(wait.done())

                if waiting == "sender":
                    self.assertTrue(receiver.recv(self.dst, HOST, role="client"))
                else:
                    self.assertTrue(sender.send(self.src, "a.txt", HOST, role="client"))

                self.assertIs(wait(), True)

    def test_dead_connections_are_checked_for(self):
        with socket.socket() as conn:
            network.prepare(conn)
            self.assertTrue(conn.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))
            self.assertEqual(conn.gettimeout(), network.POLL_SECONDS)


class Leftovers(Case):
    def test_removed_where_something_is_received(self):
        self.write(os.path.join(self.src, "d", "sub", "a.txt"))
        leftovers = [os.path.join(self.dst, "d", LEFTOVER), os.path.join(self.dst, "d", "sub", LEFTOVER)]
        others = [os.path.join(self.dst, "d", name) for name in ("keep.part", ".fitr-notes.part")]

        for path in leftovers + others:
            self.write(path)

        self.assertEqual(self.transfer("d"), (True, True))
        self.assertEqual([os.path.exists(path) for path in leftovers], [False, False])
        self.assertEqual([os.path.exists(path) for path in others], [True, True])

    def test_removed_next_to_a_single_file(self):
        self.write(os.path.join(self.src, "a.txt"))
        self.write(os.path.join(self.dst, LEFTOVER))
        self.assertEqual(self.transfer("a.txt"), (True, True))
        self.assertEqual(os.listdir(self.dst), ["a.txt"])

    def test_one_that_is_being_written_stays(self):
        path = os.path.join(self.dst, LEFTOVER)

        with open(path, "wb") as f:
            receiver.lock(f)
            receiver.remove_leftovers(self.dst, log=False)
            self.assertTrue(os.path.exists(path))

        receiver.remove_leftovers(self.dst, log=False)
        self.assertFalse(os.path.exists(path))


# Runs a script of the project in its own hidden console, which takes a real Ctrl+C
CHILD = (
    "import ctypes, os, runpy, sys; ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False);"
    "sys.argv = sys.argv[1:]; sys.path.insert(0, os.path.dirname(sys.argv[0])); runpy.run_path(sys.argv[0], run_name='__main__')"
)
PRESS = (
    "import ctypes, sys; k = ctypes.windll.kernel32; k.FreeConsole(); k.AttachConsole(int(sys.argv[1]));"
    "k.SetConsoleCtrlHandler(None, True); k.GenerateConsoleCtrlEvent(0, 0)"
)


@unittest.skipUnless(os.name == "nt", "Blocking calls ignore Ctrl+C on Windows only")
class CtrlC(Case):
    def start(self, script, *args):
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags = subprocess.STARTF_USESHOWWINDOW
        hidden.wShowWindow = 0
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", CHILD, os.path.join(PROJECT, script), *args],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def assert_stops(self, process):
        time.sleep(2.5)  # Long enough to be stuck
        self.assertIsNone(process.poll(), "It ended before Ctrl+C.")
        subprocess.run([sys.executable, "-c", PRESS, str(process.pid)], timeout=20)
        self.assertEqual(process.wait(10), 130)

    def receiver_waits(self, data):
        with socket.socket() as server:
            server.bind((HOST, sender.PORT))
            server.listen(1)
            process = self.start("receiver.py", self.dst, HOST)
            peer, _ = server.accept()

            with peer:
                peer.sendall(data)
                self.assert_stops(process)

    def test_receiver_with_a_silent_sender(self):
        self.receiver_waits(b"")

    def test_receiver_stalled_in_a_file(self):
        self.receiver_waits(
            sender.PROTOCOL_VERSION.ljust(10).encode() + b"file  " + field(b"x.bin", 10) + b"1000".ljust(20) + b"half"
        )

    def sender_waits(self, size, reads):
        self.write(os.path.join(self.src, "a.bin"), bytes(size))
        process = self.start("sender.py", self.src, HOST, "a.bin")

        with connect_from(HOST, sender.PORT) as peer:
            if reads:  # Takes everything and never replies
                def drain():
                    try:
                        while peer.recv(65536):
                            pass
                    except OSError:
                        pass

                in_thread(drain)

            self.assert_stops(process)

    def test_sender_that_is_not_read_from(self):
        self.sender_waits(100_000_000, reads=False)

    def test_sender_without_confirmation(self):
        self.sender_waits(10, reads=True)


if __name__ == "__main__":
    unittest.main()
