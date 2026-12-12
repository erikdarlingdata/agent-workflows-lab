"""What the host steps of the change review share (#147 section 2, #191): the config, the answer shape of R1, the Lite client of the
runner, the folders of the files and the one text for a call that failed.

The steps are cr_run_window.py, cr_read_changes.py, cr_read_samples.py, cr_significance.py, cr_write_note.py and
cr_write_run_report.py. Each one reads one JSON object on standard input and writes one on standard output, as the steps of
engines/morning-check and engines/oncall do, and the exit code is 0 when `continue` is true and 1 otherwise. The ledger decisions of
the flow are in cr_ledger.py.
"""
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE.parent / "morning-check"))
sys.path.insert(0, str(HERE.parent / "step-runner" / "agents"))
import mc_common as mc  # noqa: E402
import claude_cli  # noqa: E402
from read_collection_log import without_token  # noqa: E402
import ledger_step  # noqa: E402

# The folders of the files, under the root of the repository and listed in .gitignore (R10). A test points them elsewhere, so no
# test leaves a file in the repository.
NOTE_DIR = ROOT / "reports" / "change-review"
RUN_REPORT_DIR = ROOT / "reports" / "change-review-runs"

CHANGE_KEY = re.compile(r"[0-9a-f]{64}")
DEVICE_NAME = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)  # the names Windows reserves, whatever follows a dot
# The most characters of a folder name. A path on Windows holds 260 characters, and the file under the folder is the 64 character key, an
# extension and the temporary suffix of cr_write_note (about 90 in all), so a folder much over 100 characters is refused by the write that
# comes after the model call, every hour. A name that makes a longer folder is cut and ends in the hash of the whole name.
MAX_FOLDER = 100
HASH_CHARS = 16
RUN_KEY = re.compile(r"[A-Za-z0-9._:-]{1,80}")


def load_config(path=None):
    return json.loads(Path(path or HERE / "config.json").read_text(encoding="utf-8"))


def result(status, cont, outcome=None, lite_status=None, reasons=None, **fields):
    """The answer of a step. status is one of the runner's six words, lite_status is the word that Lite answered (null when there
    is none to name), outcome says why a run stops and is null when it goes on (#147 section 2)."""
    return {"status": status, "lite_status": lite_status, "continue": cont, "outcome": outcome, **fields,
            "reasons": list(reasons or [])}


def bad_input(reason, outcome="bad_input"):
    return result("precondition", False, outcome, reasons=[reason])


def went_on(answer):
    """True when the whole answer of a step (the runner's, with exit_code and output) went on: exit code 0, an output object with
    a status word and continue the boolean true. It is the rule by which an engine's file flow reads a step (LangGraph's goes_on),
    so cr_plan and cr_write_run_report read the records of a loop as the flow did. A missing answer (a step that did not run) did
    not go on."""
    if not isinstance(answer, dict):
        return False
    output, code = answer.get("output"), answer.get("exit_code")
    return (isinstance(code, int) and not isinstance(code, bool) and code == 0 and isinstance(output, dict)
            and output.get("status") in ledger_step.STATUS_WORDS and output.get("continue") is True)


def output_of(answer):
    """The output object of a step's whole answer, or {} when there is none."""
    output = answer.get("output") if isinstance(answer, dict) else None
    return output if isinstance(output, dict) else {}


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
    """The text of a call that failed, with the token hidden, the escapes written and a cut at 200, as read_collection_log writes it
    (#378, #425)."""
    if isinstance(e, claude_cli.LiteCallError):
        text = mc.shown(mc.hidden_outside_escapes(e, token))
    else:
        text = mc.shown(e, token=token)
    return mc.cut_whole_escapes(text, 200)


def setup_text(e):
    return mc.cut_whole_escapes(mc.shown(e), 200)


def client(get_token=None, lite_config=None):
    """(call, token) for Lite, from the runner's config and token command, with the time that the runner gave the step as the
    deadline of every call. Raises RuntimeError or ValueError when the token cannot be read or the limit is not a number. The
    messages of these never hold the token."""
    started = time.monotonic()
    lite = lite_config or claude_cli.load_config()
    token = (get_token or claude_cli.read_token)(lite)
    deadline = claude_cli.step_deadline(started)

    def call(name, arguments):
        return claude_cli.call_lite_tool(lite["lite_mcp_url"], token, name, arguments, deadline=deadline)

    return call, token


def read_tool(name, arguments, call, token):
    """One read of Lite. Returns (answer, None) for an answer that is a JSON object, with the token hidden in it, or
    (envelope, reason) for a call that failed or an answer that is not an object: the envelope is {status: error, message}, which
    change-candidates, change-samples and lite_to_gate read as a read error and never as data."""
    try:
        answer = call(name, arguments)
    except Exception as e:  # a read that failed is a read error for the next step, never a stop of this one
        text = f"{name} failed: {e.__class__.__name__}: {failed_text(e, token)}"
        return {"status": "error", "message": text}, text
    if not isinstance(answer, dict):
        text = f"{name} did not answer with a JSON object"
        return {"status": "error", "message": text}, text
    return without_token(answer, token), None


def folder_of(server):
    """The folder name of a server under the note folder: the name with every character that is not a letter, digit, dot, dash or
    underscore written as %XX. Raises ValueError for a name that is not text, is blank, or is only dots (a path part). Two more names
    would not be folders of their own on Windows (C32.1 of #123): a name that ends in a dot (Windows drops the dot, so `srv.` would
    share the folder of `srv`) gets its last dot written as %2E, and a device name (con, prn, aux, nul, com1 to com9, lpt1 to lpt9,
    with any extension) gets its first character written as %XX, so the folder is a name and not the device. A folder of more than
    MAX_FOLDER characters is cut at an escape boundary and ends in "~" and the first 16 hex digits of the SHA-256 of the whole name
    (UTF-8): "~" is always written as %7E, so no other name makes that folder, and two long names with one start stay apart."""
    if not isinstance(server, str) or not server.strip():
        raise ValueError("server must be a server name")
    if not server.strip("."):
        raise ValueError("server must not be only dots")
    folder = quote(server, safe="").replace("~", "%7E")  # quote keeps "~", and the docstring says every such character is %XX (302-L2)
    if folder.endswith("."):
        folder = folder[:-1] + "%2E"
    if DEVICE_NAME.fullmatch(folder.split(".")[0]):
        folder = f"%{ord(folder[0]):02X}" + folder[1:]
    if len(folder) > MAX_FOLDER:
        start = folder[:MAX_FOLDER - HASH_CHARS - 1]
        if start.endswith("%"):
            start = start[:-1]
        elif start[-2:-1] == "%":
            start = start[:-2]
        folder = f"{start}~{hashlib.sha256(server.encode('utf-8')).hexdigest()[:HASH_CHARS]}"
    return folder


def note_paths(server, change_key, folder=None):
    """The final files of a note, {"md": path, "json": path}: <folder>/<server>/<change_key>.md and .json."""
    if not isinstance(change_key, str) or not CHANGE_KEY.fullmatch(change_key):
        raise ValueError("change_key must be 64 lower-case hex digits")
    base = Path(folder) if folder else NOTE_DIR
    return {kind: base / folder_of(server) / f"{change_key}.{kind}" for kind in ("md", "json")}


def main(run):
    """The command line of a step: `run(doc, config)` is called with the config.json of this folder."""
    return mc.main(lambda doc, _config: run(doc, load_config()))
