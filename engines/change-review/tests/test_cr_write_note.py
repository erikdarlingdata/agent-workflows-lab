"""Test of cr_write_note.py: the note of one change set (#147 section 5, step 15, R10, #191).

    python -B engines/change-review/tests/test_cr_write_note.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import crcase as cc

import cr_common  # noqa: E402  (named here so that a mutation run of cr_common.folder_of reaches these cases, 302-L3)
import cr_write_note  # noqa: E402

NOTE = {"server": cc.SERVER, "change_key": cc.KEY, "verdict": "regression"}
MARKDOWN = "# Change note\n\nVerdict: regression\n"
DOC = {"server": cc.SERVER, "change_key": cc.KEY, "note": NOTE, "markdown": MARKDOWN}


class TheNote(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "notes"  # a folder of its own, so a path that climbs out of it lands in the temporary folder
        self.dir.mkdir()
        self.folder = self.dir / cc.SERVER

    def write(self, doc=None):
        return cr_write_note.run(DOC if doc is None else doc, cc.CONFIG, note_dir=self.dir)

    def test_the_two_files_are_written_under_the_server_and_key_and_no_temporary_file_is_left(self):
        out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, "noted"))
        self.assertEqual(out["written"], [f"{cc.KEY}.md", f"{cc.KEY}.json"])
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), MARKDOWN)
        self.assertEqual(json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8")), NOTE)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])

    def test_a_median_and_a_change_that_arrive_as_whole_numbers_are_written_as_floats(self):
        # #249: a body that went through JavaScript holds 300 for 300.0, and the file must be the same text as the one the driver writes.
        metric = {"name": "wait", "judged": True, "medians": {"baseline": 100, "current": 400.5, "confirm": None}, "change_absolute": 300,
                  "change_relative": 3, "confirm_change_absolute": None, "samples": 4}
        self.write({**DOC, "note": {**NOTE, "per_metric": [metric]}})
        text = (self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8")
        for want in ('"baseline": 100.0', '"current": 400.5', '"confirm": null', '"change_absolute": 300.0', '"change_relative": 3.0', '"samples": 4\n'):
            self.assertIn(want, text)

    def test_a_note_that_is_there_is_kept_and_the_answer_is_already_noted(self):
        self.write()
        out = self.write({**DOC, "markdown": "# Another text\n", "note": {**NOTE, "verdict": "no effect"}})
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("ok", True, "already_noted", []))
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), MARKDOWN)
        self.assertEqual(json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8"))["verdict"], "regression")

    def test_a_call_that_finds_exactly_one_final_file_removes_it_and_writes_the_pair_again_from_its_own_text(self):
        # C51.2 of #123 (L7 of the review of PR 195): a call that stopped between its two moves leaves one file. The claim step lets
        # one call through for the key, so that call writes its own pair, and the change is not stuck for good.
        other = {**DOC, "markdown": "# Another text\n", "note": {**NOTE, "verdict": "no effect"}}
        for gone, kept in (("json", "md"), ("md", "json")):
            with self.subTest(missing=gone):
                self.write()
                (self.folder / f"{cc.KEY}.{gone}").unlink()
                out = self.write(other)
                self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]),
                                 ("ok", True, "noted", [f"{cc.KEY}.md", f"{cc.KEY}.json"]))
                self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])
                self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), "# Another text\n")
                self.assertEqual(json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8"))["verdict"], "no effect")
                self.assertEqual(len(out["reasons"]), 2)
                self.assertIn(f"only {cc.KEY}.{kept} of the note was there", out["reasons"][1])
                (self.folder / f"{cc.KEY}.md").unlink()
                (self.folder / f"{cc.KEY}.json").unlink()

    def test_a_write_that_fails_for_the_json_places_no_file_and_removes_the_temporary_files_of_the_call(self):
        class WriteFails:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

            def write(self, text):
                raise OSError("disk full")

        def opens(path, mode, **kwargs):
            f = open(path, mode, **kwargs)
            return WriteFails(f) if ".json." in Path(path).name else f
        with mock.patch.object(cr_write_note, "open", opens, create=True):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_json_move_that_fails_after_the_md_move_removes_the_md_so_neither_file_is_left(self):
        real = os.replace

        def replace(src, dst):
            if str(dst).endswith(".json"):
                raise OSError("disk gone")
            real(src, dst)
        with mock.patch.object(cr_write_note.os, "replace", replace):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))
        self.assertEqual(list(self.folder.iterdir()), [])
        out = self.write()  # the key is free: the next call writes the whole note from its own text
        self.assertEqual((out["outcome"], out["written"]), ("noted", [f"{cc.KEY}.md", f"{cc.KEY}.json"]))

    def test_an_md_that_cannot_be_removed_is_named_as_left_and_the_answer_is_not_write_failed(self):
        real_replace, real_unlink = os.replace, Path.unlink

        def replace(src, dst):
            if str(dst).endswith(".json"):
                raise OSError("disk gone")
            real_replace(src, dst)

        def unlink(path, missing_ok=False):
            if path.name == f"{cc.KEY}.md":
                raise PermissionError("held open")
            real_unlink(path, missing_ok=missing_ok)
        with mock.patch.object(cr_write_note.os, "replace", replace), mock.patch.object(Path, "unlink", unlink):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_left_file", [f"{cc.KEY}.md"]))
        self.assertEqual([p.name for p in self.folder.iterdir()], [f"{cc.KEY}.md"])
        self.assertEqual(len(out["reasons"]), 1)
        self.assertIn("could not be removed", out["reasons"][0])
        self.assertIn("stays started", out["reasons"][0])

    def test_a_lone_json_then_a_failed_json_move_and_a_failed_md_removal_leaves_no_note_of_two_verdicts(self):
        # M1 of the review of PR 308: a person removed the .md of a note, which left a lone .json (regression). The next call (no effect)
        # moved its .md into place, its .json move failed and the removal of its .md failed, so the new .md stood beside the old .json.
        self.write()
        (self.folder / f"{cc.KEY}.md").unlink()
        other = {**DOC, "markdown": "# Another text\n", "note": {**NOTE, "verdict": "no effect"}}
        real_replace, real_unlink = os.replace, Path.unlink

        def replace(src, dst):
            if str(dst).endswith(".json"):
                raise OSError("disk gone")
            real_replace(src, dst)

        def unlink(path, missing_ok=False):
            if path.name == f"{cc.KEY}.md":
                raise PermissionError("held open")
            real_unlink(path, missing_ok=missing_ok)
        with mock.patch.object(cr_write_note.os, "replace", replace), mock.patch.object(Path, "unlink", unlink):
            out = self.write(other)
        self.assertEqual((out["outcome"], out["written"]), ("write_left_file", [f"{cc.KEY}.md"]))
        self.assertEqual([p.name for p in self.folder.iterdir()], [f"{cc.KEY}.md"])  # the old .json is gone, so the .md is a lone file
        out = self.write(other)
        self.assertEqual((out["outcome"], out["written"]), ("noted", [f"{cc.KEY}.md", f"{cc.KEY}.json"]))
        self.assertEqual(json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8"))["verdict"], "no effect")
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), "# Another text\n")

    def test_a_lone_file_that_cannot_be_removed_is_write_failed_and_nothing_is_placed(self):
        self.write()
        (self.folder / f"{cc.KEY}.md").unlink()
        real_unlink = Path.unlink

        def unlink(path, missing_ok=False):
            if path.name == f"{cc.KEY}.json":
                raise PermissionError("held open")
            real_unlink(path, missing_ok=missing_ok)
        with mock.patch.object(Path, "unlink", unlink):
            out = self.write({**DOC, "note": {**NOTE, "verdict": "no effect"}})
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))
        self.assertEqual([p.name for p in self.folder.iterdir()], [f"{cc.KEY}.json"])

    def test_a_write_that_fails_after_a_lone_file_was_removed_says_in_a_reason_that_the_lone_file_is_gone(self):
        # L1 of the review of PR 308: the removal worked and the write failed, so the answer is write_failed and no file is there.
        for gone, kept in (("md", "json"), ("json", "md")):
            with self.subTest(missing=gone):
                self.write()
                (self.folder / f"{cc.KEY}.{gone}").unlink()
                with mock.patch.object(cr_write_note.os, "replace", side_effect=OSError("disk gone")):
                    out = self.write()
                self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))
                self.assertEqual(list(self.folder.iterdir()), [])
                self.assertEqual(len(out["reasons"]), 2)
                self.assertIn(f"{cc.KEY}.{kept}, the only file of the note that was there, was removed", out["reasons"][1])

    def test_a_lone_file_that_another_writer_removes_after_the_check_is_not_an_index_error(self):
        # Review of PR 321 (#123): the lone file is gone between lone_file_reason and the listing of what is there. The listing is
        # empty, with no real race: the patched lone_file_reason removes the file the way a second writer would.
        real_reason = cr_write_note.lone_file_reason

        def reason_then_gone(paths):
            reason = real_reason(paths)
            (self.folder / f"{cc.KEY}.json").unlink()
            return reason
        for fails in (False, True):
            with self.subTest(write_fails=fails):
                self.write()
                (self.folder / f"{cc.KEY}.md").unlink()
                with mock.patch.object(cr_write_note, "lone_file_reason", reason_then_gone):
                    if fails:
                        with mock.patch.object(cr_write_note.os, "replace", side_effect=OSError("disk gone")):
                            out = self.write()
                    else:
                        out = self.write()
                if fails:
                    self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))
                    self.assertEqual(len(out["reasons"]), 1)
                    self.assertEqual(list(self.folder.iterdir()), [])
                else:
                    self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, "noted"))
                    self.assertEqual(sorted(out["written"]), [f"{cc.KEY}.json", f"{cc.KEY}.md"])
                    self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])
                    for p in self.folder.iterdir():
                        p.unlink()

    def test_a_write_that_fails_with_no_lone_file_has_no_line_about_a_removed_file(self):
        with mock.patch.object(cr_write_note.os, "replace", side_effect=OSError("disk gone")):
            out = self.write()
        self.assertEqual(out["outcome"], "write_failed")
        self.assertEqual(len(out["reasons"]), 1)

    def test_a_crash_before_the_move_leaves_no_file_under_the_final_name(self):
        with mock.patch.object(cr_write_note.os, "replace", side_effect=OSError("disk gone")):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "write_failed"))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_the_file_is_written_whole_to_a_temporary_name_of_this_call_before_it_is_moved(self):
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append((Path(src).name, Path(src).read_text(encoding="utf-8")[:10], Path(dst).exists()))
            real(src, dst)
        with mock.patch.object(cr_write_note.os, "replace", replace):
            self.write()
        name, head, final_there = seen[0]
        self.assertRegex(name, rf"^{cc.KEY}\.md\.{os.getpid()}\.[0-9a-f]{{8}}\.tmp$")
        self.assertEqual((head, final_there), (MARKDOWN[:10], False))

    def leave_temporary_files(self, md="claim A md\n", js='{"claim": "A"}'):
        """The state of a claim that died after it wrote its temporary files under the fixed names of the old code, or that is still
        writing them: the files of another claim of this key. No call of this step may read, move, change or remove them."""
        self.folder.mkdir()
        (self.folder / f"{cc.KEY}.md.tmp").write_text(md, encoding="utf-8")
        (self.folder / f"{cc.KEY}.json.tmp").write_text(js, encoding="utf-8")
        return {name: (self.folder / name).read_bytes() for name in (f"{cc.KEY}.md.tmp", f"{cc.KEY}.json.tmp")}

    def temporary_files_are_as_left(self, left):
        self.assertEqual({name: (self.folder / name).read_bytes() for name in left}, left)

    def test_an_already_done_answer_makes_no_final_file_from_a_temporary_pair_that_may_be_another_claims(self):
        left = self.leave_temporary_files()
        out = self.write({**DOC, "already_done": True, "markdown": "# Claim B text\n"})
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("ok", True, "already_noted", []))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), sorted(left))
        self.temporary_files_are_as_left(left)
        for kind in ("md", "json"):
            self.assertEqual(len([r for r in out["reasons"] if f"{cc.KEY}.{kind} is not there" in r]), 1, out["reasons"])

    def test_an_already_done_answer_does_not_turn_a_truncated_temporary_file_into_the_missing_final_file(self):
        left = self.leave_temporary_files(js='{"server": "lab-f", "change_k')  # the json copy that a crash cut short
        (self.folder / f"{cc.KEY}.md").write_text("final\n", encoding="utf-8")
        out = self.write({**DOC, "already_done": True})
        self.assertEqual((out["status"], out["outcome"], out["written"]), ("ok", "already_noted", []))
        self.assertFalse((self.folder / f"{cc.KEY}.json").exists())
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), "final\n")
        self.temporary_files_are_as_left(left)
        self.assertEqual(len([r for r in out["reasons"] if "is not there" in r]), 1, out["reasons"])
        self.assertIn(f"{cc.KEY}.json is not there", out["reasons"][0])

    def test_an_already_done_answer_with_both_files_there_answers_so_and_leaves_every_temporary_file_alone(self):
        self.write()
        (self.folder / f"{cc.KEY}.md.tmp").write_text("another claim's\n", encoding="utf-8")
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        out = self.write({**DOC, "already_done": True})
        self.assertEqual((out["status"], out["outcome"], out["written"], out["reasons"]), ("ok", "already_noted", [], ["both files of the note are there"]))
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)

    def test_a_temporary_file_of_another_name_is_left_alone_and_the_note_is_written_beside_it(self):
        left = self.leave_temporary_files(md="planted md\n", js="planted json")
        out = self.write()
        self.assertEqual((out["status"], out["outcome"], out["written"]), ("ok", "noted", [f"{cc.KEY}.md", f"{cc.KEY}.json"]))
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), MARKDOWN)
        self.assertEqual(json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8")), NOTE)
        self.temporary_files_are_as_left(left)
        self.assertEqual(len(list(self.folder.iterdir())), 4)

    def test_a_note_that_is_there_leaves_a_temporary_file_of_another_claim_alone(self):
        self.write()
        (self.folder / f"{cc.KEY}.md.tmp").write_text("another claim's\n", encoding="utf-8")
        out = self.write()
        self.assertEqual(out["outcome"], "already_noted")
        self.assertEqual((self.folder / f"{cc.KEY}.md.tmp").read_text(encoding="utf-8"), "another claim's\n")

    def test_the_temporary_file_is_created_exclusively_so_an_existing_file_of_its_name_is_never_opened(self):
        self.folder.mkdir()
        taken = self.folder / "taken.tmp"
        taken.write_text("not this call's\n", encoding="utf-8")
        with mock.patch.object(cr_write_note, "tmp_name", lambda final: taken):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "write_failed"))
        self.assertEqual(taken.read_text(encoding="utf-8"), "not this call's\n")
        self.assertEqual([p.name for p in self.folder.iterdir()], ["taken.tmp"])

    def test_a_claim_whose_move_comes_after_another_claim_placed_the_files_is_not_write_failed(self):
        # Claim B (same key, a stale take over) writes and places both files between claim A's write and A's os.replace.
        real = os.replace
        state = {"b_ran": False}

        def replace(src, dst):
            if not state["b_ran"]:
                state["b_ran"] = True
                placed = cr_write_note.settle(cr_write_note.cr.note_paths(cc.SERVER, cc.KEY, self.dir),
                                              {"md": "# Claim B\n", "json": json.dumps({**NOTE, "verdict": "claim b"}) + "\n"})
                self.assertEqual(len(placed), 2)
            real(src, dst)
        with mock.patch.object(cr_write_note.os, "replace", replace):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, "noted"))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])
        json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8"))  # whole, whichever claim's it is
        self.assertTrue((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8").endswith("\n"))

    def test_a_server_name_never_makes_a_path(self):
        for server in ("..", ".", "a/b", "a\\b", "x:y"):
            with self.subTest(server=server):
                doc = {**DOC, "server": server, "note": {**NOTE, "server": server}}
                out = self.write(doc)
                if server in ("..", "."):
                    self.assertEqual(out["outcome"], "bad_input")
                else:
                    self.assertEqual(out["outcome"], "noted")
                    self.assertEqual([p.name for p in self.dir.iterdir() if p.name != cc.SERVER], [cr_write_note.cr.folder_of(server)])
                    self.assertFalse((self.dir.parent / f"{cc.KEY}.md").exists())
                for child in self.dir.iterdir():
                    if child.name != cc.SERVER:
                        for f in child.iterdir():
                            f.unlink()
                        child.rmdir()

    def test_a_windows_device_name_or_a_trailing_dot_is_written_as_a_folder_of_its_own(self):
        # C32.1 of #123: con, nul and the like open a device on Windows, and a trailing dot is dropped there, so `srv.` shared the folder
        # of `srv`.
        folders = {"con": "%63on", "NUL": "%4EUL", "Com1": "%43om1", "lpt9": "%6Cpt9", "aux.txt": "%61ux.txt", "srv.": "srv%2E",
                   "srv..": "srv.%2E", "console": "console", "com10": "com10", "com0": "com0", "lpt": "lpt", "my.con": "my.con",
                   "a~b": "a%7Eb", "~": "%7E"}
        for server, folder in folders.items():
            with self.subTest(server=server):
                self.assertEqual(cr_common.folder_of(server), folder)
                doc = {**DOC, "server": server, "note": {**NOTE, "server": server}}
                self.assertEqual(self.write(doc)["outcome"], "noted")
                self.assertTrue((self.dir / folder / f"{cc.KEY}.json").exists())
        self.assertNotEqual(cr_common.folder_of("srv."), cr_common.folder_of("srv"))
        # 302-L2: quote keeps "~", and the folder is documented as %XX for every character that is not a letter, digit, dot, dash or
        # underscore, so "~" is %7E and decodes back.
        self.assertEqual(urllib.parse.unquote(cr_common.folder_of("a~b")), "a~b")

    def test_a_long_server_name_is_a_folder_that_fits_a_windows_path_and_stays_its_own(self):
        # A name of 300 characters, or 100 characters of 6 escaped characters each, made a folder name that Windows refuses, so the write
        # after the model call failed every hour. The folder is cut at an escape and ends in the hash of the whole name.
        limit = cr_common.MAX_FOLDER
        # The cut is at 83 characters: the first name ends it on a "%", the second inside an escape, and the third on a whole one.
        names = ["s" * 300, "\u00e9" * 100, "a" * 82 + "\u00e9" * 20, "a" * 81 + "\u00e9" * 20, "a" * 80 + "\u00e9" * 20]
        for server in names + ["s" * (limit + 1)]:
            with self.subTest(server=server[:12], length=len(server)):
                folder = cr_common.folder_of(server)
                self.assertLessEqual(len(folder), limit)
                self.assertRegex(folder, r"^(?:[A-Za-z0-9._-]|%[0-9A-F]{2})*~[0-9a-f]{16}$")
                self.assertEqual(folder, cr_common.folder_of(server))
                doc = {**DOC, "server": server, "note": {**NOTE, "server": server}}
                self.assertEqual(self.write(doc)["outcome"], "noted")
                self.assertTrue((self.dir / folder / f"{cc.KEY}.json").exists())
        self.assertNotEqual(cr_common.folder_of("s" * 300), cr_common.folder_of("s" * 300 + "t"))
        self.assertEqual(cr_common.folder_of("s" * limit), "s" * limit)

    def test_a_lone_surrogate_in_the_note_is_escaped_and_the_note_is_written(self):
        # A JSON string can hold a lone surrogate, UTF-8 cannot write it, and the write raised ValueError with no outcome (the claim
        # stayed started and the model was asked again every hour). The .md holds the escape the .json holds.
        out = self.write({**DOC, "markdown": "# Note\n\nWait name: bad\ud800name and \udfff\n", "note": {**NOTE, "text": "bad\ud800name"}})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, "noted"))
        text = (self.folder / f"{cc.KEY}.md").read_bytes().decode("utf-8")
        self.assertEqual(text, "# Note\n\nWait name: bad\\ud800name and \\udfff\n")
        self.assertIn("bad\\ud800name", (self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8"))

    def test_a_text_that_cannot_be_encoded_ends_in_write_failed_and_not_in_a_crash(self):
        def settle_that_cannot_encode(paths, texts):
            raise UnicodeEncodeError("utf-8", "x", 0, 1, "surrogates not allowed")
        with mock.patch.object(cr_write_note, "settle", settle_that_cannot_encode):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))
        self.assertIn("UnicodeEncodeError", out["reasons"][0])

    def test_an_input_that_is_not_valid_writes_nothing(self):
        for doc in ({}, {**DOC, "change_key": "AB" * 32, "note": {**NOTE, "change_key": "AB" * 32}},
                    {**DOC, "change_key": "ab" * 31, "note": {**NOTE, "change_key": "ab" * 31}}, {**DOC, "note": {**NOTE, "change_key": "cd" * 32}},
                    {**DOC, "note": {**NOTE, "server": "other"}}, {**DOC, "note": []}, {**DOC, "markdown": " "}, {**DOC, "markdown": 1},
                    {**DOC, "x": 1},
                    *({**DOC, "change_key": hostile, "note": {**NOTE, "change_key": hostile}} for hostile in cc.HOSTILE_KEYS)):
            with self.subTest(doc=str(doc)[:60]):
                out = self.write(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_command_line_stops_on_a_bad_input_and_writes_no_file(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_write_note.py")], input=b'{"server": "x"}', capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn(b'"bad_input"', done.stdout)


class TheEndOfTheClaim(unittest.TestCase):
    """CR3 on #147: with `ledger_run_key` and `attempts` the step ends the claim itself, after the write, with finish_step."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "notes"
        self.dir.mkdir()
        self.sent = []
        self.refuse = False

    def write(self, doc=None, **more):
        def sqlcmd_call(procedure, tsql, settings):
            self.sent.append((procedure, tsql))
            if self.refuse:
                raise cr_write_note.ledger_step.LedgerFailure("error", "finish_step failed with exit code 1: the ledger refused this call")
            return ["1", "x", "finished", "t"]
        with mock.patch.object(cr_write_note.ledger_step, "sqlcmd_call", sqlcmd_call):
            return cr_write_note.run({**(DOC if doc is None else doc), **more}, cc.CONFIG, note_dir=self.dir, settings={})

    def test_a_note_that_is_written_ends_the_claim_finished_with_the_attempt_of_the_claim(self):
        out = self.write(ledger_run_key="n8n:run-1", attempts=3)
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["finish_step"]), ("ok", True, "noted", "finished"))
        self.assertEqual([p for p, _ in self.sent], ["finish_step"])
        tsql = self.sent[0][1]
        for text in ("@run_key = N'n8n:run-1'", f"@effect_key = N'change-review:{cc.KEY}'", "@attempt = 3", "@step_status = 'finished'"):
            self.assertIn(text, tsql)

    def test_the_largest_attempt_that_finish_step_accepts_ends_the_claim(self):
        # 302-L3: the check of attempts takes 1 to 1000000, and the top of the range was not tried.
        out = self.write(ledger_run_key="n8n:run-1", attempts=1000000)
        self.assertEqual((out["outcome"], out["finish_step"]), ("noted", "finished"))
        self.assertIn("@attempt = 1000000", self.sent[0][1])

    def test_a_note_that_was_already_there_also_ends_the_claim_finished(self):
        self.write()
        self.sent.clear()
        out = self.write(ledger_run_key="n8n:run-1", attempts=1)
        self.assertEqual((out["outcome"], out["finish_step"]), ("already_noted", "finished"))
        self.assertEqual([p for p, _ in self.sent], ["finish_step"])

    def test_a_write_that_failed_with_no_final_file_ends_the_claim_failed_so_the_next_run_can_write(self):
        (self.dir / cc.SERVER).write_text("a file where the folder of the note should be\n")  # the folder cannot be made (C51.2: one file is no longer a failure)
        out = self.write(ledger_run_key="n8n:run-1", attempts=1)
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["finish_step"]), ("error", False, "write_failed", "failed"))
        self.assertIn("@step_status = 'failed'", self.sent[0][1])

    def test_a_file_of_this_call_that_could_not_be_removed_sends_no_finish_step_and_the_claim_stays_started(self):
        left = cr_write_note.FileLeft(f"{cc.KEY}.md", OSError("moved"), OSError("removal"))
        with mock.patch.object(cr_write_note, "settle", side_effect=left):
            out = self.write(ledger_run_key="n8n:run-1", attempts=1)
        self.assertEqual((out["outcome"], out["finish_step"]), ("write_left_file", None))
        self.assertEqual(self.sent, [])

    def test_a_finish_step_that_the_ledger_refuses_is_ledger_failed_with_the_note_on_disk(self):
        self.refuse = True
        out = self.write(ledger_run_key="n8n:run-1", attempts=1)
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["finish_step"]), ("error", False, "ledger_failed", None))
        self.assertTrue((self.dir / cc.SERVER / f"{cc.KEY}.json").exists())
        self.assertIn("claim stays started", " ".join(out["reasons"]))

    def test_one_of_the_two_ledger_fields_writes_nothing_and_calls_nothing(self):
        for field in ({"ledger_run_key": "n8n:run-1"}, {"attempts": 1}):
            out = self.write(**field)
            self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        self.assertEqual(self.sent, [])
        self.assertFalse((self.dir / cc.SERVER).exists())

    def test_a_run_key_that_fails_the_character_rule_is_bad_input_with_no_file_and_no_ledger_call(self):
        for bad in ("n8n:run-1', @step_status = 'failed' --", "x y", "", "a" * 201, None, 7):
            self.sent.clear()
            out = self.write(ledger_run_key=bad, attempts=1)
            self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"), repr(bad))
            self.assertEqual(self.sent, [], repr(bad))
            self.assertFalse((self.dir / cc.SERVER).exists(), repr(bad))

    def test_with_neither_field_no_ledger_call_is_made_and_the_answer_has_no_finish_step(self):
        out = self.write()
        self.assertEqual((out["outcome"], "finish_step" in out, self.sent), ("noted", False, []))

    def test_a_bad_attempt_is_bad_input_with_no_file_and_no_ledger_call(self):
        # C58.2 and C61.3 of #123: the check came after the write, so attempts 0 left both files and answered ledger_failed.
        for attempts in (0, True, "1", None, 1000001):
            self.sent.clear()
            out = self.write(ledger_run_key="n8n:run-1", attempts=attempts)
            self.assertEqual((out["status"], out["continue"], out["outcome"], self.sent), ("precondition", False, "bad_input", []), repr(attempts))
            self.assertFalse((self.dir / cc.SERVER).exists(), repr(attempts))


