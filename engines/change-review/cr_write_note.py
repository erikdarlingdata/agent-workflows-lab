"""Writes the note of one change set (#147 section 5, step 15, R10, #191).

    python engines/change-review/cr_write_note.py < input.json

Input (JSON object):
    server      the server of the note
    change_key  the key of the set, 64 lower-case hex digits
    note        the `note` of change-note (the content of the .json file). Its server and change_key must be these.
    markdown    the `markdown` of change-note (the content of the .md file)
    ledger_run_key, attempts
                  optional, and only together (CR3 on #147): the run key and the `attempts` of the answer of change-review-claim. With
                  them (a run key and an `attempts` that finish_step accepts, checked before any file is written) the step ends the claim itself, after the write: finish_step `finished` after a note that is there (noted,
                  already_noted), `failed` after write_failed or bad_input... (cr_ledger.finish_step_word), and nothing after
                  write_left_file. The answer then has `finish_step` (the word sent, or null). A finish_step that the ledger did not
                  answer ok makes the answer error, continue false, outcome ledger_failed: the note is on disk and the claim stays
                  started for the stale limit.
    already_done  optional, true when begin_step answered already_done (#193): the note is already there. Nothing is
                written, no final file is made or replaced, and no temporary file is moved, removed or made: whose note the final
                files are, and whose a temporary file is, this call cannot tell (as engines/oncall/oncall_submit.py settle_local_copy
                does for already_reported). A final file that is not there is named in a reason line, and the answer is still ok,
                already_noted, because the ledger holds the note.

The files are reports/change-review/<server>/<change_key>.md and .json, the server written as %XX for every character that is not a
letter, digit, dot, dash or underscore (and a trailing dot or the first character of a Windows device name such as con or nul also as %XX,
cr_common.folder_of). The key is the change, and the ledger's effect key lets one run write it. A final file that
is there when this call looks is kept. Both files are written to a temporary name of this call (<change_key>.md.<pid>.<random>.tmp,
the same for .json) in the same folder, created with mode "x" so that an existing file or link of that name is never opened, before
either is moved to its final name with os.replace, so a crash leaves no half file under a final name. No other call's temporary
file is read, moved or removed. The note is placed as a pair or not at all (CR6a on #147, B1 of the review of PR 195): a failed
write places nothing, and a .json move that fails after the .md move removes the .md this call placed. A call that finds exactly
one final file (a call that stopped between its two moves left it, C51.2 of #123) removes that file and writes the pair again,
so one interrupted write does not stop the change for good: the claim step lets only one call through for a key, and the reason
line says which file was removed (a removal that fails is write_failed, and nothing is placed). Two claims of one key that both find no final file can both place the pair:
every file is whole, the later os.replace stays, and neither call fails because of the other.

Output: status, lite_status, continue, outcome, server, change_key, written, paths, reasons.
    ok            outcome `noted`: written lists the file names this call placed (md, json). outcome `already_noted`: both final files were
                  there, or already_done was true, so nothing was written. continue is true in both.
    precondition  the input is not valid. Outcome bad_input, continue false. Nothing is written.
    error         outcome write_failed, continue false: no final file of this call remains (a file could not be written or moved, the
                  temporary files of this call are removed, and a .md that was placed has been removed again). Outcome write_left_file, continue false: the .md this call placed could not be
                  removed after the .json failed, so a final file of this call remains and `written` names it. cr_ledger sends
                  finish_step failed after the first and no finish_step after the second, which leaves the claim started.
"""
import json
import os
import re
import secrets
import sys

import cr_common as cr
import cr_ledger
import ledger_step
import mc_common as mc


LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def escape_lone_surrogates(text):
    """The text with each lone surrogate (U+D800 to U+DFFF, which a JSON string can hold and UTF-8 cannot write) written as its \\uXXXX escape,
    the way the .json file writes it. The write of the .md raised ValueError otherwise, which no handler of the step caught, so the step
    ended with no outcome and the claim stayed started."""
    return LONE_SURROGATE.sub(lambda match: f"\\u{ord(match.group()):04x}", text)


def tmp_name(final):
    """The temporary name of one call: the final name, the process id, a random suffix and `.tmp`, in the final file's folder. No two
    calls share one, so a call never writes, moves or removes the file of another claim of the same key (#191)."""
    return final.with_name(f"{final.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")


