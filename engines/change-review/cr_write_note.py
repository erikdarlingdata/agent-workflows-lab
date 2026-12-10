"""Writes the note of one change set (#147 section 5, step 15, R10, #191).

    python engines/change-review/cr_write_note.py < input.json

Input (JSON object):
    server      the server of the note
    change_key  the key of the set, 64 lower-case hex digits
    note        the `note` of change-note (the content of the .json file). Its server and change_key must be these.
    markdown    the `markdown` of change-note (the content of the .md file)
    already_done  optional, true when begin_step answered already_done (#193): the note is already there. Nothing is
                written, no final file is made or replaced, and no temporary file is moved, removed or made: whose note the final
                files are, and whose a temporary file is, this call cannot tell (as engines/oncall/oncall_submit.py settle_local_copy
                does for already_reported). A final file that is not there is named in a reason line, and the answer is still ok,
                already_noted, because the ledger holds the note.

The files are reports/change-review/<server>/<change_key>.md and .json, the server written as %XX for every character that is not a
letter, digit, dot, dash or underscore. The key is the change, and the ledger's effect key lets one run write it. A final file that
is there when this call looks is kept, and the temporary file of that kind is not made. Each file is written to a temporary name of
this call (<change_key>.md.<pid>.<random>.tmp, the same for .json) in the same folder, created with mode "x" so that an existing file
or link of that name is never opened, and moved to its final name with os.replace, so a crash leaves no half file under a final
name. No other call's temporary file is read, moved or removed. Two claims of one key that both find a kind missing can both place
it: every file is whole, the later os.replace stays, and neither call fails because of the other.

Output: status, lite_status, continue, outcome, server, change_key, written, paths, reasons.
    ok            outcome `noted`: written lists the file names this call placed (md, json). outcome `already_noted`: both final files were
                  there, or already_done was true, so nothing was written. continue is true in both.
    precondition  the input is not valid. Outcome bad_input, continue false. Nothing is written.
    error         a file could not be written or moved. Outcome write_failed, continue false. The temporary files of this call are
                  removed, and a final file that was already moved stays, so the note may be one file short: a rerun finds the missing
                  kind and places only it.
"""
import json
import os
import secrets
import sys

import cr_common as cr
import mc_common as mc


def tmp_name(final):
    """The temporary name of one call: the final name, the process id, a random suffix and `.tmp`, in the final file's folder. No two
    calls share one, so a call never writes, moves or removes the file of another claim of the same key (#191)."""
    return final.with_name(f"{final.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")


def settle(paths, texts):
    """Places each kind that has no final file, through a temporary name of this call and os.replace. The temporary file is created
    with mode "x", so an existing file or link of that name is never opened or followed. Returns the names placed. Raises OSError,
    with the temporary files of this call removed. Another claim of the same key that places its files between this call's write and
    its replace does not make this call fail: every file is whole, and the later os.replace is the one that stays."""
    placed, made = [], []
    try:
        for kind in ("md", "json"):
            final = paths[kind]
            if final.exists():
                continue
            final.parent.mkdir(parents=True, exist_ok=True)
            tmp = tmp_name(final)
            with open(tmp, "x", encoding="utf-8", newline="\n") as f:
                made.append(tmp)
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


def already_done_reasons(paths):
    """The ledger said the note is already there (begin_step already_done). Whose note it is, this call cannot tell: another claim may
    have written the files, and any temporary file on disk may be a half file or another claim's. So this call makes no final file
    and touches no temporary file, and it makes none of its own. Returns the reason lines: one for each final file that is not there,
    or the line that both are (#193, as engines/oncall/oncall_submit.py settle_local_copy)."""
    missing = [paths[k].name for k in ("md", "json") if not paths[k].exists()]
    if not missing:
        return ["both files of the note are there"]
    return [f"the ledger says the note is done, but {name} is not there: no final file is made, because a temporary file may be "
            f"another claim's or a half file, and no temporary file was touched" for name in missing]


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
            return cr.result("ok", True, "already_noted", server=server, change_key=key, written=[], paths=shown,
                             reasons=already_done_reasons(paths))
        if all(p.exists() for p in paths.values()):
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
