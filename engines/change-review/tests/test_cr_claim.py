"""Test of cr_claim.py: the claim of one change set in the run ledger (#147 CR3 and CR4, #191).

    python -B engines/change-review/tests/test_cr_claim.py

The ledger is the fake sqlcmd of engines/morning-check/tests (fake_sqlcmd.py), first on the PATH, so the T-SQL is the one that
ledger_step builds and the claims are kept between calls. Each case is a function that returns the list of what is wrong. A behaviour
test asserts the list is empty, and a plant test patches one rule and asserts the case of that rule is not.
"""
import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import crcase as cc

import cr_claim  # noqa: E402
import cr_ledger  # noqa: E402
import ledger_step  # noqa: E402

FAKE = cc.ROOT / "engines" / "morning-check" / "tests" / "fake_sqlcmd.py"
SETTINGS = {"ledger_server": "test-server", "ledger_database": "AgentWorkflowsLab", "ledger_sqlcmd": None}
RUN = "n8n:claim-test"
EFFECT = "change-review:" + cc.KEY
DOC = {"server": cc.SERVER, "change_key": cc.KEY, "ledger_run_key": RUN}


@contextlib.contextmanager
def fake_ledger(fail=None):
    """The fake sqlcmd first on the PATH, and a note folder. Yields (ledger folder, note folder)."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "ledger"
        folder.mkdir()
        if os.name == "nt":
            (folder / "sqlcmd.cmd").write_text(f'@"{sys.executable}" "{FAKE}" %*\r\n')
        else:
            (folder / "sqlcmd").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
            (folder / "sqlcmd").chmod((folder / "sqlcmd").stat().st_mode | stat.S_IXUSR)
        env = {"PATH": str(folder) + os.pathsep + os.environ["PATH"], "FAKE_SQLCMD_DIR": str(folder),
               "FAKE_SQLCMD_FAIL": json.dumps(fail or {})}
        notes = Path(tmp) / "notes"
        with mock.patch.dict(os.environ, env):
            os.environ.pop("SQLCMDPASSWORD", None)
            yield folder, notes


def calls(folder):
    path = folder / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def procedures(folder):
    return [c["procedure"] for c in calls(folder)]


def claims(folder):
    path = folder / "state.json"
    return json.loads(path.read_text())["claims"] if path.exists() else {}


def put_note(notes, key=cc.KEY):
    final = notes / cc.SERVER
    final.mkdir(parents=True, exist_ok=True)
    (final / f"{key}.md").write_text("# note\n")
    (final / f"{key}.json").write_text("{}\n")


def claim(notes, doc=None):
    return cr_claim.run(DOC if doc is None else doc, cc.CONFIG, note_dir=notes, settings=SETTINGS)


def finish(out):
    """The finish_step of the first writer, through the fake."""
    return ledger_step.effect_call({"effect_key": EFFECT, "attempt": out["attempts"], "step_status": "finished"}, "finish_step", RUN, SETTINGS)


def is_exactly(label, got, want):
    return [] if got == want else [f"{label}: {got!r}, wanted {want!r}"]


def case_go_with_no_note():
    """CR3: begin_step for change-review:<change_key>, stale after 1800, take over 1, and the answer carries decision and attempts."""
    with fake_ledger() as (folder, notes):
        out = claim(notes)
        problems = is_exactly("answer", (out["status"], out["continue"], out["outcome"], out["decision"], out["attempts"]),
                              ("ok", True, None, "go", 1))
        problems += is_exactly("calls", procedures(folder), ["begin_step"])
        tsql = calls(folder)[0]["tsql"]
        for text in (f"@effect_key = N'{EFFECT}'", "@stale_after_seconds = 1800", "@take_over_stale = 1", "@step_name = N'change-review-note'"):
            problems += [] if text in tsql else [f"the T-SQL has no {text}: {tsql}"]
        return problems + is_exactly("effect key", out["effect_key"], EFFECT)


def case_a_note_that_is_there_finishes_the_claim_and_is_already_noted():
    """CR4: the .json is there, begin_step gives go, so the step finishes the claim at once and the set ends already_noted."""
    with fake_ledger() as (folder, notes):
        put_note(notes)
        out = claim(notes)
        problems = is_exactly("answer", (out["status"], out["continue"], out["outcome"], out["decision"]), ("ok", False, "already_noted", "go"))
        problems += is_exactly("calls", procedures(folder), ["begin_step", "finish_step"])
        return problems + is_exactly("the claim", [(c["status"], c["attempts"]) for c in claims(folder).values()], [("finished", 1)])


def case_a_note_beside_a_finished_claim_is_already_noted_with_nothing_to_finish():
    with fake_ledger() as (folder, notes):
        finish(claim(notes))
        put_note(notes)
        out = claim(notes)
        problems = is_exactly("answer", (out["status"], out["continue"], out["outcome"], out["decision"]),
                              ("ok", False, "already_noted", "already_done"))
        return problems + is_exactly("calls", procedures(folder), ["begin_step", "finish_step", "begin_step"])


def case_a_lone_md_or_a_lone_json_is_not_a_note_so_the_claim_goes_on_to_write_the_pair_again():
    """C51.2 of #123 (L7 of the review of PR 195): a call that stopped between the two moves leaves one file. One file is no note, so the
    claim answers go (a model call and the note step follow, which write the pair again) and finishes nothing."""
    problems = []
    for kept in ("md", "json"):
        with fake_ledger() as (folder, notes):
            put_note(notes)
            (notes / cc.SERVER / f"{cc.KEY}.{'json' if kept == 'md' else 'md'}").unlink()
            out = claim(notes)
            problems += is_exactly(f"answer, only the .{kept}", (out["status"], out["continue"], out["outcome"], out["decision"]),
                                   ("ok", True, None, "go"))
            problems += is_exactly(f"calls, only the .{kept}", procedures(folder), ["begin_step"])
    return problems


def case_a_second_begin_from_the_same_run_is_held():
    """The ledger answers in_progress to a second begin_step of the same run and key, so the claim step answers held, the attempt stays
    1, and with no note there is nothing to finish."""
    with fake_ledger() as (folder, notes):
        claim(notes)
        out = claim(notes)
        problems = is_exactly("answer", (out["status"], out["continue"], out["outcome"], out["decision"], out["attempts"]),
                              ("ok", False, "held", "in_progress", 1))
        return problems + is_exactly("calls", procedures(folder), ["begin_step", "begin_step"])


def case_a_note_beside_a_claim_that_another_call_holds_is_held_and_not_finished():
    """C51.2 of #123: a note that is there turns only `go` and `already_done` into already_noted. A claim that another call holds
    (in_progress) is not this step's to finish, so it stays held and no finish_step is sent."""
    with fake_ledger() as (folder, notes):
        claim(notes)
        put_note(notes)
        out = claim(notes)
        problems = is_exactly("answer", (out["status"], out["continue"], out["outcome"], out["decision"], out["attempts"]),
                              ("ok", False, "held", "in_progress", 1))
        problems += is_exactly("calls", procedures(folder), ["begin_step", "begin_step"])
        return problems + is_exactly("the claim", [c["status"] for c in claims(folder).values()], ["started"])


