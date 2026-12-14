"""The trimmed loops of workflows/morning-check.json on a recorded night, through interpreter.py (#276):
`python engines/langgraph/tests/test_trimmed_night.py`.

It runs lab-night-1 of engines/lite-replay on the harness of test_offline.py (the runner, the replay server, the real steps and
the stand-ins), four times, and prints one FLAG line for each point. It exits 1 if one fails:
- trimmed-night-bodies: a copy of the workflow file in which history and write get `servers` as {"path": "servers", "keep":
  ["srv", "gate"]} and variants_input, approvals, history and write get `investigations` as {"path": "investigations", "drop":
  [...tool_data and the check input...]} runs to its write, and in the bodies of those four steps no record of `investigations`
  holds tool_data or number_check_input and each record of `servers` in history and write holds only srv and gate (the whole
  file's records hold both and more);
- trimmed-night-build-size: build's body on the night is under BUILD_MAX bytes with the shipped file, and over it with the file
  as it was before the trim (whole records and the `logs` input);
- trimmed-night-sizes: each of the four bodies of the copy is smaller than the file's own, and history and write (which hold
  `servers`) are under a quarter of it;
- trimmed-night-to-gate-own: each of the 5 lite-to-gate bodies of the shipped file holds exactly the 4 log records whose
  row.server is that body's server, and is under a third of the bytes of that server's body on whole_copy (the same file without
  the `where`, which gives each call all 20 records).
The shipped file has these trimmed forms itself (#276), so the run "of the whole file" is on whole_copy: the shipped file with the
trimmed forms put back to the plain loop ids. test_trimmed_equivalence.py runs both files' steps and compares the answers.
There is no run with a --max-body-bytes between the two write bodies: on this night the bodies of the build and of lite-to-gate
(whole `logs` and `servers`, which the trimmed form does not reach) are larger than the whole write, so any limit under the whole
write stops the run before `investigations` and the night shows nothing. The limit itself is checked in test_interpreter.py
(interp-trimmed-loop-limit) on a small file. The sizes are the UTF-8 bytes of json.dumps(body), the measure of interpreter.py.
"""

import json
import os
import subprocess
import shutil
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_offline as off  # noqa: E402

ROOT = off.ROOT
sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
import lite_replay  # noqa: E402

VARIANTS, APPROVALS = "morning-check-variants-input", "morning-check-build-approvals"
HISTORY, WRITE = "morning-check-finding-history", "morning-check-write-report-with-ledger"
FOUR = (VARIANTS, APPROVALS, HISTORY, WRITE)
BUILD = "morning-check-build-findings"
TO_GATE = "morning-check-lite-to-gate"
NIGHT_SERVERS, NIGHT_COLLECTORS = 5, 4  # lab-night-1: five servers, and four collectors that each one reads
BUILD_MAX = 20000  # bytes: build's body on lab-night-1 is under 17 thousand with the shipped file, 239 thousand without its trims (#276)
SERVERS_TRIM = {"path": "servers", "keep": ["srv", "gate"]}
INVESTIGATIONS_TRIM = {"path": "investigations",
                       "drop": ["investigation.output.tool_data", "check_input.output.number_check_input", "f.data",
                                "f.investigate"]}
STEP_IDS = {"variants_input": ("investigations",), "approvals": ("investigations",),
            "history": ("servers", "investigations"), "write": ("servers", "investigations")}


