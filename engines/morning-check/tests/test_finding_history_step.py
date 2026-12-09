"""Test of finding_history_step.py: every case in cases/finding_history_step, and the planted defects.

    python engines/morning-check/tests/test_finding_history_step.py

A case is {"description", "plants", "initial", "runs"}. `initial` is the files that are in the history folder before the first
run ({name: text, or an object that is written as JSON}). Each run is {"input", "expect", "listing", "disk", ...}: `expect` is a
subset of the output (casebase.mismatch), `listing` the exact names in the history folder afterwards, and `disk` says whether
the files of the folder are "changed" or "unchanged" by the run. Every case runs in a temporary folder and nothing else is written.

More keys of a case, for what a plain input cannot say:
    config          settings that replace those of config.json for the case.
    ages            {file name: seconds}: the file in `initial` is made that old. The clock of the claim is fixed at FIXED_NOW.
    directories     names of folders made in the history folder before the first run (an entry that cannot be unlinked).
A run can also have:
    config              settings for this run only, over those of the case.
    bak_is_the_file_of_run   n: the .bak after the run is the stored file that run n left.
    files_unchanged     names of files in the folder whose bytes are the same after the run.
    replaced            the os.replace calls of the run, in order, as [how, target]: how is "synced temp" for a temporary file of
                        the same folder that was fsynced before the replace, and "other" for anything else.
    report_in_place     true: the report json of the night is in the report folder before the run (#482).
    claim_text          the text of the claim while the component runs, with the pid written as <pid>.
    claim_text_raises   the error that claim_text raises (the claim is created, then its text cannot be written).
    claim_replaced_by   text that replaces the claim while the component runs, as a taker of an old claim would: the claim after
                        the run must still be that text.
    file_replaced_after_read   text that replaces the stored file right after the step read it, as another call that ran to the
                        end would.
    os_replace_raises   {"target", "error"}: os.replace raises that error for that target file.
    read_bytes_raises   the error that reading the stored file raises.
    evaluate_raises     the error that the component raises.
"""
import builtins
import copy
import inspect
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import mc_common  # noqa: E402
import finding_history_step as step  # noqa: E402
import finding_history  # noqa: E402

CONFIG = mc_common.load_config()


def snapshot(folder):
    return {p.name: (b"<folder>" if p.is_dir() else p.read_bytes()) for p in folder.iterdir()} if folder.exists() else {}


FIXED_NOW = 1_800_000_000.0


def moving_time(moment):
    """Issue 336. The `time` of the module for one call: the first read gives `moment` and each later read is an hour after the
    one before, as when the host clock steps between two reads."""
    reads = []

    def read():
        reads.append(None)
        return moment + 3600 * (len(reads) - 1)

    return types.SimpleNamespace(time=read)


IMPORT_MOMENT = time.time()  # what a clock read once at import would hold


def raised(name):
    return getattr(builtins, name)("planted: this text must never reach the answer")