class FileLeft(OSError):
    """The .md this call placed could not be removed after the .json failed: a final file of this call remains (CR6a on #147)."""

    def __init__(self, name, moved_error, removal_error):
        super().__init__(f"{name} was placed, the .json could not be ({moved_error.__class__.__name__}: {mc.shown(moved_error, 120)}), "
                         f"and {name} could not be removed ({removal_error.__class__.__name__}: {mc.shown(removal_error, 120)})")
        self.name = name


def settle(paths, texts):
    """Places both kinds, neither of which has a final file. Both temporary files of this call are written whole (mode "x", so an
    existing file or link of that name is never opened or followed) before either is moved. If a write fails, the temporary files of
    this call are removed and nothing is placed. The .md is moved first, then the .json: if the .json move fails, the .md this call
    placed is removed, so the call never leaves one kind of the pair. Returns the names placed. Raises OSError with no final file of
    this call left, or FileLeft when the .md this call placed could not be removed (CR6a, B1 of the review of PR 195). Another claim of
    the same key that places its files between this call's write and its replace does not make this call fail: every file is
    whole, and the later os.replace is the one that stays."""
    made = {}
    try:
        for kind in ("md", "json"):
            final = paths[kind]
            final.parent.mkdir(parents=True, exist_ok=True)
            tmp = tmp_name(final)
            with open(tmp, "x", encoding="utf-8", newline="\n") as f:
                made[kind] = tmp
                f.write(texts[kind])
        os.replace(made["md"], paths["md"])
        del made["md"]
        try:
            os.replace(made["json"], paths["json"])
        except OSError as moved_error:
            try:
                paths["md"].unlink(missing_ok=True)
            except OSError as removal_error:
                raise FileLeft(paths["md"].name, moved_error, removal_error) from moved_error
            raise
        del made["json"]
    finally:
        for tmp in made.values():
            try:
                tmp.unlink()
            except OSError:
                pass
    return [paths["md"].name, paths["json"].name]


def lone_file_reason(paths):
    """The reason line of a call that found exactly one final file of the pair, or None. The one file is what a call that stopped between
    its two moves leaves (C51.2 of #123, L7 of the review of PR 195), and the claim step let this call through, so no other call holds
    the key. This call removes it (remove_lone_file) and writes the pair again, with its own verdict. Before this,
    the call refused (CR6a) and every later run of the change failed the same way until a person removed the file."""
    there = [paths[k].name for k in ("md", "json") if paths[k].exists()]
    missing = [paths[k].name for k in ("md", "json") if not paths[k].exists()]
    if len(there) != 1:
        return None
    return (f"only {there[0]} of the note was there and {missing[0]} was not (a call stopped between the two moves), so {there[0]} was "
            f"removed and the pair was written again")


def remove_lone_file(paths):
    """Removes the one final file of the pair before settle, so settle starts from no final file and its rules for that state hold (M1
    of the review of PR 308). Without this, settle moved the new .md over a lone .json, and a .json move that failed after it with an .md
    removal that failed left the new .md beside the old .json: two verdicts, and the next call answered already_noted. A removal that
    fails here is write_failed, and nothing was placed."""
    for p in paths.values():
        if p.exists():
            p.unlink()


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


CHANGE_KEYS = ("change_absolute", "change_relative", "confirm_change_absolute", "confirm_change_relative")


def float_figures(note):
    """The note for the .json file: each median and each change of `per_metric` that is a whole number written as a float (#249). The
    note reaches this step in a JSON body, and a body that went through JavaScript (the n8n export) holds 300 where the driver and LangGraph
    hold 300.0 (JavaScript has no 300.0). So the file is the same text on every engine only when this step writes these figures as floats.
    Anything else in the note is left as it is, and an integer too large for a float is kept."""
    def as_float(value):
        try:
            return float(value) if isinstance(value, int) and not isinstance(value, bool) else value
        except OverflowError:
            return value
    metrics = note.get("per_metric")
    if not isinstance(metrics, list):
        return note
    out = []
    for one in metrics:
        if isinstance(one, dict):
            one = {**one, **{key: as_float(one[key]) for key in CHANGE_KEYS if key in one}}
            if isinstance(one.get("medians"), dict):
                one["medians"] = {name: as_float(value) for name, value in one["medians"].items()}
        out.append(one)
    return {**note, "per_metric": out}