def trimmed_copy(path):
    """The shipped workflow file with the trimmed forms of the brief of #276 in `in` of the four steps."""
    doc = json.loads(off.WORKFLOW.read_text(encoding="utf-8"))
    for section in ("parts", "report"):
        for entry in doc[section]:
            for key in STEP_IDS.get(entry["id"], ()):
                entry["in"][key] = INVESTIGATIONS_TRIM if key == "investigations" else SERVERS_TRIM
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def whole_copy(path):
    """The shipped workflow file with every trimmed form put back to its plain loop id, and `logs` in build's input again: the file as
    it was before the trim of #276, the one whose steps get whole records. The shipped file has the trimmed forms itself since the
    trim of #276 (trimmed_copy below then writes what is already there), so this is the comparison file of the four steps."""
    doc = json.loads(off.WORKFLOW.read_text(encoding="utf-8"))
    for section in ("parts", "report"):
        # the entries of a loop's do list too: lite-to-gate's `logs` has a `where` (#276) and sits in the servers loop
        for entry in [e for top in doc[section] for e in (top, *top.get("do", ()))]:
            given = entry.get("in")
            if not isinstance(given, dict):
                continue
            for key, value in list(given.items()):
                if isinstance(value, dict) and "path" in value:
                    given[key] = value["path"]
            if entry["id"] == "build":
                given["logs"] = "logs"
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def size(body):
    """The bytes that the runner calls post and that max_body_bytes counts: compact UTF-8 JSON, as n8n posts it (E3)."""
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def night(workflow, max_body_bytes=None):
    """One run of lab-night-1 under `workflow`: (exit code, the recorded calls, the stderr tail)."""
    server = lite_replay.make_server(lite_replay.Replay("lab-night-1"), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    lite_url = f"http://127.0.0.1:{server.server_address[1]}/"
    d = Path(tempfile.mkdtemp(prefix="lg-trim-"))
    passed = False
    repo = off.copy_runner_root(d)
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    night_real = off.REAL + off.NIGHT_NEW
    steps = [{"name": s["name"], "timeout_seconds": s["timeout_seconds"],
              "command": ([sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
                          if s["name"] in night_real else [sys.executable, str(HERE / "stub_step.py"), s["name"]])}
             for s in real]
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    config = json.loads((repo / "engines" / "step-runner" / "config.json").read_text(encoding="utf-8"))
    config.update({"lite_mcp_url": lite_url, "lite_token_command": [sys.executable, "-c", f"print('{off.NIGHT_TOKEN}')"],
                   "claude_command": [sys.executable, str(ROOT / "engines" / "lite-replay" / "replay_claude.py")],
                   "model": "replay"})
    (d / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (d / "home" / ".step-runner").mkdir(parents=True)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(json.dumps(
        {**off.SETTINGS, "copy_of": "StackOverflow2013", "result_dir": str(d / "home" / "fix-results")}), encoding="utf-8")
    (d / "request.json").write_text(json.dumps({"window_end": off.NIGHT_END}), encoding="utf-8")
    port = off.free_port()
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key"), "--config", str(d / "config.json")],
                                  cwd=repo, env=off.home_env(d / "home", STUB_DIR=str(d), LITE_REPLAY_NIGHT="lab-night-1"),
                                  stdout=subprocess.DEVNULL, stderr=log)
    try:
        if not off.wait_health(port, d):
            return None, [], "the runner did not answer /health"
        cli = [sys.executable, str(off.ENGINE / "interpreter.py"), "--workflow", str(workflow)]
        if max_body_bytes is not None:
            cli += ["--max-body-bytes", str(max_body_bytes)]
        p = subprocess.run([*cli, "run", "--thread", "labnight", "--checkpoints", str(d / "checkpoints.sqlite"),
                            "--runner", f"http://127.0.0.1:{port}", "--key-file", str(d / "key"),
                            "--steps", str(d / "steps.json"), "--lite-url", lite_url, "--request", str(d / "request.json")],
                           cwd=ROOT, capture_output=True, text=True, timeout=900,
                           env={**os.environ, "LITE_MCP_TOKEN": off.NIGHT_TOKEN})
        passed = p.returncode == 0
        return p.returncode, off.calls(d), p.stderr[-300:]
    finally:
        runner.terminate()
        runner.wait(timeout=15)
        server.shutdown()
        server.server_close()
        if passed:
            shutil.rmtree(d, ignore_errors=True)
        else:
            print(f"FLAG kept the folder of the failed night: {d}", file=sys.stderr)


def bodies(cs, name):
    return [c["body"] or {} for c in cs if c["step"] == name]


def sizes(cs):
    return {name: [size(b) for b in bodies(cs, name)] for name in FOUR}


def finish_stop(cs):
    """The stop that finish_run was sent, or None."""
    sent = [c["body"] or {} for c in cs if c["step"] == off.LEDGER and (c["body"] or {}).get("call") == "finish_run"]
    return sent[0].get("stop") if sent else None


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}"[:1500], flush=True)
    return ok


DROPPED = ("tool_data", "number_check_input")


def paths_with(value, words, at=""):
    """The dotted key paths in `value` whose last key is one of `words`, for the failure line."""
    found = []
    if isinstance(value, dict):
        for k, v in value.items():
            found += ([f"{at}.{k}".lstrip(".")] if k in words else []) + paths_with(v, words, f"{at}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found += paths_with(v, words, f"{at}[{i}]")
    return found


def records_ok(body, key, allowed):
    """The records of `key` in a body: a list that is not empty and whose records hold only the names of `allowed`."""
    records = body.get(key)
    return isinstance(records, list) and bool(records) and all(isinstance(r, dict) and set(r) <= allowed for r in records)


def main():
    scratch = lab_folder("lg-trim-wf-")
    trimmed = trimmed_copy(scratch / "morning-check-trimmed.json")
    rc_t, cs_t, err_t = night(trimmed)
    rc_w, cs_w, err_w = night(whole_copy(scratch / "morning-check-whole.json"))
    st, sw = sizes(cs_t), sizes(cs_w)
    one = all(len(st[n]) == 1 and len(sw[n]) == 1 for n in FOUR)
    stop_t, stop_w = finish_stop(cs_t), finish_stop(cs_w)
    ran = rc_t == 0 and rc_w == 0 and one and (stop_t or {}).get("outcome") != "body_too_large"
    ok = flag("trimmed-night-ran", ran, f"exit {rc_t} and {rc_w}, calls of the four {st} and {sw}, stops {stop_t} and {stop_w}, "
                                         f"err {err_t!r} {err_w!r}")
    if not ran:
        return 1
    body_t = {n: bodies(cs_t, n)[0] for n in FOUR}
    body_w = {n: bodies(cs_w, n)[0] for n in FOUR}
    # no record of `investigations` holds tool_data or number_check_input, in any of the four bodies (and the whole file's does)
    # as key names: a text of a record may say the words
    no_tool_data = all(isinstance(body_t[n].get("investigations"), list) and body_t[n]["investigations"]
                       and not paths_with(body_t[n]["investigations"], DROPPED) for n in FOUR)
    whole_has = all(paths_with(body_w[n].get("investigations"), DROPPED) for n in FOUR)
    ok &= flag("trimmed-night-investigations", no_tool_data and whole_has,
               f"trimmed bodies free of tool_data and number_check_input {no_tool_data}, whole bodies hold tool_data {whole_has}"
               f"{'' if no_tool_data else ' left: ' + str({n: paths_with(body_t[n].get('investigations'), DROPPED) for n in FOUR})}")
    # history and write: each record of `servers` holds only srv and gate; the whole file's records hold more
    kept = all(records_ok(body_t[n], "servers", {"srv", "gate"}) for n in (HISTORY, WRITE))
    whole_more = all(not records_ok(body_w[n], "servers", {"srv", "gate"}) for n in (HISTORY, WRITE))
    ok &= flag("trimmed-night-servers", kept and whole_more,
               f"servers records of history and write hold only srv and gate {kept}, the whole file's hold more {whole_more}")
    # the sizes: each trimmed body is under the whole one, and history and write (which hold `servers`) by a wide margin
    smaller = all(st[n][0] < sw[n][0] for n in FOUR) and all(st[n][0] * 4 < sw[n][0] for n in (HISTORY, WRITE))
    ok &= flag("trimmed-night-sizes", smaller, f"bytes trimmed {st} whole {sw}")
    # the build's body (the shipped file gives it only the part of each server record that it reads, and no `logs` input): on this
    # night it is a little under 17 thousand bytes, and the file as it was before gave it the whole records and the logs, 239 thousand
    build_t, build_w = [size(b) for b in bodies(cs_t, BUILD)], [size(b) for b in bodies(cs_w, BUILD)]
    ok &= flag("trimmed-night-build-size", len(build_t) == 1 and len(build_w) == 1 and build_t[0] < BUILD_MAX < build_w[0],
               f"build body bytes {build_t} under {BUILD_MAX}, the file before the trim {build_w}")
    # lite-to-gate (#276): each server's call gets only the records of its own server. The shipped file has the `where`, so cs_t
    # runs it, and whole_copy (the same file without it) gives every call all the records.
    gate_t, gate_w = bodies(cs_t, TO_GATE), bodies(cs_w, TO_GATE)
    servers_t = [b.get("server") for b in gate_t]
    own = (len(gate_t) == len(gate_w) == NIGHT_SERVERS and len(set(servers_t)) == NIGHT_SERVERS and None not in servers_t
           and all(isinstance(b.get("logs"), list) and len(b["logs"]) == NIGHT_COLLECTORS
                   and all(r["row"]["server"] == b["server"] for r in b["logs"]) for b in gate_t))
    whole = all(isinstance(b.get("logs"), list) and len(b["logs"]) == NIGHT_SERVERS * NIGHT_COLLECTORS for b in gate_w)
    by_server_w = {b.get("server"): size(b) for b in gate_w}
    small = own and all(size(b) * 3 < by_server_w.get(b["server"], 0) for b in gate_t)
    ok &= flag("trimmed-night-to-gate-own", own and whole and small,
               f"{len(gate_t)} to_gate bodies, records of each {[len(b.get('logs') or []) for b in gate_t]} all of its own server {own}, "
               f"whole copy {[len(b.get('logs') or []) for b in gate_w]} records, bytes {[size(b) for b in gate_t]} "
               f"under a third of {[size(b) for b in gate_w]} {small}")
    return 0 if ok else 1


MADE_FOLDERS = []


def lab_folder(prefix):
    """A temp folder that run_and_clean removes when the run ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix))
    MADE_FOLDERS.append(made)
    return made


def run_and_clean(run, *args, keep_failed=True):
    """Runs run(*args) and removes the folders that lab_folder made once it ends. A run that fails (a result that is not 0, or an
    exception) keeps them and prints their paths, so the failure can be read."""
    code = 1
    try:
        code = run(*args)
        return code
    finally:
        keep = bool(code) and keep_failed
        for made in MADE_FOLDERS:
            if keep:
                print(f"FLAG kept the folder of the failed run: {made}", file=sys.stderr)
            else:
                shutil.rmtree(made, ignore_errors=True)
        MADE_FOLDERS.clear()


if __name__ == "__main__":
    sys.exit(run_and_clean(main))
