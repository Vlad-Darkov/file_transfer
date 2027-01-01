import builtins
import os
import socket
import sys
import time
import tracemalloc
import unittest
from unittest import mock

import helpers
from helpers import HOST, Case, Terminal, in_thread
import receiver
import sender


class Transfers(Case):
    def test_folder(self):
        self.sample()
        self.assertEqual(self.transfer("d"), (True, True))
        self.assertEqual(self.tree(self.src), self.tree(self.dst))
        self.assertTrue(os.path.isdir(os.path.join(self.dst, "d", "empty_dir")))

    def test_file_replaces_the_old_one_and_leaves_nothing_else(self):
        self.write(os.path.join(self.src, "a.bin"), os.urandom(2_000_000))
        self.write(os.path.join(self.dst, "a.bin"), b"old")
        self.assertEqual(self.transfer("a.bin"), (True, True))
        self.assertEqual(self.tree(self.src), self.tree(self.dst))

    def test_unreadable_file_keeps_the_old_copy(self):
        self.write(os.path.join(self.src, "a.txt"), b"new")
        self.write(os.path.join(self.dst, "a.txt"), b"old copy")

        with mock.patch.object(sender, "open", mock.Mock(side_effect=PermissionError("locked")), create=True):
            sent, received = self.transfer("a.txt")

        self.assertIsInstance(sent, PermissionError)
        self.assertFalse(received)
        self.assertEqual(self.read(os.path.join(self.dst, "a.txt")), b"old copy")

    def changed_while_sending(self, change):
        source = os.path.join(self.src, "log.txt")
        self.write(source, b"x" * 3_000_000)
        self.write(os.path.join(self.dst, "log.txt"), b"old copy")
        changed = []

        def progress(*args, **kwargs):
            if not changed:
                changed.append(True)
                change(source)

        with mock.patch.object(sender, "show_progress", progress):
            sent, received = self.transfer("log.txt")

        self.assertIsInstance(sent, OSError)
        self.assertFalse(received)
        self.assertEqual(self.read(os.path.join(self.dst, "log.txt")), b"old copy")
        self.assertEqual(os.listdir(self.dst), ["log.txt"])

    def test_file_that_grows(self):
        def grow(path):
            with open(path, "ab") as f:
                f.write(b"more")

        self.changed_while_sending(grow)

    def test_file_that_shrinks(self):
        self.changed_while_sending(lambda path: os.truncate(path, 1_500_000))

    def test_little_memory_for_a_big_file(self):
        self.write(os.path.join(self.src, "d", "big.bin"), bytes(50_000_000))
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(self.transfer("d"), (True, True))
        self.assertLess(tracemalloc.get_traced_memory()[1], 20_000_000)

    def test_broken_link_and_link_loop_are_skipped(self):
        folder = os.path.join(self.src, "d")
        gone = os.path.join(self.src, "gone")
        self.write(os.path.join(folder, "ok.txt"))
        os.makedirs(gone)

        if os.name == "nt":  # Junctions need no administrator
            import _winapi
            link = _winapi.CreateJunction
        else:
            link = os.symlink

        link(gone, os.path.join(folder, "broken"))
        link(folder, os.path.join(folder, "loop"))
        os.rmdir(gone)
        remove = os.rmdir if os.name == "nt" else os.remove
        self.addCleanup(remove, os.path.join(folder, "broken"))
        self.addCleanup(remove, os.path.join(folder, "loop"))

        self.assertEqual(self.transfer("d"), (False, True))
        self.assertEqual(list(self.tree(self.dst)), ["d/ok.txt"])
        self.assertEqual(self.output.getvalue().count("Skipped '"), 2)


class Checksums(Case):
    def through_a_relay(self, name, damage):
        """Transfer with a relay in between, which changes one byte at the place of damage."""

        listener = socket.socket()
        listener.bind((HOST, sender.PORT))
        listener.listen(1)
        self.addCleanup(listener.close)
        sender_port = sender.PORT + 1  # Where the sender listens behind the relay

        def pump(source, target, marker):
            try:
                while data := source.recv(65536):
                    if marker and marker in data:
                        i = data.index(marker)
                        data = data[:i] + bytes([data[i] ^ 1]) + data[i + 1:]
                        marker = None

                    target.sendall(data)
            except OSError:
                pass

            try:
                target.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        def relay():
            client, _ = listener.accept()

            with client, socket.create_connection((HOST, sender_port)) as server:
                back = in_thread(pump, server, client, damage)
                pump(client, server, None)
                back()

        with mock.patch.object(sender, "PORT", sender_port):
            sent = in_thread(sender.send, self.src, name, HOST)
            relayed = in_thread(relay)
            received = receiver.recv(self.dst, HOST)
            result = sent(), received
            relayed()

        return result

    def test_damaged_data_is_not_saved(self):
        self.write(os.path.join(self.src, "d", "a.bin"), b"MARKER" * 1000)
        self.write(os.path.join(self.dst, "d", "a.bin"), b"old copy")
        sent, received = self.through_a_relay("d", b"MARKER")
        self.assertIsInstance(sent, ConnectionError)
        self.assertFalse(received)
        self.assertIn("Checksum mismatch", self.output.getvalue())
        self.assertEqual(self.read(os.path.join(self.dst, "d", "a.bin")), b"old copy")

    def test_relay_without_damage(self):
        self.write(os.path.join(self.src, "a.bin"), b"fine" * 1000)
        self.assertEqual(self.through_a_relay("a.bin", None), (True, True))
        self.assertIn("Checksums match", self.output.getvalue())

    def test_sender_checks_the_receivers_checksum(self):
        self.write(os.path.join(self.src, "a.txt"), b"hello")
        sent = in_thread(sender.send, self.src, "a.txt", HOST)

        with socket.create_connection((HOST, sender.PORT)) as conn:
            expected = 10 + 6 + 10 + len("a.txt") + 20 + len("hello") + 32
            data = b""

            while len(data) < expected:
                data += conn.recv(4096)

            conn.sendall(b"SAVED     0         " + bytes(32))
            self.assertIn("Checksum mismatch", str(sent()))


class Confirmation(Case):
    def test_skipped_items_are_reported_to_the_sender(self):
        self.sample()

        # A forced path that no system takes as it is, and skipped
        with mock.patch.object(receiver, "choose_path", return_value=None):
            self.assertEqual(self.transfer("d"), (False, True))

        self.assertEqual(os.listdir(self.dst), [])

    @unittest.skipUnless(os.name == "nt", "Only Windows asks for names")
    def test_sender_waits_for_the_receivers_answer(self):
        for answer, cancelled in (("", False), (KeyboardInterrupt(), True)):
            with self.subTest(cancelled=cancelled):
                self.write(os.path.join(self.src, "a.txt"), b"tiny")
                early = []

                def slow_input(prompt=""):
                    time.sleep(1)
                    early.append(sent.done())

                    if cancelled:
                        raise answer

                    return answer

                sent = in_thread(sender.send, self.src, "a.txt", HOST)
                sys.stdin = Terminal()

                with mock.patch.object(builtins, "input", slow_input):
                    if cancelled:
                        with self.assertRaises(KeyboardInterrupt):
                            receiver.recv(self.dst, HOST, forced_relative_path="b:c")

                        self.assertIn("did not confirm", str(sent()))
                    else:
                        self.assertTrue(receiver.recv(self.dst, HOST, forced_relative_path="b:c"))
                        self.assertIs(sent(), True)

                self.assertEqual(early, [False])


if __name__ == "__main__":
    unittest.main()
