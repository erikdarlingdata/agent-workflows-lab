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
            ("a note that is there is replaced", mock.patch.object(cr_write_note, "settle", replaces_a_note),
             "test_a_missing_kind_is_placed_and_the_other_one_is_not_replaced"),
            ("a note that is there is rewritten and called noted", mock.patch.object(Path, "exists", lambda self: False),
             "test_a_note_that_is_there_is_kept_and_the_answer_is_already_noted"),
            ("the server is the folder name as it is", mock.patch.object(cr_write_note.cr, "folder_of", folder_is_the_raw_name),
             "test_a_server_name_never_makes_a_path"),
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
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheNote, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
