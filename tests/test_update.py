import argparse
import builtins
import http.server
import io
import os
import sys
import unittest
import zipfile
from unittest import mock

from helpers import HOST, Case, Terminal, in_thread
import update


def program(version: str) -> bytes:
    """A stand-in for a built fitr."""

    data = io.BytesIO()

    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("sender.py", f'APP_VERSION = "{version}"\n')

    return b"#!/usr/bin/env python3\n" + data.getvalue()


class Updates(Case):
    def setUp(self):
        super().setUp()
        test = self
        self.latest = program("2.0.0")
        self.installed = os.path.join(self.root, "fitr")
        self.write(self.installed, program("1.0.0"))

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(test.latest)))
                self.end_headers()
                self.wfile.write(test.latest)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer((HOST, 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        in_thread(server.serve_forever)
        self.address = f"{HOST}:{server.server_port}"

        for name, value in (("program_path", self.installed), ("installed_from", self.address)):
            patch = mock.patch.object(update, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

        patch = mock.patch.dict(os.environ, {update.NO_UPDATE: ""})
        patch.start()
        self.addCleanup(patch.stop)

    def version(self):
        return update.version_of(self.installed)

    def answer(self, reply):
        sys.stdin = Terminal()
        return mock.patch.object(builtins, "input", return_value=reply)

    def test_installed_only_when_confirmed(self):
        for reply, installed in (("", "1.0.0"), ("n", "1.0.0"), ("y", "2.0.0")):
            with self.subTest(reply=reply), self.answer(reply):
                update.update(self.installed, self.address, 5)
                self.assertEqual(self.version(), installed)

        self.assertIn(f"fitr 2.0.0 is available from {self.address}", self.output.getvalue())

    def test_nothing_new_asks_nothing(self):
        self.latest = program("1.0.0")
        confirm = mock.Mock()
        self.assertIs(update.update(self.installed, self.address, 5, confirm), False)
        confirm.assert_not_called()

    def test_automatic_update_without_a_terminal(self):
        self.assertIsNone(update.auto_update([], quiet=False))
        self.assertEqual(self.version(), "1.0.0")
        self.assertIn('Run "fitr update"', self.output.getvalue())

    def test_automatic_update_with_nolog_asks_nothing(self):
        with self.answer("y") as question:
            self.assertIsNone(update.auto_update([], quiet=True))

        question.assert_not_called()
        self.assertEqual(self.version(), "1.0.0")

    def test_automatic_update_when_confirmed(self):
        with self.answer("y"), mock.patch.object(update.subprocess, "Popen") as process:
            process.return_value.wait.return_value = 7
            self.assertEqual(update.auto_update([], quiet=False), 7)

        self.assertIn("fitr was updated to version 2.0.0.", self.output.getvalue())

    def run_command(self):
        return update.run(argparse.Namespace(address=self.address))

    def test_command(self):
        with self.answer("n"):
            self.assertEqual(self.run_command(), 1)

        with self.answer("y"):
            self.assertEqual(self.run_command(), 0)
            self.assertEqual(self.run_command(), 0)

        self.assertIn("fitr was updated to version 2.0.0.", self.output.getvalue())
        self.assertIn("fitr is up to date, version 2.0.0.", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
