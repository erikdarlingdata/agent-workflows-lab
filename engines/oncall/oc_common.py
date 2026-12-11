"""What the host steps of the on-call flow share (#126, part 4, #131): the config, the answer shape of R1, the Lite client of
the runner and the one text for a call that failed.

The four steps are oncall_claim.py, oncall_window.py, oncall_submit.py and oncall_write_report.py. Each one reads one JSON
object on standard input and writes one on standard output, as the steps of engines/morning-check do, and the exit code is 0
when `continue` is true and 1 otherwise.
"""
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "morning-check"))
sys.path.insert(0, str(HERE.parent / "step-runner" / "agents"))
import mc_common as mc  # noqa: E402
import claude_cli  # noqa: E402
from read_collection_log import without_token  # noqa: E402

# The ids that Lite makes for a request are GUIDs. The id is part of a file name in oncall_write_report, so nothing else is read.
REQUEST_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# Lite's own rule for an agent_id (the incident night of lite-replay applies it too).
AGENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")

# The folder of the local copy of each report: reports/oncall under the root of the repository, listed in .gitignore (R10). A test
# points it elsewhere through tests/with_report_dir.py, so no test leaves files in the repository.
REPORT_DIR = HERE.parent.parent / "reports" / "oncall"


def local_paths(request_id, claim_id=None, folder=None):
    """The two local files of a report, {"md": path, "json": path}. With no claim_id they are the final files, which hold the
    report that Lite holds for the request. With a claim_id they are the temporary files of the run that holds that claim:
    oncall_write_report writes them, and oncall_submit moves them to the final names only when Lite answers `reported`, so a run
    that did not submit never changes the final files. Both ids are GUIDs (checked by the callers), so a name is never a path."""
    folder = Path(folder) if folder else REPORT_DIR
    suffix = "" if claim_id is None else f".{claim_id}"
    tmp = "" if claim_id is None else ".tmp"
    return {kind: folder / f"{request_id}{suffix}.{kind}{tmp}" for kind in ("md", "json")}


CLAIM_TOOL = "claim_investigation_request"
SUBMIT_TOOL = "submit_investigation_report"
SCHEDULES_TOOL = "get_collector_schedules"

# The one place that names the ends of the flow. It gives the same end as ledger_step.pick_run_status for the same stop
# (engines/morning-check/ledger_step.py, #155; test_ledger_end_is_the_choice_of_the_ledger_step). R5 of #126 gives three ends:
# `succeeded` is only submitted and already_submitted. `incomplete` is a stop with status ok or empty after the claim and before
# the submit (already_succeeded, and submit_in_progress, where another run holds the submit). `failed` is every other stop: a
# status of error, unavailable or precondition (rule 6 of #148, M3 of the ruling on PR 160), and any word that is not listed here.
# Of the four incomplete words only submit_in_progress reaches finish_run in the flow today: no_request and claim_refused stop before
# the run row starts, and already_succeeded ends the flow with no finish_run because that run already ended. They stay listed so this
# table is the same as ledger_step.INCOMPLETE_OUTCOMES, which takes a list of outcomes of any caller (#123, C19.1).
CLEAN_OUTCOMES = ("submitted", "already_submitted")
INCOMPLETE_OUTCOMES = ("no_request", "claim_refused", "already_succeeded", "submit_in_progress")


def ledger_end(status, outcome):
    """The ledger end of a run that a step stopped, from the status and outcome of that step. The run row starts only after the
    claim answers claimed (#131), so an engine never ends a run for a stop before the claim: that makes no ledger call."""
    if status not in ("ok", "empty"):
        return "failed"
    if outcome in CLEAN_OUTCOMES:
        return "succeeded"
    return "incomplete" if outcome in INCOMPLETE_OUTCOMES else "failed"


def load_config(path=None):
    return json.loads(Path(path or HERE / "config.json").read_text(encoding="utf-8"))


def result(status, cont, outcome=None, lite_status=None, reasons=None, **fields):
    """The answer of a step. status is one of the runner's six words, lite_status is the word that Lite answered (null when
    there is none to name), outcome says why a run stops and is null when it goes on (#126, R1)."""
    return {"status": status, "lite_status": lite_status, "continue": cont, "outcome": outcome, **fields,
            "reasons": list(reasons or [])}


def bad_input(reason):
    return result("precondition", False, "bad_input", reasons=[reason])


def check_fields(doc, required, optional=()):
    """None when the input has every required field and no unknown one, else the reason."""
    missing = [f for f in required if f not in doc]
    unknown = [f for f in doc if f not in required and f not in optional]
    if missing:
        return "the input has no " + ", ".join(missing)
    if unknown:
        return "the input has a field that this step does not read: " + ", ".join(sorted(str(u)[:40] for u in unknown))
    return None


def failed_text(e, token):
    """The text of a call that failed, with the token hidden, the escapes written and a cut at 200, as read_collection_log
    writes it (#378, #425)."""
    if isinstance(e, claude_cli.LiteCallError):
        text = mc.shown(mc.hidden_outside_escapes(e, token))
    else:
        text = mc.shown(e, token=token)
    return mc.cut_whole_escapes(text, 200)


def client(get_token=None, lite_config=None):
    """(call, list_tools, token) for Lite, from the runner's config and token command, with the time that the runner gave the
    step as the deadline of every call. Raises RuntimeError or ValueError when the token cannot be read or the limit is not a
    number. The messages of these never hold the token."""
    started = time.monotonic()
    lite = lite_config or claude_cli.load_config()
    token = (get_token or claude_cli.read_token)(lite)
    deadline = claude_cli.step_deadline(started)

    def call(name, arguments):
        return claude_cli.call_lite_tool(lite["lite_mcp_url"], token, name, arguments, deadline=deadline)

    def list_tools():
        return claude_cli.list_lite_tools(lite["lite_mcp_url"], token, deadline=deadline)

    return call, list_tools, token


def setup_text(e):
    return mc.cut_whole_escapes(mc.shown(e), 200)


def lite_word(answer, token):
    """Lite's status word of an answer as text that is safe to show, or None when the answer has none or it is not text."""
    word = answer.get("status")
    if not isinstance(word, str) or not word:
        return None
    return mc.cut_whole_escapes(mc.shown(word, token=token), 40)


def ask(name, arguments, call, list_tools, token):
    """Calls one tool of Lite after tools/list has shown that it is served. Returns ("answer", dict), ("not_served", None) or
    ("failed", reason). A tool that Lite does not serve is not called: Lite answers an unserved write tool as unknown, which
    reads like a typo, and the list says which of the two it is."""
    try:
        names = list_tools()
    except Exception as e:  # a list that failed is a failed call, with the token hidden
        return "failed", f"tools/list failed: {e.__class__.__name__}: {failed_text(e, token)}"
    if name not in names:
        return "not_served", None
    try:
        return "answer", call(name, arguments)
    except Exception as e:
        return "failed", f"the call of {name} failed: {e.__class__.__name__}: {failed_text(e, token)}"


def main(run):
    """The command line of a step: `run(doc, config)` is called with the config.json of this folder."""
    return mc.main(lambda doc, _config: run(doc, load_config()))