def write_note(doc, note_dir=None):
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
    texts = {"md": escape_lone_surrogates(markdown if markdown.endswith("\n") else markdown + "\n"),
             "json": json.dumps(float_figures(note), indent=2, ensure_ascii=True) + "\n"}
    shown = {"md": str(paths["md"].name), "json": str(paths["json"].name)}
    removed = None
    try:
        if doc.get("already_done"):
            return cr.result("ok", True, "already_noted", server=server, change_key=key, written=[], paths=shown,
                             reasons=already_done_reasons(paths))
        if all(p.exists() for p in paths.values()):
            return cr.result("ok", True, "already_noted", server=server, change_key=key, written=[], paths=shown,
                             reasons=["both files of the note are there, so nothing was written"])
        lone = lone_file_reason(paths)
        if lone is not None:
            there = [p.name for p in paths.values() if p.exists()]
            remove_lone_file(paths)
            # Review of PR 321 (#123): a second writer can remove the lone file between lone_file_reason and this listing, and
            # there[0] then raised IndexError, which write_note does not catch. Nothing is left to remove, so the pair is written.
            removed = there[0] if there else None
        placed = settle(paths, texts)
    except FileLeft as e:
        return cr.result("error", False, "write_left_file", server=server, change_key=key, written=[e.name], paths=shown,
                         reasons=[f"a final file of this call is still there: {e}. The claim is not finished, so it stays started "
                                  f"until the stale limit, and then the next run finds {e.name} alone and writes the pair again"])
    except (OSError, ValueError) as e:  # a ValueError is a text that could not be encoded: the step still ends with an outcome
        return cr.result("error", False, "write_failed", server=server, change_key=key, written=[], paths=shown,
                         reasons=[f"a file of the note could not be written: {e.__class__.__name__}: {mc.shown(e, 200)}",
                                  # L1 of the review of PR 308: the lone file was removed before the write, and a failed write puts
                                  # nothing back, so the reader needs to be told the file is gone.
                                  *([f"{removed}, the only file of the note that was there, was removed before the write, and it is not "
                                     f"put back: no file of the note is there now, and the next call writes the pair again"]
                                    if removed else [])])
    return cr.result("ok", True, "noted", server=server, change_key=key, written=placed, paths=shown,
                     reasons=[f"wrote {', '.join(placed)}", *([lone] if lone else [])])


def run(doc, config, note_dir=None, settings=None):
    """The note, then the end of the claim (CR3 on #147). `ledger_run_key` and `attempts` come as a pair (the run key and the
    `attempts` of the claim step's answer) or not at all. With them, finish_step goes out after the write when
    cr_ledger.finish_step_word has a word for the answer, and a finish_step that the ledger did not answer ok turns the answer into
    ledger_failed with continue false: the note is on disk and the claim stays started for the stale limit (#193). Without them no
    ledger call is made."""
    if not isinstance(doc, dict) or not ("ledger_run_key" in doc or "attempts" in doc):
        return write_note(doc, note_dir)
    if "ledger_run_key" not in doc or "attempts" not in doc:
        return cr.bad_input("ledger_run_key and attempts go together: the input has only one of them")
    try:
        ledger_step.check_value("ledger_run_key", doc["ledger_run_key"])  # before any file is written (#191)
        # finish_step refuses any other attempt, so a bad one found after the write left the note on disk and the claim started (C58.2, C61.3
        # of #123). The rule is the one of ledger_step.effect_call.
        ledger_step.whole_number("attempts", doc["attempts"], 1, 1000000)
    except ValueError as e:
        return cr.bad_input(str(e))
    own = {k: v for k, v in doc.items() if k not in ("ledger_run_key", "attempts")}
    out = write_note(own, note_dir)
    word = cr_ledger.finish_step_word(out)
    if word is None:
        return {**out, "finish_step": None}
    settings = settings if settings is not None else mc.load_runner_config()
    # write_note answered ok or write_failed only for a valid change_key, so effect_key does not raise here.
    sent = ledger_step.effect_call({"effect_key": cr_ledger.effect_key(doc["change_key"]), "attempt": doc["attempts"],
                                    "step_status": word}, "finish_step", doc["ledger_run_key"], settings)
    if sent.get("status") != "ok":
        return {**out, "status": "error", "continue": False, "outcome": "ledger_failed", "finish_step": None,
                "reasons": [*out["reasons"], f"finish_step {word} for the claim was not answered ok, so the claim stays started "
                                             f"until the stale limit: {'; '.join(sent.get('messages', []))}"]}
    return {**out, "finish_step": word}


if __name__ == "__main__":
    sys.exit(cr.main(run))
