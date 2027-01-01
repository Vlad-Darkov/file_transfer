import argparse
import contextlib
import io
import os
import subprocess
import sys
import unittest
from unittest import mock

from helpers import PROJECT, Case
import defaults
import progress
import receiver
import sender


def parse(module, argv):
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    return defaults.parse_args(parser, argv)


class Arguments(Case):
    def setUp(self):
        super().setUp()
        store = {}  # Instead of the settings of the system

        def write(command, text):
            if text is None:
                store.pop(command, None)
            else:
                store[command] = text

        for patch in (
            mock.patch.object(defaults, "_read", store.get),
            mock.patch.object(defaults, "_write", write),
            mock.patch.dict(os.environ, {defaults.NO_DEFAULTS: ""})
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_send_takes_host_before_path(self):
        args = parse(sender, ["dir", "1.2.3.4", "file"])
        self.assertEqual((args.global_dir, args.host, args.relative_path), ("dir", "1.2.3.4", "file"))

    def test_both_spellings_save_defaults(self):
        for flag in ("--set-defaults", "--set_defaults"):
            with self.subTest(flag=flag):
                defaults.save(parse(receiver, [flag, "dir", "host", "--invalid-names-skip", "--detailed-log"]))
                args = parse(receiver, [])
                self.assertEqual((args.invalid_names, args.detailed_log), ("skip", True))

    def test_saved_choices_can_be_overridden(self):
        defaults.save(parse(receiver, ["--set-defaults", "d", "h", "--invalid-names-skip", "--detailed-log"]))
        self.assertEqual(parse(receiver, ["--invalid-names-default"]).invalid_names, "default")
        self.assertEqual(parse(receiver, ["--invalid-names-ask"]).invalid_names, "ask")
        self.assertFalse(parse(receiver, ["--no-detailed-log"]).detailed_log)

    def test_built_in_choices(self):
        args = parse(receiver, ["d", "h"])
        self.assertEqual((args.invalid_names, args.detailed_log), ("ask", False))
        self.assertFalse(parse(sender, ["d", "h", "p"]).detailed_log)

    def test_names_options_need_two_dashes(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse(receiver, ["d", "h", "-invalid-names-default"])


class Version(Case):
    def test_everywhere(self):
        commands = [["fitr_cli.py", "--version"], ["sender.py", "--version"], ["receiver.py", "--version"]]
        commands += [["fitr_cli.py", name, "--version"] for name in ("send", "s", "receive", "r", "update")]

        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-B", os.path.join(PROJECT, command[0]), *command[1:]],
                    capture_output=True, text=True, timeout=30
                )
                self.assertEqual(result.returncode, 0)
                self.assertIn(f"version {sender.APP_VERSION}", result.stdout)

    def test_both_sides_agree(self):
        self.assertEqual(
            (sender.APP_VERSION, sender.PROTOCOL_VERSION), (receiver.APP_VERSION, receiver.PROTOCOL_VERSION)
        )


class Log(Case):
    def lines(self):
        """The output as it ends up on a screen."""

        return [line.split("\r")[-1] for line in self.output.getvalue().split("\n")]

    def bars(self, detailed_log):
        self.write(os.path.join(self.src, "d", "a.bin"), bytes(2_000_000))
        self.write(os.path.join(self.src, "d", "b.bin"), bytes(1_000_000))

        with mock.patch.dict(os.environ, {"COLUMNS": "100"}):
            self.assertEqual(self.transfer("d", detailed_log=detailed_log), (True, True))

        return [line for line in self.lines() if "▬" in line and line.startswith("Receiving")]

    def test_one_line_for_a_folder(self):
        bars = self.bars(detailed_log=False)
        self.assertEqual(len(bars), 1)
        self.assertTrue(bars[0].startswith("Receiving folder ▬"))

    def test_detailed_log_has_a_line_for_each_file(self):
        bars = self.bars(detailed_log=True)
        self.assertEqual(sorted(line.split()[1] for line in bars), ["a.bin", "b.bin"])

    def test_a_message_gets_its_own_line(self):
        progress.show_progress("Receiving folder", 1, 2, "(1/2)")
        progress.end_progress()
        print("Warning")
        self.assertEqual(self.lines()[-2], "Warning")


if __name__ == "__main__":
    unittest.main()
