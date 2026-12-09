"""Tests for deny_check.py. Run: python tools/test_deny_check.py

The first test fails on the old check, a grep over the deny list: PowerShell 5 saves
text as UTF-16 with Windows line endings, grep prints nothing for such a file (Git
Bash's grep aborts), and the commit reads as clean.
"""
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deny_check.py")


class DenyCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.temp.name, "repo")
        os.mkdir(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.deny = os.path.join(self.temp.name, "deny.txt")

    def tearDown(self):
        self.temp.cleanup()

    def write_deny(self, text, encoding="utf-8", newline="\n"):
        with open(self.deny, "w", encoding=encoding, newline=newline) as f:
            f.write(text)

    def stage(self, name, text):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as f:
            f.write(text)
        subprocess.run(["git", "-C", self.repo, "add", name], check=True)

    def run_check(self, *extra):
        return subprocess.run(
            [sys.executable, SCRIPT, self.deny, *extra],
            cwd=self.repo, capture_output=True, text=True,
        )

    def test_utf16_deny_list_with_windows_line_endings_finds_a_name(self):
        self.write_deny("ContosoProd\nFabrikamSQL01\n", encoding="utf-16", newline="\r\n")
        self.stage("step.sql", "SELECT 1 FROM FABRIKAMSQL01.master.sys.databases;\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("deny list entry 2", result.stdout)

    def test_output_never_prints_the_name(self):
        self.write_deny("FabrikamSQL01\n")
        self.stage("step.sql", "-- runs on FabrikamSQL01\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("fabrikamsql01", result.stdout.casefold())

    def test_name_in_a_staged_file_path_is_found(self):
        self.write_deny("Contoso\n")
        self.stage("contoso-notes.md", "nothing here\n")
        self.assertEqual(self.run_check().returncode, 1)

    def test_name_in_a_pull_request_body_file_is_found(self):
        self.write_deny("Contoso\n")
        self.stage("step.sql", "SELECT 1;\n")
        body = os.path.join(self.temp.name, "body.md")
        with open(body, "w", encoding="utf-8") as f:
            f.write("Learned this at Contoso.\n")
        self.assertEqual(self.run_check(body).returncode, 1)

    def test_empty_deny_list_refuses_to_pass(self):
        self.write_deny("# names go here\n\n")
        self.stage("step.sql", "SELECT 1;\n")
        self.assertEqual(self.run_check().returncode, 2)

    def test_missing_deny_list_refuses_to_pass(self):
        self.stage("step.sql", "SELECT 1;\n")
        self.assertEqual(self.run_check().returncode, 2)

    def test_clean_change_passes(self):
        self.write_deny("Contoso\n")
        self.stage("step.sql", "SELECT 1 FROM sys.databases;\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