def run_case(case):
    """The problems of one case, as lines. An empty list is a pass."""
    problems = []
    config = dict(CONFIG, **case.get("config", {}))
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(step, "now", lambda: FIXED_NOW):
        folder = Path(tmp) / "history"
        if case.get("initial") or case.get("directories"):
            folder.mkdir()
            for name in case.get("directories", []):
                (folder / name).mkdir()
            for name, content in case["initial"].items():
                text = content if isinstance(content, str) else json.dumps(content, indent=2) + "\n"
                (folder / name).write_text(text, encoding="utf-8", newline="\n")
            for name, seconds in case.get("ages", {}).items():
                os.utime(folder / name, (FIXED_NOW - seconds, FIXED_NOW - seconds))
        outputs, mains = [], []
        for i, run in enumerate(case["runs"]):
            if run.get("report_in_place"):
                # The report json of the night, as the report write leaves it (#482): the history of this night was stored
                # by the run that wrote it.
                report_key = step.write_report.key_of_window(run["input"]["window_end"], config)
                (Path(tmp) / f"{report_key}.json").write_text("{}\n", encoding="utf-8", newline="\n")
            before = snapshot(folder)
            seen, claims, calls, last, unclaimed = [], [], [], [None], []
            current = finding_history.evaluate
            real_replace, real_fsync, real_read_bytes = os.replace, os.fsync, Path.read_bytes

            def spy(document, current=current, seen=seen, claims=claims):
                seen.append(copy.deepcopy(document))
                claims.append((folder / "morning-check.claim").read_text(encoding="utf-8").replace(str(os.getpid()), "<pid>"))
                if "claim_replaced_by" in run:
                    (folder / "morning-check.claim").write_text(run["claim_replaced_by"], encoding="utf-8", newline="\n")
                if run.get("evaluate_raises"):
                    raise raised(run["evaluate_raises"])
                return current(document)

            def fsync_spy(fd):
                # what the file held when it was synced: bytes written after the sync are not on disk when the power fails
                last[0] = ("fsync", os.fstat(fd).st_size)
                return real_fsync(fd)

            def replace_spy(src, dst, *a, **k):
                fault = run.get("os_replace_raises")
                if fault and Path(dst).name == fault["target"]:
                    raise raised(fault["error"])
                src, dst = Path(src), Path(dst)
                temp = (isinstance(last[0], tuple) and last[0][1] == src.stat().st_size and src.parent == dst.parent and src.name != dst.name
                        and src.name.startswith(dst.name + ".") and src.name.endswith(".tmp"))
                calls.append(["synced temp" if temp else "other", dst.name])
                if not (folder / "morning-check.claim").exists():
                    unclaimed.append(dst.name)
                last[0] = "replace"
                return real_replace(src, dst, *a, **k)

            def read_bytes_spy(self):
                if run.get("read_bytes_raises") and self.name == "morning-check.json":
                    raise raised(run["read_bytes_raises"])
                return real_read_bytes(self)
            real_read_stored, real_claim_text = step.read_stored, step.claim_text

            def read_stored_spy(path):
                got = real_read_stored(path)
                if "file_replaced_after_read" in run:
                    path.write_text(run["file_replaced_after_read"], encoding="utf-8", newline="\n")
                return got

            def claim_text_spy(moment):
                if run.get("claim_text_raises"):
                    raise raised(run["claim_text_raises"])
                return real_claim_text(moment)
            with mock.patch.object(finding_history, "evaluate", spy), mock.patch("os.replace", replace_spy), \
                    mock.patch("os.fsync", fsync_spy), mock.patch.object(Path, "read_bytes", read_bytes_spy), \
                    mock.patch.object(step, "read_stored", read_stored_spy), mock.patch.object(step, "claim_text", claim_text_spy):
                out = step.run(copy.deepcopy(run["input"]), dict(config, **run.get("config", {})), report_dir=tmp)
            after = snapshot(folder)
            outputs.append(out)
            where = f"run {i + 1}"
            problem = cb.mismatch(run["expect"], out, where)
            if problem:
                problems.append(problem)
            # what the step handed to the component: the mapping of the build, exactly
            if ("component_input" in run) != bool(seen):
                problems.append(f"{where}: the component was {'called' if seen else 'not called'}")
            elif seen:
                problem = cb.mismatch(run["component_input"], seen[-1], f"{where} component input")
                if problem:
                    problems.append(problem)
            if sorted(after) != run["listing"]:
                problems.append(f"{where}: the folder holds {sorted(after)}, expected {run['listing']}")
            if (before != after) != (run["disk"] == "changed"):
                problems.append(f"{where}: the files are {'changed' if before != after else 'unchanged'}, expected {run['disk']}")
            if "same_output_as" in run and out != outputs[run["same_output_as"] - 1]:
                problems.append(f"{where}: not the same output as run {run['same_output_as']}")
            if run.get("bak_is_the_file_before") and after.get("morning-check.json.bak") != before.get("morning-check.json"):
                problems.append(f"{where}: the .bak is not the file that was there before the run")
            if "bak_is_the_file_of_run" in run and after.get("morning-check.json.bak") != mains[run["bak_is_the_file_of_run"] - 1]:
                problems.append(f"{where}: the .bak is not the file that run {run['bak_is_the_file_of_run']} stored")
            mains.append(after.get("morning-check.json"))
            for name in run.get("files_unchanged", []):
                if after.get(name) != before.get(name):
                    problems.append(f"{where}: {name} changed")
            if unclaimed:
                problems.append(f"{where}: os.replace of {unclaimed} ran while no claim was there")
            if "replaced" in run and calls != run["replaced"]:
                problems.append(f"{where}: os.replace was called as {calls}, expected {run['replaced']}")
            if "claim_replaced_by" in run and after.get("morning-check.claim") != run["claim_replaced_by"].encode("utf-8"):
                problems.append(f"{where}: the claim is {after.get('morning-check.claim')}, expected the text that replaced it")
            if "claim_text" in run and claims != [run["claim_text"]]:
                problems.append(f"{where}: the claim read {claims}, expected {[run['claim_text']]}")
    return problems


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("finding_history_step")), 32)

    def test_each_case_gets_its_answer_and_its_files(self):
        for path in cb.cases("finding_history_step"):
            case = cb.load(path)
            with self.subTest(case=path.stem):
                self.assertEqual(run_case(case), [], case["description"])