def case_a_finished_claim_with_no_note_here_is_already_reviewed():
    with fake_ledger() as (folder, notes):
        finish(claim(notes))
        out = claim(notes)
        return is_exactly("answer", (out["status"], out["continue"], out["outcome"], out["decision"]),
                          ("ok", False, "already_reviewed", "already_done"))


def case_a_ledger_that_does_not_answer_is_ledger_failed_and_no_note_is_trusted():
    problems = []
    for mode in ("error", "garbage", "decision:stale"):
        with fake_ledger({"begin_step": mode}) as (folder, notes):
            put_note(notes)  # a note that is there does not turn a ledger that failed into already_noted
            out = claim(notes)
            problems += is_exactly(f"begin_step {mode}", (out["status"], out["continue"], out["outcome"]), ("error", False, "ledger_failed"))
            problems += is_exactly(f"calls {mode}", procedures(folder), ["begin_step"])
    return problems


def case_a_finish_step_that_is_refused_after_a_note_is_ledger_failed():
    with fake_ledger({"finish_step": "error"}) as (folder, notes):
        put_note(notes)
        out = claim(notes)
        problems = is_exactly("answer", (out["status"], out["continue"], out["outcome"]), ("error", False, "ledger_failed"))
        return problems + is_exactly("the claim stays started", [c["status"] for c in claims(folder).values()], ["started"])


