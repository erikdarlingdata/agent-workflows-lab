"""Writes the note of one change set (#147 section 5, step 15, R10, #191).

    python engines/change-review/cr_write_note.py < input.json

Input (JSON object):
    server      the server of the note
    change_key  the key of the set, 64 lower-case hex digits
    note        the `note` of change-note (the content of the .json file). Its server and change_key must be these.
    markdown    the `markdown` of change-note (the content of the .md file)
    already_done  optional, true when begin_step answered already_done (#193): the note is already there. Nothing new is written.
                A missing final file gets the temporary file that an earlier call left, moved with os.replace, and the temporary file
                of a kind whose final file is there is removed, never one whose final file is missing (it may be the only copy).
                When a final file is missing and has no temporary file, nothing is moved: error, write_failed.

The files are reports/change-review/<server>/<change_key>.md and .json, the server written as %XX for every character that is not a
letter, digit, dot, dash or underscore. A final file is never replaced: the key is the change, and the ledger's effect key lets one
run write it. Each file is written to a temporary name (<change_key>.md.tmp, .json.tmp) in the same folder and moved to its final
name with os.replace, so a crash leaves no half file under a final name. A final file that is already there is kept and the
temporary file of that kind is not made.

Output: status, lite_status, continue, outcome, server, change_key, written, paths, reasons.
    ok            outcome `noted`: written lists the file names this call placed (md, json). outcome `already_noted`: both final files were
                  there, so nothing was written. continue is true in both.
    precondition  the input is not valid. Outcome bad_input, continue false. Nothing is written.
    error         a file could not be written or moved. Outcome write_failed, continue false. The temporary files of this call are
                  removed, and a file that was already moved stays: a rerun finds the missing kind and places only it.
"""
import json
import os
import sys

import cr_common as cr
import mc_common as mc


def settle(paths, texts):
    """Places each kind that has no final file, through a temporary name and os.replace. Returns the names placed. Raises OSError,
    with the temporary files of this call removed."""
    placed, made = [], []
    try:
        for kind in ("md", "json"):
            final = paths[kind]
            if final.exists():
                continue
            final.parent.mkdir(parents=True, exist_ok=True)
            tmp = final.with_name(final.name + ".tmp")
            made.append(tmp)
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(texts[kind])
            os.replace(tmp, final)
            made.remove(tmp)
            placed.append(final.name)
    finally:
        for tmp in made:
            try:
                tmp.unlink()
            except OSError:
                pass
    return placed


def tmp_of(final):
    return final.with_name(final.name + ".tmp")


def clear_stale(paths):
    """Removes the temporary file of each kind whose final file is there: a copy that nothing needs. A temporary file whose final
    file is missing is never removed here, because it may be the only copy."""
    for kind in ("md", "json"):
        if paths[kind].exists() and tmp_of(paths[kind]).exists():
            tmp_of(paths[kind]).unlink()


def recover(paths):
    """The ledger said the note is already there (begin_step already_done). Each missing final file gets the temporary file that an
    earlier call left, moved with os.replace. The temporary file of a kind whose final file is there is removed. Nothing is moved
    when a missing final file has no temporary file to take its place (raises FileNotFoundError), so a copy is never moved to
    make a pair that is still short. Returns the names moved."""
    missing = [k for k in ("md", "json") if not paths[k].exists()]
    lost = [k for k in missing if not tmp_of(paths[k]).exists()]
    if lost:
        raise FileNotFoundError(f"the {', '.join(lost)} file of the note is missing and no temporary file is there to move")
    placed = []
    for kind in missing:
        os.replace(tmp_of(paths[kind]), paths[kind])
        placed.append(paths[kind].name)
    clear_stale(paths)
    return placed


def run(doc, config, note_dir=None):
    problem = cr.check_fields(doc, ("server", "change_key", "note", "markdown"), ("already_done",))
    if problem:
        return cr.bad_input(problem)
    if not isinstance(doc.get("already_done", False), bool):
        return cr.bad_input("already_done must be true or false")
    server, key, note, markdown = doc["server"], doc["change_key"], doc["note"], doc["markdown"]
    try:
        paths = cr.note_paths(server, key, note_dir)
    except ValueError as e:
        return cr.bad_input(str(e))
    if not isinstance(note, dict) or note.get("server") != server or note.get("change_key") != key:
        return cr.bad_input("note must be the note of this server and change_key")
    if not isinstance(markdown, str) or not markdown.strip():
        return cr.bad_input("markdown must be the text of the note")
    texts = {"md": markdown if markdown.endswith("\n") else markdown + "\n",
             "json": json.dumps(note, indent=2, ensure_ascii=True) + "\n"}
    shown = {"md": str(paths["md"].name), "json": str(paths["json"].name)}
    try:
        if doc.get("already_done"):
            placed = recover(paths)
            return cr.result("ok", True, "already_noted", server=server, change_key=key, written=placed, paths=shown,
                             reasons=[f"moved {', '.join(placed)} to its final name" if placed else "both files of the note are there"])
        if all(p.exists() for p in paths.values()):
            clear_stale(paths)
            return cr.result("ok", True, "already_noted", server=server, change_key=key, written=[], paths=shown,
                             reasons=["both files of the note are there, so nothing was written"])
        placed = settle(paths, texts)
    except OSError as e:
        return cr.result("error", False, "write_failed", server=server, change_key=key, written=[], paths=shown,
                         reasons=[f"a file of the note could not be written: {e.__class__.__name__}: {mc.shown(e, 200)}"])
    return cr.result("ok", True, "noted", server=server, change_key=key, written=placed, paths=shown,
                     reasons=[f"wrote {', '.join(placed)}"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
