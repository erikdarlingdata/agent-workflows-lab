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
        # One 0x01 byte then 199 NULs: the head has a NUL on its text side, so it decides nothing,
        # and the fallback drops the NULs and finds the name.
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("blob.bin", b"\x01" + bytes(199) + b"runs on FabrikamSQL01\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry 1", result.stdout)

    def test_utf16_bom_file_of_odd_length_is_found_and_does_not_crash(self):
        # A BOM then UTF-16LE text with one stray byte at the end: the stray byte is replaced, not an
        # error, so the name is found and the check prints no traceback.
        self.write_deny("FabrikamSQL01\n")
        self.stage_bytes("blob.bin", b"\xff\xfe" + "runs on FabrikamSQL01\r\n".encode("utf-16-le") + b"x")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry 1", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def check_shapes(self, deny, shapes):
        """Stage each (label, bytes) shape alone and require the hit on its line, and no other."""
        self.write_deny(deny + "\n")
        for label, raw, line in shapes:
            with self.subTest(label):
                self.stage_bytes("blob.bin", raw)
                result = self.run_check()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"blob.bin: line {line}: deny list entry 1", result.stdout)
                self.assertEqual(result.stdout.count("deny list entry"), 1, result.stdout)

    def test_utf16_bom_file_with_utf8_appended_is_found_at_its_line(self):
        # Two tools appending to one file: UTF-16 text with a BOM, then UTF-8 text (#112).
        # Even and odd total length. The UTF-8 text is read with the UTF-16 NULs dropped, so its line is 3.
        head = b"\xff\xfe" + "one\r\ntwo\r\n".encode("utf-16-le")
        self.check_shapes("FabrikamSQL01", [
            ("even", head + b"runs on FabrikamSQL01\r\n", 3),
            ("odd", head + b"runs on FabrikamSQL01\r\nx", 3),
        ])

    def test_latin1_name_after_utf16_text_is_found_only_by_the_cp1252_reading(self):
        # UTF-16 text with a BOM, then Latin-1 text. The head's pick is UTF-16, the UTF-8 reading turns the e-acute byte into a
        # replacement character, and the UTF-16 readings pair the bytes up wrong, so only the cp1252 reading finds the name (#123).
        head = b"\xff\xfe" + "one\r\n".encode("utf-16-le")
        self.check_shapes("café", [
            ("even", head + b"runs on caf\xe9\r\n", 2),
            ("odd", head + b"runs on caf\xe9\r\nx", 2),
        ])

    def test_greek_name_in_utf16_text_with_a_greek_letter_early_is_found(self):
        # No BOM, and a character above U+00FF in the first hundred characters: the head is no longer
        # UTF-16 by the NUL test, and dropping the NULs leaves the high byte of each Greek letter (#112).
        text = "Ωμέγα\r\ntwo\r\nruns on Φαβρικάμ\r\n"
        self.check_shapes("Φαβρικάμ", [
            ("little-endian", text.encode("utf-16-le"), 3),
            ("big-endian", text.encode("utf-16-be"), 3),
        ])

    def test_greek_name_in_utf16_text_after_a_nul_run_is_found_at_its_line(self):
        # A NUL run of 200 bytes or more, then UTF-16 text with or without a BOM, and a name above U+00FF (#112).
        # The NUL run is even or odd, which moves the UTF-16 pairs by one byte.
        text = "one\r\ntwo\r\nruns on Φαβρικάμ\r\n"
        shapes = []
        for run in (200, 201):
            shapes.append((f"{run} NUL, little-endian", bytes(run) + text.encode("utf-16-le"), 3))
            shapes.append((f"{run} NUL, BOM, little-endian", bytes(run) + b"\xff\xfe" + text.encode("utf-16-le"), 3))
            shapes.append((f"{run} NUL, big-endian", bytes(run) + text.encode("utf-16-be"), 3))
        self.check_shapes("Φαβρικάμ", shapes)

    def test_greek_name_in_utf8_text_with_a_stray_byte_is_found(self):
        # One bad byte makes the UTF-8 decode fail, and the fallback reads the whole file as cp1252,
        # which turns every Greek letter into two other characters (#112).
        raw = b"stray \xff byte\n" + "runs on Φαβρικάμ\n".encode("utf-8")
        self.check_shapes("Φαβρικάμ", [("stray byte", raw, 2)])

    def test_name_in_the_utf8_part_of_a_file_that_starts_in_utf16_is_found_in_a_named_file(self):
        # The same shape through a file named on the command line, which splits lines its own way.
        self.write_deny("FabrikamSQL01\n")
        self.stage("step.sql", "SELECT 1;\n")
        body = os.path.join(self.temp.name, "body.md")
        with open(body, "wb") as f:
            f.write(b"\xff\xfe" + "one\r\n".encode("utf-16-le") + b"runs on FabrikamSQL01\r\n")
        result = self.run_check(body)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("body.md: line 2: deny list entry 1", result.stdout)

    def test_a_hit_in_a_named_file_has_one_line_number_under_every_decoding(self):
        # A named file splits lines on CRLF, CR and LF only. U+0085 is a line break to str.splitlines, and
        # its bytes are two other characters under cp1252, so the same line used to get two numbers (#112).
        self.write_deny("FabrikamSQL01\n")
        self.stage("step.sql", "SELECT 1;\n")
        body = os.path.join(self.temp.name, "body.md")
        shapes = [
            ("U+0085", "one \u0085 x\nruns on FabrikamSQL01\n".encode("utf-8"), 2),
            ("form feed", b"one \x0c x\nruns on FabrikamSQL01\n", 2),
            ("CR only", b"one\rruns on FabrikamSQL01\r", 2),
            ("CRLF", b"one\r\nruns on FabrikamSQL01\r\n", 2),
        ]
        for label, raw, line in shapes:
            with self.subTest(label):
                with open(body, "wb") as f:
                    f.write(raw)
                result = self.run_check(body)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"body.md: line {line}: deny list entry 1", result.stdout)
                self.assertEqual(result.stdout.count("deny list entry"), 1, result.stdout)

    def test_clean_files_of_every_shape_stay_clean(self):
        # Scanning under more decodings must not turn text without a name into a hit.
        self.write_deny("FabrikamSQL01\nΦαβρικάμ\n")
        text = "one\r\ntwo\r\nSELECT 1 FROM sys.databases; -- Ωμέγα café\r\n"
        shapes = {
            "utf-8": text.encode("utf-8"),
            "utf-8 with a stray byte": b"\xff" + text.encode("utf-8"),
            "utf-16 BOM": b"\xff\xfe" + text.encode("utf-16-le"),
            "utf-16 BOM then utf-8": b"\xff\xfe" + text.encode("utf-16-le") + text.encode("utf-8"),
            "utf-16 little-endian": text.encode("utf-16-le"),
            "utf-16 big-endian": text.encode("utf-16-be"),
            "NUL run then utf-16": bytes(201) + text.encode("utf-16-le"),
            "NUL run": bytes(500),
        }
        for label, raw in shapes.items():
            with self.subTest(label):
                self.stage_bytes("blob.bin", raw)
                result = self.run_check()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Clean", result.stdout)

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

    def test_nothing_staged_and_no_file_named_is_not_reported_as_clean(self):
        # The check read nothing, so a zero exit and a "Clean" line would say that a check happened.
        self.write_deny("Contoso\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Nothing is staged", result.stdout)
        self.assertNotIn("Clean", result.stdout)

    def test_nothing_staged_with_a_named_file_still_checks_the_file(self):
        self.write_deny("Contoso\n")
        body = os.path.join(self.temp.name, "body.md")
        with open(body, "w", encoding="utf-8") as f:
            f.write("runs on Contoso\n")
        hit = self.run_check(body)
        self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
        with open(body, "w", encoding="utf-8") as f:
            f.write("nothing here\n")
        clean = self.run_check(body)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertIn("Clean", clean.stdout)

    def test_utf16_deny_list_with_no_bom_and_a_name_outside_latin1_finds_the_name(self):
        # A name in Cyrillic puts a non-NUL high byte in the first hundred characters, so the head check of decode_text does not
        # call the list UTF-16, and the old load read it as garbage that matched nothing.
        name = chr(0x41f) + chr(0x440) + chr(0x438) + chr(0x43c) + chr(0x435) + chr(0x440)
        for encoding in ("utf-16-le", "utf-16-be"):
            for text in ("Contoso\n" + name + "\n", name + "\r\n"):
                with self.subTest(encoding=encoding, text=repr(text)):
                    with open(self.deny, "wb") as f:
                        f.write(text.encode(encoding))
                    self.stage("notes.md", "runs on " + name + "\n")
                    result = self.run_check()
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("deny list entry", result.stdout)
                    self.assertNotIn(name, result.stdout)

    def test_utf8_and_cp1252_deny_lists_with_one_nul_byte_still_find_the_name(self):
        # One NUL is enough to put every NUL in one byte position, and the list was then read as UTF-16, so no name loaded and
        # a file that held a name read as clean. Main reads such a list as UTF-8 or cp1252 with the NUL dropped.
        cafe = "Caf" + chr(0xe9) + "Corp"
        lists = {
            "utf-8, NUL at the end": b"Contoso\nFabrikamSQL01\n\0",
            "utf-8, NUL after the first byte": b"C\0ontoso\nFabrikamSQL01\n",
            "utf-8, NUL at an even position in the middle": b"Contoso\nFabri\0kamSQL01\n",
            "utf-8, NUL at an odd position in the middle": b"Contoso\nFabrik\0amSQL01\n",
            "utf-8 BOM, NUL at the end": b"\xef\xbb\xbfContoso\nFabrikamSQL01\n\0",
            "utf-8, CRLF, NUL between two lines": b"Contoso\r\n\0FabrikamSQL01\r\n",
            "cp1252, NUL at the end": cafe.encode("cp1252") + b"\nFabrikamSQL01\n\0",
            "cp1252, NUL in the first name": cafe.encode("cp1252")[:3] + b"\0" + cafe.encode("cp1252")[3:] + b"\nFabrikamSQL01\n",
        }
        for label, raw in lists.items():
            with self.subTest(label):
                with open(self.deny, "wb") as f:
                    f.write(raw)
                self.stage("step.sql", "SELECT 1 FROM FABRIKAMSQL01.master.sys.databases;\n")
                result = self.run_check()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("deny list entry", result.stdout)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)
                self.stage("notes.md", "nothing from the client here\n")
                clean = self.run_check()
                self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)

    def test_utf8_list_with_one_nul_finds_a_name_that_only_the_cp1252_reading_has(self):
        # The first name has a byte that is not UTF-8, so decode_text reads the list as cp1252, and the NUL must not change that.
        name = "Caf" + chr(0xe9) + "Corp"
        with open(self.deny, "wb") as f:
            f.write(name.encode("cp1252") + b"\n\0")
        self.stage("notes.md", "client: " + name + "\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deny list entry", result.stdout)

    def test_utf16_deny_list_with_an_odd_byte_count_finds_its_names_and_no_name_hits_every_file(self):
        # The odd last byte was read as U+FFFD, on a line of its own, and a name of U+FFFD is in every file that has one in any of
        # its decodings. A file of plain ASCII with an odd length has one in its UTF-16 reading.
        cyrillic = chr(0x41f) + chr(0x440) + chr(0x438) + chr(0x43c) + chr(0x435) + chr(0x440)
        lists = {
            "little-endian, Cyrillic, stray byte at the end": ("Contoso\n" + cyrillic + "\n").encode("utf-16-le") + b"\x20",
            "big-endian, Cyrillic, stray byte at the end": ("Contoso\n" + cyrillic + "\n").encode("utf-16-be") + b"\x20",
            "little-endian, Cyrillic, no line break at the end": ("Contoso\n" + cyrillic).encode("utf-16-le") + b"\x20",
            "little-endian, Latin-1, stray byte at the end": "Contoso\nFabrikamSQL01\n".encode("utf-16-le") + b"\x20",
            "little-endian, Latin-1, stray byte at the start": b"\x20" + "Contoso\nFabrikamSQL01\n".encode("utf-16-le"),
        }
        for label, raw in lists.items():
            with self.subTest(label):
                with open(self.deny, "wb") as f:
                    f.write(raw)
                self.stage("clean.txt", "nothing from the client here\n")
                clean = self.run_check()
                self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)
                self.stage("notes.md", "runs on " + (cyrillic if "Cyrillic" in label else "FabrikamSQL01") + "\n")
                hit = self.run_check()
                self.assertEqual(hit.returncode, 1, hit.stdout + hit.stderr)
                self.assertIn("deny list entry", hit.stdout)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)

    def test_a_name_that_is_only_a_replacement_character_is_no_name(self):
        # A deny list of one line that is a replacement character has no name. The check must stop with exit 2, as for an empty
        # list, and not hit each file that holds a replacement character.
        with open(self.deny, "wb") as f:
            f.write("\ufffd\n".encode("utf-8"))
        self.stage("notes.md", "a bad byte: \ufffd\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no names", result.stdout)

    def test_a_line_of_replacement_characters_and_spaces_is_no_name(self):
        # Spaces between two replacement characters are left once the replacement characters are stripped. They are no name, and as a
        # name they would hit every file that has a space in it. Without the second strip the list below has a name and exits 1.
        for line in ("\ufffd \ufffd", "\ufffd\t \ufffd"):
            with self.subTest(line=repr(line)):
                self.write_deny(line + "\n")
                self.stage("notes.md", "nothing from the client here\n")
                result = self.run_check()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("no names", result.stdout)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)
                # With a real name beside it, a file with spaces and no name is clean.
                self.write_deny("Contoso\n" + line + "\n")
                self.stage("notes.md", "nothing from the client here\n")
                clean = self.run_check()
                self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)

    def test_a_list_read_two_ways_numbers_each_name_by_its_place_in_its_own_reading(self):
        # A list with one NUL byte and no BOM takes the UTF-16 reading as well as the main one. The UTF-16 reading is garbage with
        # a name in it, and the names of the joined text were numbered after it, so the second name of the file was entry 3.
        plain = os.path.join(self.temp.name, "plain.txt")
        with open(plain, "wb") as f:
            f.write(b"Contoso\nFabrikamSQL01\n")
        with open(self.deny, "wb") as f:
            f.write(b"Contoso\nFabrikamSQL01\n\0")
        self.stage("step.sql", "SELECT 1 FROM FABRIKAMSQL01.master.sys.databases;\n")
        two_ways = self.run_check()
        one_way = subprocess.run([sys.executable, SCRIPT, plain], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(one_way.returncode, 1, one_way.stdout + one_way.stderr)
        self.assertIn("deny list entry 2", one_way.stdout)
        self.assertEqual(two_ways.stdout, one_way.stdout)

    def test_a_name_that_both_readings_have_is_reported_once_under_its_place_in_the_file(self):
        # A UTF-16 list with no BOM and a Cyrillic name takes both readings, and "Contoso" is a name in each of them.
        cyrillic = chr(0x41f) + chr(0x440) + chr(0x438) + chr(0x43c) + chr(0x435) + chr(0x440)
        plain = os.path.join(self.temp.name, "plain.txt")
        with open(plain, "w", encoding="utf-8", newline="\n") as f:
            f.write("Contoso\n" + cyrillic + "\n")
        self.stage("notes.md", "runs on Contoso\nand on " + cyrillic + "\n")
        one_way = subprocess.run([sys.executable, SCRIPT, plain], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(one_way.returncode, 1, one_way.stdout + one_way.stderr)
        self.assertEqual(one_way.stdout.count("deny list entry"), 2, one_way.stdout)
        for encoding in ("utf-16-le", "utf-16-be"):
            with self.subTest(encoding=encoding):
                with open(self.deny, "wb") as f:
                    f.write(("Contoso\n" + cyrillic + "\n").encode(encoding))
                two_ways = self.run_check()
                self.assertEqual(two_ways.stdout, one_way.stdout)
                self.assertNotIn(cyrillic, two_ways.stdout)

    def run_plain_copy(self, text):
        # The same list saved as UTF-8: one reading, and the entry numbers a reader counts in the file.
        plain = os.path.join(self.temp.name, "plain.txt")
        with open(plain, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return subprocess.run([sys.executable, SCRIPT, plain], cwd=self.repo, capture_output=True, text=True)

    def test_a_utf16_list_with_a_name_cut_by_a_line_end_byte_prints_the_entry_number_of_the_file_once(self):
        # A UTF-16 list with no BOM and a first name that holds U+040A (low byte 0x0A) or U+040D (low byte 0x0D). The main reading
        # drops the NULs and reads the bytes one at a time, so it cuts that name in two and every later name is one place too low
        # in it. FabrikamSQL01 is entry 2 of the file. Main reading first printed entry 3, and with no dedupe it printed both.
        for char in (chr(0x40a), chr(0x40d)):
            text = "Contoso" + char + "Alpha\nFabrikamSQL01\n"
            self.stage("step.sql", "SELECT 1 FROM FABRIKAMSQL01.master.sys.databases;\n")
            one_way = self.run_plain_copy(text)
            self.assertEqual(one_way.returncode, 1, one_way.stdout + one_way.stderr)
            self.assertIn("deny list entry 2", one_way.stdout)
            for encoding in ("utf-16-le", "utf-16-be"):
                with self.subTest(char=hex(ord(char)), encoding=encoding):
                    with open(self.deny, "wb") as f:
                        f.write(text.encode(encoding))
                    two_ways = self.run_check()
                    self.assertEqual(two_ways.returncode, 1, two_ways.stdout + two_ways.stderr)
                    self.assertEqual(two_ways.stdout.count("deny list entry"), 1, two_ways.stdout)
                    self.assertEqual(two_ways.stdout, one_way.stdout)
            subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)

    def test_a_name_listed_twice_in_one_reading_prints_both_entries(self):
        # Dedupe is across readings. A repeat inside one reading is two entries of the file, and the file has a line for each.
        cyrillic = chr(0x41f) + chr(0x440) + chr(0x438) + chr(0x43c) + chr(0x435) + chr(0x440)
        self.stage("notes.md", "runs on Contoso\n")
        lists = {
            "utf-8": "Contoso\nFabrikamSQL01\nContoso\n",
            "utf-16, two readings": "Contoso\n" + cyrillic + "\nContoso\n",
        }
        for label, text in lists.items():
            one_way = self.run_plain_copy(text)
            self.assertEqual(one_way.returncode, 1, one_way.stdout + one_way.stderr)
            self.assertEqual(one_way.stdout.count("deny list entry"), 2, one_way.stdout)
            self.assertIn("deny list entry 1", one_way.stdout)
            self.assertIn("deny list entry 3", one_way.stdout)
            encodings = ("utf-16-le", "utf-16-be") if label.startswith("utf-16") else ("utf-8",)
            for encoding in encodings:
                with self.subTest(label=label, encoding=encoding):
                    with open(self.deny, "wb") as f:
                        f.write(text.encode(encoding))
                    result = self.run_check()
                    self.assertEqual(result.stdout, one_way.stdout)

    def test_the_check_source_is_ascii_only(self):
        # A raw U+FFFD or other non-ASCII character in a comment or a string can come back with an editor's save. Write one as chr().
        with open(SCRIPT, "rb") as f:
            raw = f.read()
        self.assertEqual([offset for offset, byte in enumerate(raw) if byte > 0x7f], [])

    def test_utf16_deny_list_with_a_bom_finds_its_first_name(self):
        # U+FEFF left on the first name means that name never matches. Little-endian and big-endian, Latin-1 names, first name in the file.
        for label, raw in (("little-endian", b"\xff\xfe" + "ContosoProd\nFabrikamSQL01\n".encode("utf-16-le")),
                           ("big-endian", b"\xfe\xff" + "ContosoProd\nFabrikamSQL01\n".encode("utf-16-be"))):
            with self.subTest(label):
                with open(self.deny, "wb") as f:
                    f.write(raw)
                self.stage("step.sql", "SELECT 1 FROM contosoprod.master.sys.databases;\n")
                result = self.run_check()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("deny list entry 1", result.stdout)
                subprocess.run(["git", "-C", self.repo, "reset", "-q"], check=True)


if __name__ == "__main__":
    unittest.main()