def case_a_bad_input_sends_nothing():
    problems = []
    with fake_ledger() as (folder, notes):
        for label, doc in (("no key", {"server": cc.SERVER, "ledger_run_key": RUN}), ("bad key", {**DOC, "change_key": "xyz"}),
                           ("no run key", {"server": cc.SERVER, "change_key": cc.KEY}), ("run key with a quote", {**DOC, "ledger_run_key": "a'b"}),
                           ("blank server", {**DOC, "server": " "}), ("extra field", {**DOC, "attempts": 1})):
            out = claim(notes, doc)
            problems += is_exactly(label, (out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        return problems + is_exactly("calls", procedures(folder), [])


def case_the_step_runs_as_a_command():
    """The command that steps.json names: one JSON object on standard input, one on standard output, the runner config for the
    ledger settings, and the exit code of mc_common.main (0 for continue true)."""
    with fake_ledger() as (folder, notes):
        config = Path(folder) / "runner.json"
        config.write_text(json.dumps(SETTINGS))
        env = {**os.environ, "STEP_RUNNER_CONFIG": str(config)}
        done = subprocess.run([sys.executable, str(cc.CR / "cr_claim.py")], input=json.dumps(DOC).encode(), capture_output=True,
                              env=env, timeout=60)
        out = json.loads(done.stdout.decode())
        return is_exactly("answer", (done.returncode, out["status"], out["continue"], out["decision"], out["attempts"]), (0, "ok", True, "go", 1))


CASES = [value for name, value in sorted(globals().items()) if name.startswith("case_")]


def claim_without_a_note_check():
    """A plant: the claim never looks for the note."""
    real = cr_claim.cr.note_paths
    return mock.patch.object(cr_claim.cr, "note_paths",
                             lambda server, key, folder=None: real(server, key, Path(tempfile.gettempdir()) / "no-notes-here"))


def held_goes_on():
    """A plant: in_progress is read as go."""
    real = cr_ledger.begin_decision
    return mock.patch.object(cr_ledger, "begin_decision",
                             lambda a: ("ok", True, None) if (a or {}).get("decision") == "in_progress" else real(a))


def finish_never_sent():
    """A plant: a note that is there is reported as noted but its claim is not finished."""
    real = ledger_step.effect_call

    def effect_call(doc, call, run_key, settings):
        return {"status": "ok", "continue": True} if call == "finish_step" else real(doc, call, run_key, settings)
    return mock.patch.object(cr_claim.ledger_step, "effect_call", effect_call)


def in_progress_read_as_go():
    """A plant: a held claim is read as go, so a note that is there finishes the claim of another call."""
    real = ledger_step.effect_call

    def effect_call(doc, call, run_key, settings):
        answer = real(doc, call, run_key, settings)
        return {**answer, "decision": "go"} if answer.get("decision") == "in_progress" else answer
    return mock.patch.object(cr_claim.ledger_step, "effect_call", effect_call)


def claim_reads_the_json_alone():
    """A plant: the claim looks for the .json only, as before C51.2."""
    real = cr_claim.cr.note_paths

    def note_paths(server, key, folder=None):
        paths = real(server, key, folder)
        return {**paths, "md": paths["json"]}
    return mock.patch.object(cr_claim.cr, "note_paths", note_paths)


PLANTS = {
    "claim_reads_the_json_alone": (claim_reads_the_json_alone, case_a_lone_md_or_a_lone_json_is_not_a_note_so_the_claim_goes_on_to_write_the_pair_again),
    "in_progress_read_as_go": (in_progress_read_as_go, case_a_note_beside_a_claim_that_another_call_holds_is_held_and_not_finished),
    "claim_without_a_note_check": (claim_without_a_note_check, case_a_note_that_is_there_finishes_the_claim_and_is_already_noted),
    "held_goes_on": (held_goes_on, case_a_second_begin_from_the_same_run_is_held),
    "finish_never_sent": (finish_never_sent, case_a_note_that_is_there_finishes_the_claim_and_is_already_noted),
}


class TheClaim(unittest.TestCase):
    def test_each_case(self):
        for case in CASES:
            with self.subTest(case=case.__name__):
                self.assertEqual(case(), [])


class Plants(unittest.TestCase):
    def test_each_plant_is_caught_by_its_case(self):
        for name, (plant, case) in PLANTS.items():
            with self.subTest(plant=name, case=case.__name__), plant():
                self.assertNotEqual(case(), [])


if __name__ == "__main__":
    unittest.main()
