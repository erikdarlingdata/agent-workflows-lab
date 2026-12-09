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
from pathlib import Path
from unittest import mock

import crcase as cc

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

    def test_a_note_that_is_there_is_kept_and_the_answer_is_already_noted(self):
        self.write()
        out = self.write({**DOC, "markdown": "# Another text\n", "note": {**NOTE, "verdict": "no effect"}})
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("ok", True, "already_noted", []))
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), MARKDOWN)
        self.assertEqual(json.loads((self.folder / f"{cc.KEY}.json").read_text(encoding="utf-8"))["verdict"], "regression")

    def test_a_missing_kind_is_placed_and_the_other_one_is_not_replaced(self):
        self.write()
        (self.folder / f"{cc.KEY}.json").unlink()
        out = self.write({**DOC, "markdown": "# Another text\n"})
        self.assertEqual((out["outcome"], out["written"]), ("noted", [f"{cc.KEY}.json"]))
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), MARKDOWN)

    def test_a_crash_before_the_move_leaves_no_file_under_the_final_name(self):
        with mock.patch.object(cr_write_note.os, "replace", side_effect=OSError("disk gone")):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "write_failed"))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_failed_second_move_keeps_the_first_file_and_removes_the_temporary_one(self):
        real = os.replace
        moved = []

        def replace(src, dst):
            if moved:
                raise OSError("disk gone")
            moved.append(dst)
            real(src, dst)
        with mock.patch.object(cr_write_note.os, "replace", replace):
            out = self.write()
        self.assertEqual((out["outcome"], out["written"]), ("write_failed", []))
        self.assertEqual([p.name for p in self.folder.iterdir()], [f"{cc.KEY}.md"])

    def test_the_file_is_written_whole_to_a_temporary_name_before_it_is_moved(self):
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append((Path(src).name, Path(src).read_text(encoding="utf-8")[:10], Path(dst).exists()))
            real(src, dst)
        with mock.patch.object(cr_write_note.os, "replace", replace):
            self.write()
        self.assertEqual(seen[0], (f"{cc.KEY}.md.tmp", MARKDOWN[:10], False))

    def leave_temporary_files(self):
        """The state of a call that died after writing both temporary files and before moving them: the pair of an earlier call."""
        self.folder.mkdir()
        (self.folder / f"{cc.KEY}.md.tmp").write_text(MARKDOWN, encoding="utf-8")
        (self.folder / f"{cc.KEY}.json.tmp").write_text(json.dumps(NOTE), encoding="utf-8")

    def test_an_already_done_answer_with_the_final_files_missing_moves_the_temporary_pair_and_writes_nothing_new(self):
        self.leave_temporary_files()
        out = self.write({**DOC, "already_done": True, "markdown": "# Another text\n"})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, "already_noted"))
        self.assertEqual(out["written"], [f"{cc.KEY}.md", f"{cc.KEY}.json"])
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), MARKDOWN)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])

    def test_an_already_done_answer_removes_a_temporary_file_only_when_its_final_file_is_there(self):
        self.leave_temporary_files()
        (self.folder / f"{cc.KEY}.md").write_text("final\n", encoding="utf-8")
        out = self.write({**DOC, "already_done": True})
        self.assertEqual((out["outcome"], out["written"]), ("already_noted", [f"{cc.KEY}.json"]))
        self.assertEqual((self.folder / f"{cc.KEY}.md").read_text(encoding="utf-8"), "final\n")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])
        out = self.write({**DOC, "already_done": True})
        self.assertEqual((out["outcome"], out["written"]), ("already_noted", []))

    def test_an_already_done_answer_with_no_copy_to_move_is_write_failed_and_moves_nothing(self):
        self.folder.mkdir()
        (self.folder / f"{cc.KEY}.md.tmp").write_text(MARKDOWN, encoding="utf-8")  # the md copy is the only one of its kind
        out = self.write({**DOC, "already_done": True})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "write_failed"))
        self.assertEqual([p.name for p in self.folder.iterdir()], [f"{cc.KEY}.md.tmp"])

    def test_a_note_that_is_there_removes_the_leftover_temporary_file_of_a_final_file_that_is_there(self):
        self.write()
        (self.folder / f"{cc.KEY}.md.tmp").write_text("old\n", encoding="utf-8")
        out = self.write()
        self.assertEqual(out["outcome"], "already_noted")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [f"{cc.KEY}.json", f"{cc.KEY}.md"])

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

    def test_an_input_that_is_not_valid_writes_nothing(self):
        for doc in ({}, {**DOC, "change_key": "AB" * 32, "note": {**NOTE, "change_key": "AB" * 32}},
                    {**DOC, "change_key": "ab" * 31, "note": {**NOTE, "change_key": "ab" * 31}}, {**DOC, "note": {**NOTE, "change_key": "cd" * 32}},
                    {**DOC, "note": {**NOTE, "server": "other"}}, {**DOC, "note": []}, {**DOC, "markdown": " "}, {**DOC, "markdown": 1},
                    {**DOC, "x": 1}):
            with self.subTest(doc=str(doc)[:60]):
                out = self.write(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_command_line_stops_on_a_bad_input_and_writes_no_file(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_write_note.py")], input=b'{"server": "x"}', capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn(b'"bad_input"', done.stdout)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_settle = cr_write_note.settle

        def final_names_written_directly(paths, texts):
            for kind in ("md", "json"):
                paths[kind].parent.mkdir(parents=True, exist_ok=True)
                paths[kind].write_text(texts[kind], encoding="utf-8")
            return [paths["md"].name, paths["json"].name]

        def replaces_a_note(paths, texts):
            for kind in ("md", "json"):
                if paths[kind].exists():
                    paths[kind].unlink()
            return real_settle(paths, texts)

        def folder_is_the_raw_name(server):
            if not isinstance(server, str) or not server.strip():
                raise ValueError("server must be a server name")
            return server

        def removes_the_only_copy(paths):
            for kind in ("md", "json"):
                if cr_write_note.tmp_of(paths[kind]).exists():
                    cr_write_note.tmp_of(paths[kind]).unlink()
            return []

        def moves_what_it_can(paths):
            placed = []
            for kind in ("md", "json"):
                if not paths[kind].exists() and cr_write_note.tmp_of(paths[kind]).exists():
                    os.replace(cr_write_note.tmp_of(paths[kind]), paths[kind])
                    placed.append(paths[kind].name)
            if len(placed) < 2:
                raise FileNotFoundError("a file is missing")
            return placed

        plants = [
            ("the files are written to the final names", mock.patch.object(cr_write_note, "settle", final_names_written_directly),
             "test_the_file_is_written_whole_to_a_temporary_name_before_it_is_moved"),
            ("the files are written to the final names (crash)", mock.patch.object(cr_write_note, "settle", final_names_written_directly),
             "test_a_crash_before_the_move_leaves_no_file_under_the_final_name"),
            ("a note that is there is replaced", mock.patch.object(cr_write_note, "settle", replaces_a_note),
             "test_a_missing_kind_is_placed_and_the_other_one_is_not_replaced"),
            ("a note that is there is rewritten and called noted", mock.patch.object(Path, "exists", lambda self: False),
             "test_a_note_that_is_there_is_kept_and_the_answer_is_already_noted"),
            ("the server is the folder name as it is", mock.patch.object(cr_write_note.cr, "folder_of", folder_is_the_raw_name),
             "test_a_server_name_never_makes_a_path"),
            ("the temporary files are removed before they are moved", mock.patch.object(cr_write_note, "recover", removes_the_only_copy),
             "test_an_already_done_answer_with_the_final_files_missing_moves_the_temporary_pair_and_writes_nothing_new"),
            ("the stale temporary file of a final file that is there is kept", mock.patch.object(cr_write_note, "clear_stale", lambda paths: None),
             "test_an_already_done_answer_removes_a_temporary_file_only_when_its_final_file_is_there"),
            ("a short pair is half moved", mock.patch.object(cr_write_note, "recover", moves_what_it_can),
             "test_an_already_done_answer_with_no_copy_to_move_is_write_failed_and_moves_nothing"),
            ("a leftover temporary file is kept", mock.patch.object(cr_write_note, "clear_stale", lambda paths: None),
             "test_a_note_that_is_there_removes_the_leftover_temporary_file_of_a_final_file_that_is_there"),
            ("any text is a change key", mock.patch.object(cr_write_note.cr, "CHANGE_KEY", re.compile(".+")),
             "test_an_input_that_is_not_valid_writes_nothing"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheNote, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
