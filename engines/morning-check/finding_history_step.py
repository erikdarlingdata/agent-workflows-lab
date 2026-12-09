"""Compares the findings of one morning check with the history of earlier runs, and stores the new history.

    python engines/morning-check/finding_history_step.py < input.json

The mapping from the build to the input of components/finding-history is here, in tested Python, so the n8n wiring holds no
logic. The component is loaded by its path and called in this process, as controls.py loads clean-result-control.

Input (JSON object):
    window_end      required: the end of the window, at the fixed hour of config.json, as for write_report. The run key of the
                    component is `morning-check:<window key>` (such as morning-check:2026-12-05T06Z), the key of the window
                    and not the key of the ledger, so a rerun of a night is a rerun.
    servers         [{server, gate}] as for write_report: at least one. Every server x category is one source.
    build           the output of build_findings. Its `window.end` must be `window_end`. It is `checked_at`, not now, so a rerun
                    of an old night is earlier than the newest run and is refused, and the same night is equal and goes ahead.
    investigations  as for write_report. The verdict of each finding is in the detail of its item.
config.json `retired_servers` is mapped to the `retired` input of the component, as "<server>/<kind>" for each kind of
`category_sources`: the open items of a server that left the list stop being "not checked" and are listed once as retired.

Mapping (the source of a read is "<server>/<kind>", the fingerprint is fingerprint("<server>/<kind>", kind, server)):
    in findings or not_investigated   ok
    in could_not_check                its own status word (an unknown word is error)
    in nothing_found                  empty
    in none of the lists              error (the rule of write_report: a read that gave no result did not look)
    in findings and in could_not_check   ok (the finding is there, so the read gave a result)
    finding detail                    {id, count, slice_truncated, verdict}. The id is never part of the fingerprint: its `-2`
                                      suffix depends on the other servers.

Storage: <report_dir>/history/morning-check.json. The key of the claim is morning-check.claim in the same folder, an
exclusive create while the step writes. It holds the pid and the UTC time of the call that made it. A claim older than
CLAIM_STALE_SECONDS (the figure of the run ledger, and the runner kills this step long before) is a write that did not
finish: it is taken over, and `reasons` names the take-over and the age. A younger claim is unavailable, and its age is in
the message. While the claim is held, the stale temporary files of the history file's own name are removed.
A night whose report json is already on disk is a precondition and nothing is read or written: the history of a night is stored
once, by the attempt whose report went out, because the report write keeps that report (#482).
Only a history that is not null is written. Each file is written through its own temporary file, fsync, then os.replace.
The stored file is copied to morning-check.json.bak first, unless the newest run in it is this run key: a rerun of the
newest night never touches the .bak, so the .bak stays the file of the night before, whatever the rerun changes. A history
that is the same as the stored one is not written again. A stored file that is missing while a .bak is there is a
precondition, because reading it as a first run would make every open item new and the next night would copy that over the .bak.

Output: status, continue, complete, reasons, report, stored, run_key, messages.
    status, complete, reasons, report   those of the component, or the step's own when it did not call it.
    stored      true when the file on disk holds the new history.
    continue    always true: a failed history never stops the report, whatever went wrong inside the step.
    unavailable a young claim is held, so nothing was read or written.
    precondition the input is not valid, the night's report is already on disk, the stored file does not parse or is missing beside a .bak, or the component
                refused (a history of another workflow, a run older than the newest stored one). Nothing is written and the
                stored file and .bak stay.
    error       the history could not be read or written, or the step failed in a way that it did not expect (only the class
                of the exception is named, never its message).
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "components" / "finding-history"))
import mc_common as mc  # noqa: E402
import write_report  # noqa: E402
import finding_history  # noqa: E402
from build_findings import CATEGORIES  # noqa: E402
from check_input import step_output  # noqa: E402
import step_records  # noqa: E402

WORKFLOW = "morning-check"
HISTORY_FILE = "morning-check.json"
CLAIM_FILE = "morning-check.claim"
# The words a could_not_check entry can carry. Anything else, ok and empty included, is a build that contradicts itself.
CANNOT = ("unavailable", "not_collected", "precondition", "error")
# A claim older than this is a write that did not finish. It is the figure of the run ledger's claim.
CLAIM_STALE_SECONDS = 600


def result(status, out, stored, run_key):
    """The answer of the step from the output of the component: its complete, reasons and report."""
    reasons = list(out.get("reasons", []))
    return {"status": status, "continue": True, "complete": out.get("complete") is True, "reasons": reasons,
            "report": list(out.get("report", [])), "stored": stored, "run_key": run_key, "messages": reasons}


def stop(status, message, run_key=None):
    return {"status": status, "continue": True, "complete": False, "reasons": [message], "report": [], "stored": False,
            "run_key": run_key, "messages": [message]}


def list_key_of(kind):
    return {k: lk for _, k, lk, *_ in CATEGORIES}.get(kind)


def sources_of(r):
    """{source name: status word}: every server x category, by the table in the docstring."""
    kind_of = lambda x: x.get("category") or x.get("kind")
    in_findings = {(x.get("server"), kind_of(x)) for x in r["findings"] + r["not_investigated"] if isinstance(x, dict)}
    cannot = {}
    for c in r["could_not_check"]:
        if isinstance(c, dict):
            cannot.setdefault((c.get("server"), kind_of(c)), c.get("status") if c.get("status") in CANNOT else "error")
    empty = {(x.get("server"), kind_of(x)) for x in r["nothing_found"] if isinstance(x, dict)}
    sources = {}
    for g in r["collection_health"]:
        for _, kind, *_ in CATEGORIES:
            key = (g["server"], kind)
            if key in in_findings:
                word = "ok"
            elif key in cannot:
                word = cannot[key]
            elif key in empty:
                word = "empty"
            else:
                word = "error"
            sources[f"{g['server']}/{kind}"] = {"status": word}
    return sources


def findings_of(r, build):
    """The findings of the component: one for each finding and each not_investigated entry of the build."""
    rows = {f.get("id"): f for f in build.get("findings", []) if isinstance(f, dict)}
    out = []
    for f in r["findings"]:
        data = (rows.get(f["id"]) or {}).get("data")
        rows_of = data.get(list_key_of(f["kind"])) if isinstance(data, dict) else None
        detail = {"id": f["id"], "count": len(rows_of) if isinstance(rows_of, list) else None,
                  "slice_truncated": f["slice_truncated"], "verdict": f["verdict"]}
        out.append((f["server"], f["kind"], detail))
    for n in r["not_investigated"]:
        detail = {"id": n.get("id"), "count": n.get("count"), "slice_truncated": n.get("slice_truncated") is True,
                  "verdict": "not investigated"}
        out.append((n.get("server"), n.get("kind") or n.get("category"), detail))
    return [{"fingerprint": finding_history.fingerprint(f"{server}/{kind}", kind, server), "source": f"{server}/{kind}",
             "title": f"{kind} on {server}", "detail": detail} for server, kind, detail in out]


def checked_at_of(build):
    """The time of the check: the end of the window of the build, never now. A rerun of an old night is then earlier than the
    newest run and is refused, and a rerun of the same night is equal and goes ahead. Raises ValueError."""
    window = build.get("window") if isinstance(build, dict) else None
    if not isinstance(window, dict):
        raise ValueError("the build has no window, so the time of the check is not known")
    return mc.parse_time(window.get("end"), require_offset=True)


def check_window(build, window_end):
    """The build must be the build of the window of this run, or its findings would be filed under another night's key.
    Raises ValueError."""
    if checked_at_of(build) != mc.parse_time(window_end, require_offset=True):
        raise ValueError(f"the build judged the window that ends {build['window'].get('end')}, not the window_end of this run")


def now():
    """The clock of the claim only. checked_at is never the clock."""
    return time.time()


def claim_text(moment):
    return f"pid {os.getpid()} at {mc.iso_z(datetime.fromtimestamp(moment, timezone.utc))}\n"


def make_claim(claim):
    """The exclusive create. Returns the text it wrote, which is how this call knows its claim later. Raises FileExistsError
    when the file is there. A write that fails after the create removes the file again and raises, or the next runs would find
    a claim that no call holds and answer `unavailable` until it is old (#64)."""
    fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            text = claim_text(now())
            f.write(text)
    except BaseException:
        try:
            os.unlink(claim)
        except OSError:
            pass
        raise
    return text


def take_claim(claim):
    """(made, age, text). made is true when this call holds the claim now, and text is what this call wrote into it (None when
    made is false). age is None for a claim that this call made new. For an old claim, age is its age in seconds: made is true
    when this call took it over (it is older than CLAIM_STALE_SECONDS), and false when it is younger or another call took it
    over first. Known limit of the take-over: two calls that find the same old claim can both take it over (the second deletes
    the claim that the first just made, then makes its own), so both get made true. For one night both write the same history,
    and the .bak is the file that each call read, not a second read of the path. When the taker was a later night, the slow call
    still writes its own history over the taker's file, and the taker's file is kept nowhere: not in the history, not in the .bak."""
    try:
        text = make_claim(claim)
    except FileExistsError:
        age = max(0, int(now() - claim.stat().st_mtime))
        if age <= CLAIM_STALE_SECONDS:
            return False, age, None
        os.unlink(claim)
        try:
            text = make_claim(claim)
        except FileExistsError:
            return False, age, None
        return True, age, text
    return True, None, text


def release_claim(claim, text):
    """Removes the claim only when it still holds what this call wrote. A write that ran past CLAIM_STALE_SECONDS lost its claim
    to a taker, and the claim that is there is the taker's: removing it by name would let a third call in (#64). The check is not
    atomic: this reads the claim and then removes it, so a taker that comes between the two steps loses its claim, the same short
    gap as the take-over limit of take_claim."""
    try:
        if claim.read_bytes() == text.encode("utf-8"):
            os.unlink(claim)
    except OSError:
        pass


def held_message(claim, age):
    return (f"another write holds the claim ({claim.name}, {age} s old), so the history was not read or written. A claim older "
            f"than {CLAIM_STALE_SECONDS} s is taken over. If no write is running, delete it in the history folder and run again")


def taken_over_reason(claim, age):
    return f"took over {claim.name}, a claim {age} s old: a write did not finish, and it no longer blocks the history"


def remove_stale_temps(folder):
    """The temporary files of a write that died (a kill cannot run the cleanup). Only this file's own name pattern, and only
    while the claim is held, so a live write's temporary file is never taken."""
    for stale in folder.glob(HISTORY_FILE + ".*.tmp"):
        try:
            stale.unlink()
        except OSError:
            pass


def not_json_message(path):
    # The text of the parser's message differs between Python versions, so it is not in the answer.
    return (f"the stored history {path.name} is not one JSON object, so it was not read or changed. To go back a night, copy "
            f"{path.name}.bak over it. To start a new history, delete both files")


def orphaned_bak(folder):
    return (folder / (HISTORY_FILE + ".bak")).exists()


def orphaned_bak_message(path):
    return (f"the stored history {path.name} is missing and {path.name}.bak is there, so nothing was written. Copy the .bak back, "
            "or delete it to start a new history")


def read_stored(path):
    """(text, history). Raises ValueError when the file does not parse as one JSON object."""
    if not path.exists():
        return None, None

    def refuse(name):
        raise ValueError(f"{name} is not JSON")
    text = path.read_bytes().decode("utf-8-sig")
    history = json.loads(text, parse_constant=refuse)
    if not isinstance(history, dict):
        raise ValueError("the stored history is not a JSON object")
    return text, history


def newest_run_key(history):
    runs = history.get("runs") if isinstance(history, dict) else None
    last = runs[-1] if isinstance(runs, list) and runs else None
    return last.get("run_key") if isinstance(last, dict) else None


def sync(fd):
    os.fsync(fd)


def write_through_temp(folder, name, data):
    """Writes the bytes whole or not at all: a temporary file in the same folder, fsync, then os.replace. Without the fsync a
    power loss can leave the new name with no bytes."""
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            sync(f.fileno())
        os.replace(tmp, folder / name)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_history(folder, path, history, old_text, rerun):
    """Writes the history whole or not at all. Returns the text that is on disk. The .bak is the text that read_stored read (not
    a second read of the path, which another call may have replaced since), written through its own temporary file, and only
    when this is not a rerun of the newest night: a rerun that changes the history must not put the first run of the same night
    over the .bak of the night before. A byte order mark of the stored file is not copied into the .bak."""
    text = json.dumps(history, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if old_text == text:
        return text
    if old_text is not None and not rerun:
        write_through_temp(folder, path.name + ".bak", old_text.encode("utf-8"))
    write_through_temp(folder, path.name, text.encode("utf-8"))
    return text


def write_failed(out, run_key, e):
    answer = result("error", out, False, run_key)
    answer["reasons"].append(f"the history could not be written: {e.__class__.__name__}")
    answer["messages"] = answer["reasons"]
    return answer


def unexpected(e, run_key):
    """A failure that the step did not expect still continues. Only the class is named: the text of a message can carry anything."""
    return stop("error", f"the history failed with {e.__class__.__name__}", run_key)


def check_retired(config):
    """retired_servers of config.json is a list of server names: text, not blank, and with no space at its start or end (a name
    with one retires nothing). A string would be read letter by letter, and null would fail inside the claim with a message
    that does not name config.json."""
    retired = config.get("retired_servers", [])
    if not isinstance(retired, list) or not all(isinstance(n, str) and n.strip() and n == n.strip() for n in retired):
        raise ValueError("retired_servers of config.json must be a list of server names")


def retired_of(config):
    return [f"{server}/{kind}" for server in config.get("retired_servers", []) for kind in config["category_sources"]]


def run(doc, config, report_dir=None):
    # The records of a for_each become the shape of today first, and today's shape stays as it is (#170).
    doc = step_records.normalize(doc)
    try:
        check_retired(config)
        key = write_report.key_of_window(doc.get("window_end"), config)
        r = write_report.analyse(dict(doc, run_key=key))
        build = step_output(doc.get("build"))
        checked_at = checked_at_of(build)
        check_window(build, doc["window_end"])
    except ValueError as e:
        return stop("precondition", str(e))
    except Exception as e:
        return unexpected(e, None)
    run_key = f"{WORKFLOW}:{key}"
    report_folder, _, report_json, _ = write_report.report_paths(key, config, report_dir)
    folder = report_folder / "history"
    path, claim = folder / HISTORY_FILE, folder / CLAIM_FILE
    taken = None

    def noted(answer):
        if taken is not None:
            answer["reasons"].insert(0, taken_over_reason(claim, taken))
            answer["messages"] = answer["reasons"]
        return answer
    try:
        # Inside the try, because Path.exists raises PermissionError for a folder above the report with no search right, and
        # that must answer error with continue true and the class only, as the folder errors below do (#523 round 1).
        if report_json.exists():
            # The history of a night is written once, by the attempt whose report went out (#482). The report write keeps the
            # first report of a night, so a second attempt that stored its own history would leave a history that no report
            # shows: an item new on that attempt would be chronic or resolved the next night without ever being reported as new.
            return stop("precondition", f"the report of run key {key} is already on disk, so the history of this night was "
                                        "stored by the run that wrote it and is not changed", run_key)
        folder.mkdir(parents=True, exist_ok=True)
        made, age, mine = take_claim(claim)
        if not made:
            return stop("unavailable", held_message(claim, age), run_key)
        taken = age
        try:
            remove_stale_temps(folder)
            try:
                old_text, history = read_stored(path)
            except ValueError:
                return noted(stop("precondition", not_json_message(path), run_key))
            if history is None and orphaned_bak(folder):
                return noted(stop("precondition", orphaned_bak_message(path), run_key))
            out = finding_history.evaluate({
                "workflow": WORKFLOW, "run_key": run_key, "checked_at": mc.iso_z(checked_at), "sources": sources_of(r),
                "findings": findings_of(r, build), "retired": retired_of(config), "history": history})
            if out.get("history") is None:
                return noted(result(out["status"], out, False, run_key))
            try:
                write_history(folder, path, out["history"], old_text, history is not None and newest_run_key(history) == run_key)
            except OSError as e:
                return noted(write_failed(out, run_key, e))
            return noted(result(out["status"], out, True, run_key))
        finally:
            release_claim(claim, mine)
    except OSError as e:
        return noted(stop("error", f"the history folder could not be used: {e.__class__.__name__}", run_key))
    except Exception as e:
        return noted(unexpected(e, run_key))


if __name__ == "__main__":
    sys.exit(mc.main(run))