class Mapping(unittest.TestCase):
    """What a case cannot show: the output of the step is the output of the component, and the step never uses the clock."""

    def test_the_step_calls_the_component_in_this_process_and_loads_it_by_path(self):
        self.assertTrue(Path(finding_history.__file__).samefile(cb.MC.parents[1] / "components" / "finding-history" / "finding_history.py"))

    def test_the_answer_of_the_step_always_continues(self):
        first = cb.load(cb.cases("finding_history_step")[0])
        for run in first["runs"]:
            with tempfile.TemporaryDirectory() as tmp:
                broken = copy.deepcopy(run["input"])
                broken["build"] = None
                out = step.run(broken, CONFIG, report_dir=tmp)
                self.assertEqual((out["status"], out["continue"], out["stored"]), ("precondition", True, False))
                self.assertEqual(sorted(p.name for p in Path(tmp).rglob("*")), [])

    def test_a_report_folder_that_cannot_be_searched_is_an_error_that_continues_and_names_only_the_class(self):
        # Path.exists raises PermissionError for a folder above the report with no search right (Python 3.10 to 3.13). The stub
        # raises the same error on every platform, so the case needs no chmod and runs on Windows too.
        class Unsearchable:
            def exists(self):
                raise PermissionError(13, "Permission denied: a path that must not be shown")

        # a case whose first run is ok, so its input reaches the report check
        ok_case = cb.load(cb.MC / "cases" / "finding_history_step" / "a-read-in-findings-and-in-could-not-check-is-ok.json")
        doc = copy.deepcopy(ok_case["runs"][0]["input"])
        with tempfile.TemporaryDirectory() as tmp:
            folder, md, _, claim = step.write_report.report_paths(step.write_report.key_of_window(doc["window_end"], CONFIG), CONFIG, tmp)
            stub = lambda key, config, report_dir=None: (folder, md, Unsearchable(), claim)
            with mock.patch.object(step.write_report, "report_paths", stub):
                out = step.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(
                (out["status"], out["continue"], out["stored"], out["messages"]),
                ("error", True, False, ["the history folder could not be used: PermissionError"]))
            self.assertEqual(sorted(p.name for p in Path(tmp).rglob("*")), [])

    def test_config_json_has_a_retired_servers_list(self):
        self.assertIsInstance(CONFIG.get("retired_servers"), list)

    def test_a_config_without_retired_servers_retires_nothing(self):
        config = {k: v for k, v in CONFIG.items() if k != "retired_servers"}
        step.check_retired(config)
        self.assertEqual(step.retired_of(config), [])

    def test_a_claim_that_is_gone_at_the_release_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            step.release_claim(Path(tmp) / "morning-check.claim", "pid 1 at 2027-01-15T08:00:00Z\n")

    def test_make_claim_returns_the_text_that_is_in_the_file_when_the_clock_moves(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(step, "now", side_effect=[FIXED_NOW, FIXED_NOW + 1]):
            claim = Path(tmp) / "morning-check.claim"
            self.assertEqual(step.make_claim(claim), claim.read_text(encoding="utf-8"))


    def test_the_claim_is_dated_and_aged_by_the_clock_at_the_call(self):
        # Issue 336. The cases replace `now` itself, so a clock read once at import and returned by `now` passes them. This case
        # replaces the clock of the module instead: each call gets a new one that moves an hour at each read.
        with tempfile.TemporaryDirectory() as tmp:
            claim = Path(tmp) / "morning-check.claim"
            with mock.patch.object(step, "time", moving_time(FIXED_NOW)):
                made = step.make_claim(claim)
            self.assertEqual(made, step.claim_text(FIXED_NOW))
            self.assertEqual(claim.read_text(encoding="utf-8"), made)
            os.utime(claim, (FIXED_NOW - 60, FIXED_NOW - 60))
            with mock.patch.object(step, "time", moving_time(FIXED_NOW)):
                self.assertEqual(step.take_claim(claim), (False, 60, None))

def _sources_with(statuses_for):
    """A replacement of sources_of that changes the statuses the real one gives, for the planted defects."""
    original = step.sources_of

    def planted(r):
        return statuses_for(r, original(r))
    return planted


def _cannot_keys(r):
    return {f"{c['server']}/{c.get('category') or c.get('kind')}" for c in r["could_not_check"]}


def _listed_cannot_keys(r):
    """The reads that the build itself lists as could not check. write_report.analyse adds the reads that are in no list
    with the reason below, and those are not in this set."""
    return {f"{c['server']}/{c.get('category') or c.get('kind')}" for c in r["could_not_check"]
            if c.get("reason") != "no result from build_findings"}


def _nothing_keys(r):
    return {f"{n['server']}/{n.get('category') or n.get('kind')}" for n in r["nothing_found"]}


def _write_with_backup_always(folder, path, history, old_text, rerun):
    text = json.dumps(history, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if old_text is not None:
        (folder / (path.name + ".bak")).write_text(old_text, encoding="utf-8", newline="\n")
        if old_text == text:
            return text
    path.write_text(text, encoding="utf-8", newline="\n")
    return text


def _write_without_backup(folder, path, history, old_text, rerun):
    text = json.dumps(history, indent=2, sort_keys=True, allow_nan=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    return text


def _write_that_backs_up_a_rerun(folder, path, history, old_text, rerun):
    return _ORIGINAL_WRITE_HISTORY(folder, path, history, old_text, False)


def _write_in_place(folder, name, data):
    (folder / name).write_bytes(data)


def _write_that_leaves_its_temp_file(folder, name, data):
    import tempfile as tf
    fd, tmp = tf.mkstemp(dir=folder, prefix=name + ".", suffix=".tmp")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, folder / name)


def _stale_temps_all_gone(folder):
    for stale in folder.glob("*.tmp"):
        stale.unlink()


def _write_failed_that_keeps_the_status(out, run_key, e):
    answer = _ORIGINAL_WRITE_FAILED(out, run_key, e)
    answer["status"] = out["status"]
    return answer


def _unexpected_that_shows_the_message(e, run_key):
    return _ORIGINAL_STOP("error", f"the history failed with {e.__class__.__name__}: {e}", run_key)


def _unexpected_that_reraises(e, run_key):
    raise e


def _read_stored_that_forgives(path):
    try:
        return _ORIGINAL_READ_STORED(path)
    except ValueError:
        return None, None


def _read_stored_without_bom(path):
    if not path.exists():
        return None, None
    text = path.read_bytes().decode("utf-8")
    history = json.loads(text)
    if not isinstance(history, dict):
        raise ValueError("the stored history is not a JSON object")
    return text, history


def _read_stored_that_accepts_nan(path):
    if not path.exists():
        return None, None
    text = path.read_bytes().decode("utf-8-sig")
    history = json.loads(text)
    if not isinstance(history, dict):
        raise ValueError("the stored history is not a JSON object")
    return text, history


def _read_stored_that_takes_null(path):
    try:
        return _ORIGINAL_READ_STORED(path)
    except ValueError:
        if path.read_bytes().decode("utf-8-sig").strip() == "null":
            return None, None
        raise


def _read_stored_that_forgives_a_file_it_cannot_read(path):
    try:
        return _ORIGINAL_READ_STORED(path)
    except OSError:
        return None, None


def _check_window_as_text(build, window_end):
    if build["window"]["end"] != window_end:
        raise ValueError("the window_end is not the same text")


def _not_json_message_without_the_bak(path):
    return f"the stored history {path.name} is not one JSON object, so it was not read or changed"


def _evaluate_that_forgets_the_workflow(document):
    history = document.get("history")
    if isinstance(history, dict):
        document = dict(document, history=dict(history, workflow=document["workflow"]))
    return _ORIGINAL_EVALUATE(document)


def _findings_with_the_id_in_the_fingerprint(r, build):
    return [dict(f, fingerprint=finding_history.fingerprint(f["source"], "id", f["detail"]["id"]))
            for f in _ORIGINAL_FINDINGS_OF(r, build)]


def _findings_without_the_count(r, build):
    return [dict(f, detail=dict(f["detail"], count=None)) for f in _ORIGINAL_FINDINGS_OF(r, build)]


def _stop_that_halts(status, message, run_key=None):
    return dict(_ORIGINAL_STOP(status, message, run_key), **{"continue": False})


def _result_that_always_says_stored(status, out, stored, run_key):
    return dict(_ORIGINAL_RESULT(status, out, stored, run_key), stored=True)


def _evaluate_that_drops_retired_names_still_read(document):
    sources = document.get("sources") or {}
    return _ORIGINAL_EVALUATE(dict(document, retired=[n for n in document.get("retired") or [] if n not in sources]))


def _result_where_a_note_makes_it_incomplete(status, out, stored, run_key):
    return dict(_ORIGINAL_RESULT(status, out, stored, run_key), complete=out.get("complete") is True and not out.get("reasons"))


def _take_claim_after_the_sweep(claim):
    step.remove_stale_temps(claim.parent)
    return _ORIGINAL_TAKE_CLAIM(claim)


def _take_claim_that_takes_the_edge(claim):
    """The same as take_claim, with a claim of exactly CLAIM_STALE_SECONDS taken over."""
    try:
        text = step.make_claim(claim)
    except FileExistsError:
        age = max(0, int(step.now() - claim.stat().st_mtime))
        if age < step.CLAIM_STALE_SECONDS:
            return False, age, None
        os.unlink(claim)
        try:
            text = step.make_claim(claim)
        except FileExistsError:
            return False, age, None
        return True, age, text
    return True, None, text


def _release_that_removes_any_claim(claim, text):
    try:
        os.unlink(claim)
    except OSError:
        pass


def _make_claim_that_keeps_a_claim_it_could_not_write(claim):
    fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        text = step.claim_text(step.now())
        f.write(text)
    return text


def _write_history_that_reads_the_path_again(folder, path, history, old_text, rerun):
    text = json.dumps(history, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if old_text == text:
        return text
    if old_text is not None and not rerun:
        step.write_through_temp(folder, path.name + ".bak", path.read_bytes())
    step.write_through_temp(folder, path.name, text.encode("utf-8"))
    return text


def _sweep_that_stops_at_an_entry_it_cannot_remove(folder):
    for stale in folder.glob(step.HISTORY_FILE + ".*.tmp"):
        try:
            stale.unlink()
        except FileNotFoundError:
            pass


def _run_with_the_input_stage_except_narrowed(doc, config, report_dir=None):
    """step.run with the except Exception of the input stage (before the claim) narrowed to KeyError."""
    source = inspect.getsource(_ORIGINAL_RUN)
    narrowed = source.replace("    except Exception as e:\n        return unexpected(e, None)",
                              "    except KeyError as e:\n        return unexpected(e, None)")
    assert narrowed != source
    names = dict(vars(step))
    exec(narrowed, names)
    return names["run"](doc, config, report_dir)


def _check_retired_without_the_text_test(config):
    retired = config.get("retired_servers", [])
    if not isinstance(retired, list) or not all(n.strip() and n == n.strip() for n in retired):
        raise ValueError("retired_servers of config.json must be a list of server names")


def _check_retired_that_accepts_a_space_at_the_edge(config):
    retired = config.get("retired_servers", [])
    if not isinstance(retired, list) or not all(isinstance(n, str) and n.strip() for n in retired):
        raise ValueError("retired_servers of config.json must be a list of server names")


def _check_retired_that_accepts_a_blank_name(config):
    retired = config.get("retired_servers", [])
    if not isinstance(retired, list) or not all(isinstance(n, str) and n == n.strip() for n in retired):
        raise ValueError("retired_servers of config.json must be a list of server names")


def _check_retired_that_checks_only_the_start(config):
    retired = config.get("retired_servers", [])
    if not isinstance(retired, list) or not all(isinstance(n, str) and n.strip() and n == n.lstrip() for n in retired):
        raise ValueError("retired_servers of config.json must be a list of server names")


def _make_claim_that_cleans_up_only_after_an_oserror(claim):
    fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            text = step.claim_text(step.now())
            f.write(text)
    except OSError:
        try:
            os.unlink(claim)
        except OSError:
            pass
        raise
    return text


def _release_that_fails_when_the_claim_is_gone(claim, text):
    if claim.read_bytes() == text.encode("utf-8"):
        os.unlink(claim)


def _make_claim_that_returns_a_second_text(claim):
    fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(step.claim_text(step.now()))
    except BaseException:
        try:
            os.unlink(claim)
        except OSError:
            pass
        raise
    return step.claim_text(step.now())


def _write_history_after_the_release(folder, path, history, old_text, rerun):
    (folder / step.CLAIM_FILE).unlink()
    return _ORIGINAL_WRITE_HISTORY(folder, path, history, old_text, rerun)


def _write_synced_before_the_bytes(folder, name, data):
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=name + ".", suffix=".tmp")
    with os.fdopen(fd, "wb") as f:
        os.fsync(f.fileno())
        f.write(data)
    os.replace(tmp, folder / name)


_ORIGINAL_READ_STORED = step.read_stored
_ORIGINAL_WRITE_HISTORY = step.write_history
_ORIGINAL_WRITE_FAILED = step.write_failed
_ORIGINAL_EVALUATE = finding_history.evaluate
_ORIGINAL_FINDINGS_OF = step.findings_of
_ORIGINAL_STOP = step.stop
_ORIGINAL_RESULT = step.result
_ORIGINAL_TAKE_CLAIM = step.take_claim
_ORIGINAL_RUN = step.run
_ORIGINAL_REPORT_PATHS = step.write_report.report_paths


def _report_paths_with_no_report_json(key, config, report_dir=None):
    folder, md, js, claim = _ORIGINAL_REPORT_PATHS(key, config, report_dir)
    return folder, md, folder / "no-such-report.json", claim


def _run_that_looks_for_the_report_outside_the_try(doc, config, report_dir=None):
    """The check of the report json where it was before round 1 of #523: before the try of run, so an error of it leaves run."""
    key = step.write_report.key_of_window(doc.get("window_end"), config)
    step.write_report.report_paths(key, config, report_dir)[2].exists()
    return _ORIGINAL_RUN(doc, config, report_dir)


_FAR_FUTURE = mc_common.parse_time("2030-01-01T00:00:00Z")

# Planted defects: each replaces one rule of the step, and the cases that name it must fail while it is in place.
# name: (object, attribute, replacement)
PLANTS = {
    "nothing_is_stored": (step, "write_history", lambda folder, path, history, old_text, rerun: ""),
    "the_old_file_is_always_copied_to_bak": (step, "write_history", _write_with_backup_always),
    "the_old_file_is_not_kept_as_bak": (step, "write_history", _write_without_backup),
    "checked_at_is_the_clock": (step, "checked_at_of", lambda build: _FAR_FUTURE),
    "a_held_claim_is_ignored": (step, "take_claim", lambda claim: (True, None, "")),
    "a_file_that_does_not_parse_is_a_first_run": (step, "read_stored", _read_stored_that_forgives),
    "a_history_of_another_workflow_is_taken": (finding_history, "evaluate", _evaluate_that_forgets_the_workflow),
    "a_source_that_could_not_check_says_empty": (step, "sources_of", _sources_with(
        lambda r, s: {k: ({"status": "empty"} if k in _cannot_keys(r) else v) for k, v in s.items()})),
    "a_source_in_no_list_says_empty": (step, "sources_of", _sources_with(
        lambda r, s: {k: ({"status": "empty"} if v["status"] == "error" and k not in _listed_cannot_keys(r) else v) for k, v in s.items()})),
    "an_unknown_word_of_could_not_check_passes_on": (step, "CANNOT", ("unavailable", "not_collected", "precondition", "error", "ok", "empty")),
    "nothing_found_beats_could_not_check": (step, "sources_of", _sources_with(
        lambda r, s: {k: ({"status": "empty"} if k in _nothing_keys(r) else v) for k, v in s.items()})),
    "the_finding_id_is_in_the_fingerprint": (step, "findings_of", _findings_with_the_id_in_the_fingerprint),
    "the_count_is_left_out_of_the_detail": (step, "findings_of", _findings_without_the_count),
    "a_build_for_another_window_is_taken": (step, "check_window", lambda build, window_end: None),
    "a_stop_halts_the_run": (step, "stop", _stop_that_halts),
    "a_refused_history_says_stored": (step, "result", _result_that_always_says_stored),
    "a_rerun_of_the_newest_night_is_copied_to_bak": (step, "write_history", _write_that_backs_up_a_rerun),
    "a_missing_stored_file_beside_a_bak_is_a_first_run": (step, "orphaned_bak", lambda folder: False),
    "an_old_claim_is_never_taken_over": (step, "CLAIM_STALE_SECONDS", 10 ** 9),
    "a_young_claim_is_taken_over": (step, "CLAIM_STALE_SECONDS", 0),
    "the_claim_says_nothing": (step, "claim_text", lambda moment: ""),
    "an_unexpected_error_stops_the_run": (step, "unexpected", _unexpected_that_reraises),
    "the_message_of_an_unexpected_error_is_shown": (step, "unexpected", _unexpected_that_shows_the_message),
    "the_files_are_written_in_place": (step, "write_through_temp", _write_in_place),
    "the_temp_file_is_not_synced": (step, "sync", lambda fd: None),
    "a_failed_write_leaves_its_temp_file": (step, "write_through_temp", _write_that_leaves_its_temp_file),
    "a_failed_write_keeps_the_status_of_the_component": (step, "write_failed", _write_failed_that_keeps_the_status),
    "stale_temp_files_are_left": (step, "remove_stale_temps", lambda folder: None),
    "every_tmp_file_is_removed": (step, "remove_stale_temps", _stale_temps_all_gone),
    "the_precondition_does_not_name_the_bak": (step, "not_json_message", _not_json_message_without_the_bak),
    "a_retired_server_is_not_sent_to_the_component": (step, "retired_of", lambda config: []),
    "a_stored_file_that_cannot_be_read_is_a_first_run": (step, "read_stored", _read_stored_that_forgives_a_file_it_cannot_read),
    "a_stored_null_is_a_first_run": (step, "read_stored", _read_stored_that_takes_null),
    "the_bom_of_the_stored_file_is_not_stripped": (step, "read_stored", _read_stored_without_bom),
    "nan_in_the_stored_file_is_accepted": (step, "read_stored", _read_stored_that_accepts_nan),
    "the_window_end_is_compared_as_text": (step, "check_window", _check_window_as_text),
    "retired_servers_is_not_checked": (step, "check_retired", lambda config: None),
    "a_retired_server_still_listed_is_read_as_usual": (finding_history, "evaluate", _evaluate_that_drops_retired_names_still_read),
    "a_note_makes_the_history_incomplete": (step, "result", _result_where_a_note_makes_it_incomplete),
    "the_temps_are_swept_before_the_claim": (step, "take_claim", _take_claim_after_the_sweep),
    "the_temp_file_is_synced_before_it_is_written": (step, "write_through_temp", _write_synced_before_the_bytes),
    "a_claim_at_the_limit_is_taken_over": (step, "take_claim", _take_claim_that_takes_the_edge),
    "a_call_removes_the_claim_of_a_taker": (step, "release_claim", _release_that_removes_any_claim),
    "a_claim_that_could_not_be_written_stays": (step, "make_claim", _make_claim_that_keeps_a_claim_it_could_not_write),
    "the_bak_is_read_from_the_path_again": (step, "write_history", _write_history_that_reads_the_path_again),
    "the_sweep_stops_at_an_entry_it_cannot_remove": (step, "remove_stale_temps", _sweep_that_stops_at_an_entry_it_cannot_remove),
    "an_unexpected_error_of_the_input_is_not_caught": (step, "run", _run_with_the_input_stage_except_narrowed),
    "a_name_that_is_not_text_is_not_checked": (step, "check_retired", _check_retired_without_the_text_test),
    "a_name_with_a_space_at_its_edge_is_not_checked": (step, "check_retired", _check_retired_that_accepts_a_space_at_the_edge),
    "a_blank_name_is_not_checked": (step, "check_retired", _check_retired_that_accepts_a_blank_name),
    "a_space_at_the_end_of_a_name_is_not_checked": (step, "check_retired", _check_retired_that_checks_only_the_start),
    "a_claim_is_removed_only_after_an_oserror": (step, "make_claim", _make_claim_that_cleans_up_only_after_an_oserror),
    "the_claim_is_released_before_the_write": (step, "write_history", _write_history_after_the_release),
    "a_claim_that_is_gone_at_the_release_is_an_error": (step, "release_claim", _release_that_fails_when_the_claim_is_gone),
    "make_claim_returns_a_second_text": (step, "make_claim", _make_claim_that_returns_a_second_text),
    "the_claim_clock_is_read_once_at_import": (step, "now", lambda: IMPORT_MOMENT),
    "a_night_with_a_report_on_disk_stores_its_history_again": (step.write_report, "report_paths", _report_paths_with_no_report_json),
    "the_report_is_looked_for_outside_the_try": (step, "run", _run_that_looks_for_the_report_outside_the_try),
    "could_not_check_beats_findings": (step, "sources_of", _sources_with(
        lambda r, s: {k: ({"status": "unavailable"} if k in _cannot_keys(r) else v) for k, v in s.items()})),
}


# Plants that a Mapping test catches, not a case: plant name -> the Mapping test that must fail while it is in place.
MAPPING_PLANTS = {
    "a_claim_that_is_gone_at_the_release_is_an_error": "test_a_claim_that_is_gone_at_the_release_is_not_an_error",
    "make_claim_returns_a_second_text": "test_make_claim_returns_the_text_that_is_in_the_file_when_the_clock_moves",
    "the_claim_clock_is_read_once_at_import": "test_the_claim_is_dated_and_aged_by_the_clock_at_the_call",
    "the_report_is_looked_for_outside_the_try": "test_a_report_folder_that_cannot_be_searched_is_an_error_that_continues_and_names_only_the_class",
}


class PlantedDefects(unittest.TestCase):
    def named(self):
        return [(p.stem, cb.load(p)) for p in cb.cases("finding_history_step") if cb.load(p).get("plants")]

    def test_every_planted_defect_is_named_by_a_case_and_every_name_is_a_plant(self):
        named = {plant for _, case in self.named() for plant in case["plants"]} | set(MAPPING_PLANTS)
        self.assertEqual(sorted(named), sorted(PLANTS))

    def test_each_mapping_test_fails_while_the_defect_that_it_names_is_planted(self):
        for plant, test in MAPPING_PLANTS.items():
            target, attribute, replacement = PLANTS[plant]
            with self.subTest(test=test, defect=plant):
                # run() returns a result and prints nothing, so no stream is opened (#88).
                self.assertTrue(Mapping(test).run().wasSuccessful())
                with mock.patch.object(target, attribute, replacement):
                    result = Mapping(test).run()
                self.assertFalse(result.wasSuccessful(), f"the planted defect {plant!r} passed the test {test!r}")

    def test_the_cases_pass_without_a_defect(self):
        for stem, case in self.named():
            with self.subTest(case=stem):
                self.assertEqual(run_case(case), [])

    def test_each_case_fails_while_a_defect_that_it_names_is_planted(self):
        for stem, case in self.named():
            for plant in case["plants"]:
                target, attribute, replacement = PLANTS[plant]
                with self.subTest(case=stem, defect=plant), mock.patch.object(target, attribute, replacement):
                    try:
                        problems = run_case(case)
                    except Exception as e:  # a plant that crashes the step is caught too: a crash is not a pass
                        problems = [repr(e)]
                    self.assertNotEqual(problems, [], f"the planted defect {plant!r} passed the case {stem!r}")


if __name__ == "__main__":
    unittest.main()