class PatchPair:
    """Two patches applied together, as one patch for crcase.caught."""

    def __init__(self, first, second):
        self.first, self.second = first, second

    def __enter__(self):
        self.first.__enter__()
        self.second.__enter__()

    def __exit__(self, *exc):
        self.second.__exit__(*exc)
        self.first.__exit__(*exc)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_settle = cr_write_note.settle

        def final_names_written_directly(paths, texts):
            for kind in ("md", "json"):
                paths[kind].parent.mkdir(parents=True, exist_ok=True)
                paths[kind].write_text(texts[kind], encoding="utf-8")
            return [paths["md"].name, paths["json"].name]

        def settle_one_kind_after_the_other(paths, texts):
            """The settle of 66e8251: each kind is written and placed in turn, so a .json that fails leaves the .md placed."""
            placed, made = [], []
            try:
                for kind in ("md", "json"):
                    final = paths[kind]
                    final.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cr_write_note.tmp_name(final)
                    with getattr(cr_write_note, "open", open)(tmp, "x", encoding="utf-8", newline="\n") as f:  # a test may patch its open
                        made.append(tmp)
                        f.write(texts[kind])
                    os.replace(tmp, final)
                    made.remove(tmp)
                    placed.append(final.name)
            finally:
                for tmp in made:
                    tmp.unlink()
            return placed

        def settle_that_keeps_the_md(paths, texts):
            """The pair is written first, but a .json move that fails leaves the .md that was placed."""
            real_unlink = Path.unlink

            def unlink_not_the_final_md(path, missing_ok=False):
                if path.name.endswith(".md"):
                    return
                real_unlink(path, missing_ok=missing_ok)
            with mock.patch.object(Path, "unlink", unlink_not_the_final_md):
                return real_settle(paths, texts)

        def settle_that_calls_a_left_file_write_failed(paths, texts):
            try:
                return real_settle(paths, texts)
            except cr_write_note.FileLeft as e:
                raise OSError(str(e))

        real_lone_reason = cr_write_note.lone_file_reason

        def lone_reason_that_refuses_one_file(paths):
            """One final file is refused, as before C51.2 (settle never sees one, since remove_lone_file clears it first)."""
            if sum(p.exists() for p in paths.values()) == 1:
                raise OSError("only one file of the note is there")
            return real_lone_reason(paths)

        def keeps_the_lone_file(paths):
            """The lone file is left where it is (the head of PR 308 before M1): settle meets it."""

        def settle_that_fills_the_gap(paths, texts):
            """The file that is there is kept and only the missing kind is written."""
            if sum(p.exists() for p in paths.values()) == 1:
                missing = [k for k in ("md", "json") if not paths[k].exists()]
                for kind in missing:
                    paths[kind].write_text(texts[kind], encoding="utf-8")
                return [paths[k].name for k in missing]
            return real_settle(paths, texts)

        def fills_the_gap_over_a_kept_file():
            return PatchPair(mock.patch.object(cr_write_note, "remove_lone_file", keeps_the_lone_file),
                             mock.patch.object(cr_write_note, "settle", settle_that_fills_the_gap))

        real_folder_of = cr_write_note.cr.folder_of

        def folder_that_keeps_the_tilde(server):
            return real_folder_of(server).replace("%7E", "~")

        def folder_is_the_raw_name(server):
            if not isinstance(server, str) or not server.strip():
                raise ValueError("server must be a server name")
            return server

        def fixed_tmp_name(final):
            return final.with_name(final.name + ".tmp")

        def moves_the_temporary_pair(paths):
            """The old already_done: each missing final file is made from the temporary file of the fixed name."""
            placed = []
            for kind in ("md", "json"):
                tmp = paths[kind].with_name(paths[kind].name + ".tmp")
                if not paths[kind].exists() and tmp.exists():
                    os.replace(tmp, paths[kind])
                    placed.append(paths[kind].name)
            return [f"moved {', '.join(placed)}"] if placed else ["both files of the note are there"]

        def removes_the_temporary_files(paths):
            for kind in ("md", "json"):
                tmp = paths[kind].with_name(paths[kind].name + ".tmp")
                if tmp.exists():
                    tmp.unlink()
            return real_reasons(paths)

        def opens_for_write(path, mode, **kwargs):
            return open(path, "w", **kwargs)

        real_reasons = cr_write_note.already_done_reasons
        plants = [
            ("the files are written to the final names", mock.patch.object(cr_write_note, "settle", final_names_written_directly),
             "test_the_file_is_written_whole_to_a_temporary_name_of_this_call_before_it_is_moved"),
            ("the files are written to the final names (crash)", mock.patch.object(cr_write_note, "settle", final_names_written_directly),
             "test_a_crash_before_the_move_leaves_no_file_under_the_final_name"),
            ("a call that finds one final file refuses, as before C51.2", mock.patch.object(cr_write_note, "lone_file_reason", lone_reason_that_refuses_one_file),
             "test_a_call_that_finds_exactly_one_final_file_removes_it_and_writes_the_pair_again_from_its_own_text"),
            ("a call that finds one final file writes only the other kind", fills_the_gap_over_a_kept_file(),
             "test_a_call_that_finds_exactly_one_final_file_removes_it_and_writes_the_pair_again_from_its_own_text"),
            ("the lone file is not removed before settle (M1 of the review of PR 308)", mock.patch.object(cr_write_note, "remove_lone_file", keeps_the_lone_file),
             "test_a_lone_json_then_a_failed_json_move_and_a_failed_md_removal_leaves_no_note_of_two_verdicts"),
            ("the .md is placed before the .json is written (json write fails)", mock.patch.object(cr_write_note, "settle", settle_one_kind_after_the_other),
             "test_a_write_that_fails_for_the_json_places_no_file_and_removes_the_temporary_files_of_the_call"),
            ("the .md is placed before the .json is written (json move fails)", mock.patch.object(cr_write_note, "settle", settle_one_kind_after_the_other),
             "test_a_json_move_that_fails_after_the_md_move_removes_the_md_so_neither_file_is_left"),
            ("the .md is not removed after the .json move fails", mock.patch.object(cr_write_note, "settle", settle_that_keeps_the_md),
             "test_a_json_move_that_fails_after_the_md_move_removes_the_md_so_neither_file_is_left"),
            ("an .md that cannot be removed is answered write_failed", mock.patch.object(cr_write_note, "settle", settle_that_calls_a_left_file_write_failed),
             "test_an_md_that_cannot_be_removed_is_named_as_left_and_the_answer_is_not_write_failed"),
            ("a note that is there is rewritten and called noted", mock.patch.object(Path, "exists", lambda self: False),
             "test_a_note_that_is_there_is_kept_and_the_answer_is_already_noted"),
            ("the server is the folder name as it is", mock.patch.object(cr_write_note.cr, "folder_of", folder_is_the_raw_name),
             "test_a_server_name_never_makes_a_path"),
            ("the folder keeps a tilde, as quote does", mock.patch.object(cr_write_note.cr, "folder_of", folder_that_keeps_the_tilde),
             "test_a_windows_device_name_or_a_trailing_dot_is_written_as_a_folder_of_its_own"),
            ("an already_done answer makes the final files from the temporary pair", mock.patch.object(cr_write_note, "already_done_reasons", moves_the_temporary_pair),
             "test_an_already_done_answer_makes_no_final_file_from_a_temporary_pair_that_may_be_another_claims"),
            ("an already_done answer makes a final file from a truncated temporary file", mock.patch.object(cr_write_note, "already_done_reasons", moves_the_temporary_pair),
             "test_an_already_done_answer_does_not_turn_a_truncated_temporary_file_into_the_missing_final_file"),
            ("an already_done answer removes the temporary files", mock.patch.object(cr_write_note, "already_done_reasons", removes_the_temporary_files),
             "test_an_already_done_answer_with_both_files_there_answers_so_and_leaves_every_temporary_file_alone"),
            ("the temporary name is the same for every call", mock.patch.object(cr_write_note, "tmp_name", fixed_tmp_name),
             "test_a_claim_whose_move_comes_after_another_claim_placed_the_files_is_not_write_failed"),
            ("the temporary name is the same for every call (another claim's file)", mock.patch.object(cr_write_note, "tmp_name", fixed_tmp_name),
             "test_a_temporary_file_of_another_name_is_left_alone_and_the_note_is_written_beside_it"),
            ("the temporary file is opened for write, not created", mock.patch.object(cr_write_note, "open", opens_for_write, create=True),
             "test_the_temporary_file_is_created_exclusively_so_an_existing_file_of_its_name_is_never_opened"),
            ("any text is a change key", mock.patch.object(cr_write_note.cr, "CHANGE_KEY", re.compile(".+")),
             "test_an_input_that_is_not_valid_writes_nothing"),
            ("a change key is read by its prefix", mock.patch.object(cr_write_note.cr, "CHANGE_KEY", cc.PrefixOnly(cr_write_note.cr.CHANGE_KEY)),
             "test_an_input_that_is_not_valid_writes_nothing"),
        ]
        plants += [
            ("a lone surrogate is written as it is", mock.patch.object(cr_write_note, "escape_lone_surrogates", lambda text: text),
             "test_a_lone_surrogate_in_the_note_is_escaped_and_the_note_is_written"),
            ("a long server name is a folder name of its own length", mock.patch.object(cr_write_note.cr, "MAX_FOLDER", 10 ** 6),
             "test_a_long_server_name_is_a_folder_that_fits_a_windows_path_and_stays_its_own"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheNote, method, patch), f"the planted defect '{description}' passed its case")
        real_whole_number = cr_write_note.ledger_step.whole_number
        end = [
            ("an attempt of 1000000 is refused", mock.patch.object(cr_write_note.ledger_step, "whole_number",
                                                                   lambda name, value, low, high: real_whole_number(name, value, low, high - 1)),
             "test_the_largest_attempt_that_finish_step_accepts_ends_the_claim"),
            ("the claim is never ended", mock.patch.object(cr_write_note.cr_ledger, "finish_step_word", lambda answer: None),
             "test_a_note_that_is_written_ends_the_claim_finished_with_the_attempt_of_the_claim"),
            ("a file that could not be removed ends the claim finished", mock.patch.object(cr_write_note.cr_ledger, "finish_step_word", lambda answer: "finished"),
             "test_a_file_of_this_call_that_could_not_be_removed_sends_no_finish_step_and_the_claim_stays_started"),
            ("a write that failed ends the claim finished", mock.patch.object(cr_write_note.cr_ledger, "finish_step_word", lambda answer: "finished"),
             "test_a_write_that_failed_with_no_final_file_ends_the_claim_failed_so_the_next_run_can_write"),
        ]
        for description, patch, method in end:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheEndOfTheClaim, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
