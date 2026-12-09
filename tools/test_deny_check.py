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

    def stage_bytes(self, name, raw):
        with open(os.path.join(self.repo, name), "wb") as f:
            f.write(raw)
        subprocess.run(["git", "-C", self.repo, "add", name], check=True)

    def run_check(self, *extra, cwd=None, env=None):
        return subprocess.run(
            [sys.executable, SCRIPT, self.deny, *extra],
            cwd=cwd or self.repo, capture_output=True, text=True, env=env,
        )

    def stage_pointer(self, path):
        # What a hand-staged submodule pointer looks like: a gitlink entry with no .gitmodules change.
        subprocess.run(
            ["git", "-C", self.repo, "update-index", "--add", "--cacheinfo",
             f"160000,0123456789012345678901234567890123456789,{path}"],
            check=True,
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

    def test_staged_utf16_file_with_a_name_is_found(self):
        # PowerShell 5 writes UTF-16 for ">". Git shows such a file as "Binary files differ".
        self.write_deny("FabrikamSQL01\n")
        text = "SELECT 1 FROM FabrikamSQL01.master.sys.databases;\r\n"
        self.stage_bytes("step.sql", b"\xff\xfe" + text.encode("utf-16-le"))
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("deny list entry 1", result.stdout)

    def test_name_with_an_accent_in_a_staged_path_is_found(self):
        # Git quotes a path that holds a non-ASCII character, so the diff text never matched it.
        self.write_deny("café\n")
        self.stage("café-notes.md", "nothing here\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("deny list entry 1", result.stdout)
        self.assertNotIn("caf", result.stdout.casefold())

    def test_hit_is_reported_at_its_line_in_the_file(self):
        self.write_deny("FabrikamSQL01\n")
        lines = ["line one"] * 6 + ["runs on FabrikamSQL01"] + ["line eight"] * 3
        self.stage("a.sql", "SELECT 1;\n")
        self.stage("notes.md", "\n".join(lines) + "\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("notes.md: line 7: deny list entry 1", result.stdout)
        self.assertEqual(result.stdout.count("deny list entry"), 1, result.stdout)

    def test_clean_utf16_file_and_accented_path_pass(self):
        self.write_deny("Contoso\n")
        self.stage_bytes("café.sql", b"\xff\xfe" + "SELECT 1;\r\n".encode("utf-16-le"))
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Clean", result.stdout)

    def test_deleted_file_is_not_scanned(self):
        self.write_deny("Contoso\n")
        self.stage("old.md", "Contoso\n")
        subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
             "commit", "-q", "-m", "seed"],
            check=True,
        )
        subprocess.run(["git", "-C", self.repo, "rm", "-q", "old.md"], check=True)
        self.stage("new.md", "SELECT 1;\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_utf16_file_without_a_bom_is_found(self):
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("step.sql", "SELECT 1 FROM FabrikamSQL01;\n".encode("utf-16-le"))
        self.assertEqual(self.run_check().returncode, 1)

    def test_staged_submodule_pointer_does_not_stop_the_check(self):
        self.write_deny("Contoso\n")
        self.stage("step.sql", "SELECT 1;\n")
        subprocess.run(
            ["git", "-C", self.repo, "update-index", "--add", "--cacheinfo",
             "160000,0123456789012345678901234567890123456789,vendor"],
            check=True,
        )
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_name_in_a_staged_submodule_pointer_path_is_found(self):
        self.write_deny("Contoso\n")
        self.stage("step.sql", "SELECT 1;\n")
        self.stage_pointer("contoso-vendor")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry 1", result.stdout)
        self.assertNotIn("contoso", result.stdout.casefold())

    def test_only_a_submodule_pointer_staged_is_not_reported_as_nothing_staged(self):
        self.write_deny("Contoso\n")
        self.stage_pointer("vendor")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Nothing is staged", result.stdout)

    def test_name_after_leading_nul_bytes_is_found(self):
        # A binary file can open with NUL bytes. That says nothing about the encoding of the text after it.
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("blob.bin", bytes(200) + b"runs on FabrikamSQL01\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("deny list entry 1", result.stdout)

    def test_name_in_utf16_text_after_a_nul_run_is_found_at_its_line(self):
        # A NUL run, then UTF-16LE text: the head is all NUL, so it must not decide the decoding (#27).
        self.write_deny("FabrikamSQL01\n")
        text = "one\r\ntwo\r\nruns on FabrikamSQL01\r\n"
        self.stage_bytes("blob.bin", bytes(200) + text.encode("utf-16-le"))
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("blob.bin: line 3: deny list entry 1", result.stdout)

    def test_name_after_an_odd_nul_run_is_found(self):
        # 199 NULs leave the one text byte of the head on the odd side, which read as UTF-16 big-endian.
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("blob.bin", bytes(199) + b"runs on FabrikamSQL01\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry 1", result.stdout)

    def test_name_after_one_byte_and_a_nul_run_is_found(self):
        # One 0x01 byte then 199 NULs: the head read as UTF-16 little-endian.
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("blob.bin", b"\x01" + bytes(199) + b"runs on FabrikamSQL01\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry 1", result.stdout)

    def test_utf16_bom_file_of_odd_length_is_found_and_does_not_crash(self):
        # A BOM then UTF-16LE text with one stray byte at the end used to raise UnicodeDecodeError.
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("blob.bin", b"\xff\xfe" + "runs on FabrikamSQL01\r\n".encode("utf-16-le") + b"x")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry 1", result.stdout)

    def test_blob_git_cannot_find_stops_the_check_with_its_id(self):
        # Never Clean: a staged blob that is gone from the object store stops the check with exit 2.
        self.write_deny("FabrikamSQL01\n")
        self.stage("step.sql", "-- FabrikamSQL01\n")
        blob_id = subprocess.run(
            ["git", "-C", self.repo, "rev-parse", ":step.sql"], check=True, capture_output=True, text=True,
        ).stdout.strip()
        loose = os.path.join(self.repo, ".git", "objects", blob_id[:2], blob_id[2:])
        os.chmod(loose, 0o666)
        os.remove(loose)
        result = self.run_check()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(blob_id, result.stderr)
        self.assertNotIn("Clean", result.stdout)

    def test_submodule_pointer_is_found_when_the_git_config_ignores_submodules(self):
        self.write_deny("Contoso\n")
        subprocess.run(["git", "-C", self.repo, "config", "diff.ignoreSubmodules", "all"], check=True)
        self.stage("step.sql", "SELECT 1;\n")
        self.stage_pointer("contoso-vendor")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("staged file 1: its path: deny list entry 1", result.stdout)

    def test_submodule_pointer_is_found_when_gitmodules_ignores_submodules(self):
        self.write_deny("Contoso\n")
        # An unstaged .gitmodules: git reads it from the working tree, and its text is never scanned.
        with open(os.path.join(self.repo, ".gitmodules"), "w", encoding="utf-8") as f:
            f.write('[submodule "contoso-vendor"]\n\tpath = contoso-vendor\n\turl = ../x\n\tignore = all\n')
        self.stage("step.sql", "SELECT 1;\n")
        self.stage_pointer("contoso-vendor")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("staged file 1: its path: deny list entry 1", result.stdout)

    def test_rename_to_a_path_with_a_name_is_found_at_its_path(self):
        # With rename detection on, a rename lists two paths for one entry. The check reads each entry as one.
        self.write_deny("Contoso\n")
        self.stage("a.sql", "SELECT 1;\n")
        subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
             "commit", "-q", "-m", "seed"],
            check=True,
        )
        subprocess.run(["git", "-C", self.repo, "mv", "a.sql", "contoso.sql"], check=True)
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("staged file 1: its path: deny list entry 1", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_utf16_big_endian_file_without_a_bom_is_found(self):
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("step.sql", "SELECT 1 FROM FabrikamSQL01;\n".encode("utf-16-be"))
        self.assertEqual(self.run_check().returncode, 1)

    def test_blobs_are_read_in_one_git_process(self):
        self.write_deny("FabrikamSQL01\n")
        for number in range(5):
            self.stage(f"file{number}.sql", "SELECT 1;\n")
        self.stage("file5.sql", "-- FabrikamSQL01\n")
        trace = os.path.join(self.temp.name, "trace.txt")
        result = self.run_check(env={**os.environ, "GIT_TRACE": trace})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("file5.sql: line 1: deny list entry 1", result.stdout)
        with open(trace, encoding="utf-8", errors="replace") as f:
            readers = [line for line in f if "git cat-file" in line]
        self.assertEqual(len(readers), 1, readers)

    def test_run_from_a_subfolder_with_diff_relative_set(self):
        self.write_deny("Contoso\n")
        subprocess.run(["git", "-C", self.repo, "config", "diff.relative", "true"], check=True)
        os.mkdir(os.path.join(self.repo, "sub"))
        self.stage("step.sql", "-- Contoso\n")
        result = self.run_check(cwd=os.path.join(self.repo, "sub"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_only_a_deletion_staged_is_not_reported_as_nothing_staged(self):
        self.write_deny("Contoso\n")
        self.stage("old.md", "x\n")
        subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
             "commit", "-q", "-m", "seed"],
            check=True,
        )
        subprocess.run(["git", "-C", self.repo, "rm", "-q", "old.md"], check=True)
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("Nothing is staged", result.stdout)


if __name__ == "__main__":
    unittest.main()
