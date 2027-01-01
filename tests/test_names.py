import builtins
import os
import sys
import unittest
from unittest import mock

from helpers import FakeSenderCase, Terminal, file_entry, folder_entry, stream
import receiver


@unittest.skipUnless(os.name == "nt", "These are the rules of Windows")
class Names(FakeSenderCase):
    def fresh(self):
        self.dst = os.path.join(self.root, f"dst{len(os.listdir(self.root))}")
        os.makedirs(self.dst)

    def files(self):
        return sorted(self.tree(self.dst))

    def test_default_names(self):
        for name, saved_as in (
            ("report:final.txt", "report-colon-final.txt"), ("C:evil", "C-colon-evil"), ("NUL", "NUL_"), ("nul.log", "nul_.log"),
            ("a?.txt", "a-question-.txt"), ("trail.", "trail-dot-"), ("sp ", "sp-space-"), ('<>"|*', "-less--greater--quote--pipe--asterisk-"),
            ("back\\slash", "back-backslash-slash"), ("..\\up", "..-backslash-up"), ("tab\t", "tab-control-"),
            ("console.txt", "console.txt"), (".gitignore", ".gitignore")
        ):
            with self.subTest(name=name):
                self.fresh()
                self.assertTrue(self.receive(stream("folder", "d", file_entry(name))))
                self.assertEqual(self.files(), [f"d/{saved_as}"])

    def test_names_of_the_transferred_file_itself(self):
        for path, saved_as in (("NUL", "NUL_"), ("x/NUL/y", "x/NUL_/y"), ("C:evil", "C-colon-evil")):
            with self.subTest(path=path):
                self.fresh()
                self.assertTrue(self.receive(stream("file", path)))
                self.assertEqual(self.files(), [saved_as])

    def test_two_names_for_one_file(self):
        for first, second in (("A.txt", "a.txt"), ("a:b", "a-colon-b")):
            with self.subTest(second=second):
                self.fresh()
                self.assertFalse(self.receive(stream("folder", "d", file_entry(first), file_entry(second))))
                self.assertIn("same file", self.output.getvalue())

    def test_skip(self):
        entries = (
            file_entry("a:b"), file_entry("good"), folder_entry("x:y"), file_entry("in"), folder_entry("x:y/z"), file_entry("in"), b"!", b"!"
        )
        self.assertTrue(self.receive(stream("folder", "d", *entries), invalid_names="skip"))
        self.assertEqual(self.files(), ["d/good"])
        self.assertEqual(os.listdir(os.path.join(self.dst, "d")), ["good"])

        for data in (stream("file", "C:evil"), stream("folder", "to:p", file_entry("f"))):
            self.fresh()
            self.assertTrue(self.receive(data, invalid_names="skip"))
            self.assertEqual(os.listdir(self.dst), [])

    def ask(self, answers, data):
        """Receive in a terminal, with these answers to the questions. Returns recv()'s result and the questions."""

        questions = []
        answers = list(answers)

        def answer(prompt=""):
            questions.append(prompt)
            reply = answers.pop(0)

            if isinstance(reply, BaseException):
                raise reply

            return reply

        sys.stdin = Terminal()

        with mock.patch.object(builtins, "input", answer):
            received = self.receive(data)

        self.assertEqual(answers, [])
        return received, questions

    def test_enter_keeps_the_suggestion_and_text_renames(self):
        received, _ = self.ask(["", "mine.txt"], stream("folder", "d", file_entry("a:b"), file_entry("c:d")))
        self.assertTrue(received)
        self.assertEqual(self.files(), ["d/a-colon-b", "d/mine.txt"])

    def test_unusable_and_taken_answers_are_asked_again(self):
        answers = ["x:y", "../up", "sub/x", "NUL", "..", "good", "good", "other"]
        received, _ = self.ask(answers, stream("folder", "d", file_entry("a:b"), file_entry("c:d")))
        self.assertTrue(received)
        self.assertEqual(self.files(), ["d/good", "d/other"])

    def test_each_folder_is_asked_about_once(self):
        entries = (folder_entry("a:b"), file_entry("f:g"), folder_entry("a:b/c:d"), file_entry("f:g"), b"!", b"!")
        received, questions = self.ask(["T", "A", "F", "C", "G"], stream("folder", "top:1", *entries))
        self.assertTrue(received)
        self.assertEqual(self.files(), ["T/A/C/G", "T/A/F"])
        self.assertEqual(len(questions), 5)

    def test_ctrl_c_saves_nothing(self):
        for error in (KeyboardInterrupt(), EOFError()):  # Windows can show Ctrl+C as the end of the input
            with self.subTest(error=type(error).__name__), self.assertRaises(KeyboardInterrupt):
                self.ask([error], stream("folder", "d", file_entry("a:b")))

            self.assertEqual(self.files(), [])


if __name__ == "__main__":
    unittest.main()
