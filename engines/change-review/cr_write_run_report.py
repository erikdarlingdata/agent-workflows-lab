"""Writes the run report of one change review run (#147 section 1 and 2, step 16, R10, #191).

    python engines/change-review/cr_write_run_report.py < input.json

Input (JSON object):
    run_key       the key of the run (the ledger run key), 1 to 80 of letters, digits, dot, colon, dash and underscore
    as_of         the end of the run window, an ISO 8601 time with an offset or Z
    outcome       the outcome that stopped the run before any set was reviewed, or null
    servers       a list of {server, outcome}: the word of each server (changes_not_watched, no_change, too_recent, ...)
    sets          a list of {server, change_key, state, outcome}: each set that was read, reviewed or noted. `outcome` is
                  noted, already_noted, already_reviewed, held, too_recent or any word of the flow
    skipped       a list of {server, source, change_time, reason}: the server-config rows whose in-use value did not change.
                  They are listed here and in no note.

The report is reports/change-review-runs/<run_key>.md and .json (the run key written as %XX for any other character). Both are written
under temporary names and moved with os.replace, so a crash leaves no half file under the final name. A run that is written again with
the same key replaces its report: a report holds the run, and there is no effect key on it.

Output: status, lite_status, continue, outcome, run_key, written, reasons.
    ok            written lists the two file names (md, json). continue true.
    precondition  the input is not valid. Outcome bad_input, continue false.
    error         a file could not be written. Outcome write_failed, continue false.
"""
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote

import cr_common as cr
import mc_common as mc

ITEM_FIELDS = {"servers": ("server", "outcome"), "sets": ("server", "change_key", "state", "outcome"),
               "skipped": ("server", "source", "change_time", "reason")}


def read_items(doc):
    """{name: list of objects with exactly the fields of ITEM_FIELDS, each value text}, or raises ValueError."""
    out = {}
    for name, fields in ITEM_FIELDS.items():
        items = doc[name]
        if not isinstance(items, list):
            raise ValueError(f"{name} must be a list")
        for i, item in enumerate(items):
            if not isinstance(item, dict) or sorted(item) != sorted(fields):
                raise ValueError(f"{name}[{i}] must be an object with {', '.join(fields)}")
            for f in fields:
                if not isinstance(item[f], str):
                    raise ValueError(f"{name}[{i}].{f} must be text")
        out[name] = [{f: item[f] for f in fields} for item in items]
    return out


def markdown(run_key, as_of, outcome, items):
    lines = [f"# Change review run {mc.shown(run_key)}", "", f"- Window ends: {mc.shown(as_of)}",
             f"- Stopped before any set: {mc.shown(outcome) if outcome else 'no'}", "", "## Servers", ""]
    lines += [f"- {mc.shown(s['server'])}: {mc.shown(s['outcome'])}" for s in items["servers"]] or ["- none"]
    lines += ["", "## Sets", ""]
    lines += [f"- {mc.shown(s['server'])} {mc.shown(s['change_key'])} ({mc.shown(s['state'])}): {mc.shown(s['outcome'])}"
              for s in items["sets"]] or ["- none"]
    lines += ["", "## Skipped (no note)", ""]
    lines += [f"- {mc.shown(s['server'])} {mc.shown(s['source'])} {mc.shown(s['change_time'])}: {mc.shown(s['reason'])}"
              for s in items["skipped"]] or ["- none"]
    return "\n".join(lines) + "\n"


def run(doc, config, report_dir=None):
    problem = cr.check_fields(doc, ("run_key", "as_of", "outcome", "servers", "sets", "skipped"))
    if problem:
        return cr.bad_input(problem)
    run_key, as_of, outcome = doc["run_key"], doc["as_of"], doc["outcome"]
    if not isinstance(run_key, str) or not cr.RUN_KEY.fullmatch(run_key):
        return cr.bad_input("run_key must be 1 to 80 letters, digits, dots, colons, dashes or underscores")
    if outcome is not None and not isinstance(outcome, str):
        return cr.bad_input("outcome must be text or null")
    try:
        mc.parse_time(as_of, require_offset=True)
        items = read_items(doc)
    except ValueError as e:
        return cr.bad_input(str(e))
    folder = cr.RUN_REPORT_DIR if report_dir is None else Path(report_dir)
    final = {kind: folder / f"{quote(run_key, safe='')}.{kind}" for kind in ("md", "json")}
    texts = {"md": markdown(run_key, as_of, outcome, items),
             "json": json.dumps({"run_key": run_key, "as_of": as_of, "outcome": outcome, **items}, indent=2, ensure_ascii=True) + "\n"}
    made = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for kind, path in final.items():
            tmp = path.with_name(path.name + ".tmp")
            made.append(tmp)
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(texts[kind])
        for tmp, path in zip(list(made), final.values()):
            os.replace(tmp, path)
            made.remove(tmp)
    except OSError as e:
        return cr.result("error", False, "write_failed", run_key=run_key, written=[],
                         reasons=[f"a file of the run report could not be written: {e.__class__.__name__}: {mc.shown(e, 200)}"])
    finally:
        for tmp in made:
            try:
                tmp.unlink()
            except OSError:
                pass
    names = [p.name for p in final.values()]
    return cr.result("ok", True, run_key=run_key, written=names, reasons=[f"wrote {', '.join(names)}"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
