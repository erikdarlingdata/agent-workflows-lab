"""Guards of the commands of morning_check.py: `python engines/langgraph/tests/test_cli_guards.py`.

The checkpoint file holds the night's Lite answers and the approver's raw token, Lite's answers and the approval file are
untrusted, and a command that fails ends in one `stopped` line, not a traceback. It starts the real step runner with the
test steps file and nights of tests/test_checkpoints.py (a temporary folder of its own), runs each command of
morning_check.py as a separate process, and prints one FLAG line for each case. It exits 1 if one fails:
- checkpoint-private: `run` makes a checkpoint file that is not there with mode 0600, under a umask of 022, and its
  journal files too when they are there; a file that is there keeps its mode. Windows has no mode: there the case checks
  that the step that limits the file to the current user (icacls, as the runner's key file) printed no warning.
- lite-required: `run` and `resume` with neither --lite-url nor --lite-replay exit 2 with "give --lite-url or
  --lite-replay", run no step (no ledger run is started), and make no checkpoint file; `state` needs no Lite.
- approval-file-refused: `resume --approval` with a file that is not there, a folder, text that is not JSON, UTF-16 JSON,
  and JSON that is not an object (null, a list, a string, nested 100000 deep) prints one `stopped` line that names
  --approval and the error's type, exits 1, runs no step, prints no traceback and none of the file's text, and the
  thread still waits for approval.
- request-file-refused: the same for `run --request`.
- answer-cap: Lite's answer of exactly LITE_ANSWER_MAX_BYTES bytes is read, and one byte more is an `error` answer
  that names the cap and none of the answer (a stub server on 127.0.0.1 sends each).
"""

import http.server
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_checkpoints as c  # noqa: E402
import test_offline as t  # noqa: E402

MARKER = "marker-secret-text"
NO_LITE = "give --lite-url or --lite-replay"


def engine(d, port, *args, checkpoints, lite=None):
    """One command of morning_check.py. `lite` is the thread whose replay file is given, or None for no Lite flag.
    Gives (exit code, the last stdout line as JSON or {}, stdout, stderr)."""
    cmd = [sys.executable, str(t.ENGINE / "morning_check.py"), *args, "--checkpoints", str(checkpoints), "--runner",
           f"http://127.0.0.1:{port}", "--key-file", str(d / "key"), "--steps", str(d / "steps.json")]
    if lite:
        cmd += ["--lite-replay", str(d / f"lite-{lite}.json")]
    p = subprocess.run(cmd, cwd=t.ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        doc = json.loads(last)
    except ValueError:
        doc = {}
    return p.returncode, doc, p.stdout, p.stderr


def private(d, port):
    """L1: a new checkpoint file is private to the account."""
    path = d / "private.sqlite"
    old = os.umask(0o022)
    try:
        rc, st, _, err = engine(d, port, "run", "--thread", "cpa", "--request", str(d / "request-cpa.json"),
                                checkpoints=path, lite="cpa")
    finally:
        os.umask(old)
    ran = rc == 0 and st.get("next") == ["wait_for_approval"]
    if os.name == "nt":
        ok = ran and path.exists() and "could not limit" not in err
        print(f"FLAG checkpoint-private {'PASS' if ok else 'FAIL'}: run={ran} file={path.exists()} stderr={err[-120:]!r} "
              "(Windows has no mode, so only the step that limits the file to the account is checked)")
        return ok
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in d.glob("private.sqlite*")}
    new_private = ran and bool(modes) and all(m == 0o600 for m in modes.values())
    # A file that is there is left as it is: SQLite opens it, and `run` neither widens nor narrows its mode.
    kept = d / "kept.sqlite"
    kept.write_bytes(b"")
    kept.chmod(0o640)
    old = os.umask(0o022)
    try:
        rc2, _, _, _ = engine(d, port, "run", "--thread", "cpb", "--request", str(d / "request-cpb.json"),
                              checkpoints=kept, lite="cpb")
    finally:
        os.umask(old)
    keeps = rc2 == 0 and stat.S_IMODE(kept.stat().st_mode) == 0o640
    ok = new_private and keeps
    print(f"FLAG checkpoint-private {'PASS' if ok else 'FAIL'}: run={ran} modes={ {k: oct(v) for k, v in modes.items()} } "
          f"existing_kept={keeps}")
    return ok


def lite_required(d, port):
    """L3: no Lite flag is refused before anything starts."""
    seen = {}
    ok = True
    fresh = d / "no-lite.sqlite"
    before = len(t.calls(d))
    for label, args, path in (("run", ("run", "--thread", "cpc"), fresh),
                              ("resume", ("resume", "--thread", "cpa"), d / "private.sqlite")):
        rc, _, out, err = engine(d, port, *args, checkpoints=path)
        good = rc == 2 and NO_LITE in err and "Traceback" not in err and not out.strip()
        seen[label] = (good, rc, err[-100:])
        ok = ok and good
    steps = t.steps_of(t.calls(d)[before:])
    made = fresh.exists()
    rc3, st3, _, _ = engine(d, port, "state", "--thread", "cpa", checkpoints=d / "private.sqlite")
    state_ok = rc3 == 0 and st3.get("next") == ["wait_for_approval"]
    ok = ok and steps == [] and not made and state_ok
    print(f"FLAG lite-required {'PASS' if ok else 'FAIL'}: steps_run={steps} file_made={made} state_without_lite={state_ok} "
          f"cases={json.dumps(seen)[:400]}")
    return ok


def bad_files(d):
    """The shapes of a file that is not a JSON object, by label: the path of each, made here."""
    shapes = {"not-json": f"{MARKER} is not json".encode("utf-8"),
              "utf16": json.dumps({"a": MARKER}).encode("utf-16"),
              "null": b"null", "list": b"[]", "string": json.dumps(MARKER).encode("utf-8"),
              "deep": b"[" * 100000 + b"]" * 100000}
    paths = {}
    for label, body in shapes.items():
        paths[label] = d / f"bad-{label}.json"
        paths[label].write_bytes(body)
    paths["missing"] = d / "bad-missing.json"
    paths["folder"] = d
    return paths


def refused_by(d, port, flag, make_args, label, path, **kw):
    """(passed, detail) for one bad file: one `stopped` line that names the flag, exit 1, no step, no traceback, no text."""
    before = len(t.calls(d))
    rc, st, out, err = engine(d, port, *make_args(path), **kw)
    stopped = st.get("stopped", "")
    new = t.steps_of(t.calls(d)[before:])
    good = (rc == 1 and stopped.startswith(flag) and new == [] and "Traceback" not in err and MARKER not in out + err
            and len(out.strip().splitlines()) == 1)
    return good, f"{label}: rc={rc} stopped={stopped[:80]!r} steps={new} err={err[-60:]!r}"


def approval_file_refused(d, port):
    """L4: `resume --approval` with a file that is not an object stops with one line."""
    bad = []
    for label, path in bad_files(d).items():
        good, detail = refused_by(d, port, "--approval",
                                  lambda p: ("resume", "--thread", "cpa", "--approval", str(p)), label, path,
                                  checkpoints=d / "private.sqlite", lite="cpa")
        if not good:
            bad.append(detail)
    rc, st, _, _ = engine(d, port, "state", "--thread", "cpa", checkpoints=d / "private.sqlite")
    waits = rc == 0 and st.get("next") == ["wait_for_approval"]
    ok = not bad and waits
    print(f"FLAG approval-file-refused {'PASS' if ok else 'FAIL'}: still_waiting={waits} failed={json.dumps(bad)[:600]}")
    return ok


def request_file_refused(d, port):
    """L4: `run --request` with a file that is not an object stops with one line, and no ledger run starts."""
    bad = []
    for label, path in bad_files(d).items():
        good, detail = refused_by(d, port, "--request",
                                  lambda p: ("run", "--thread", "cpd", "--request", str(p)), label, path,
                                  checkpoints=d / "request.sqlite", lite="cpd")
        if not good:
            bad.append(detail)
    print(f"FLAG request-file-refused {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:600]}")
    return not bad


class StubLite(http.server.BaseHTTPRequestHandler):
    """Answers every POST with the body in `server.body`."""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, *args):
        pass


class QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # the client closes after the cap, so the server's last write can fail


def answer_of_size(size):
    """A good tools/call answer (list_servers with one server) of exactly `size` bytes."""
    def build(pad):
        text = json.dumps({"servers": [{"name": "test-a", "pad": "a" * pad}]})
        return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}).encode("utf-8")
    base = len(build(0))
    body = build(size - base)
    assert len(body) == size, (len(body), size)
    return body


def answer_cap():
    """L2: a Lite answer is read up to LITE_ANSWER_MAX_BYTES."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    cap = mc.LITE_ANSWER_MAX_BYTES
    server = QuietServer(("127.0.0.1", 0), StubLite)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        lite = mc.LiteMCP(f"http://127.0.0.1:{server.server_address[1]}/mcp", "test-token")
        server.body = answer_of_size(cap)
        at_cap = lite("list_servers", {})
        server.body = answer_of_size(cap + 1)
        over = lite("list_servers", {})
    finally:
        server.shutdown()
        server.server_close()
    read = isinstance(at_cap.get("servers"), list)
    refused = over.get("status") == "error" and str(cap) in over.get("message", "") and "servers" not in over
    ok = read and refused
    print(f"FLAG answer-cap {'PASS' if ok else 'FAIL'}: at_cap_read={read} over_cap={json.dumps(over)[:160]}")
    return ok


def main():
    d = Path(tempfile.mkdtemp(prefix="lg-cli-guards-"))
    runner, port = c.start(d)
    if runner is None:
        print("FLAG setup FAIL: the runner did not answer /health")
        return 1
    results = {}
    try:
        results["checkpoint-private"] = private(d, port)
        results["lite-required"] = lite_required(d, port)
        results["approval-file-refused"] = approval_file_refused(d, port)
        results["request-file-refused"] = request_file_refused(d, port)
        results["answer-cap"] = answer_cap()
    finally:
        runner.terminate()
        runner.wait(timeout=15)
    return 0 if all(results.values()) and len(results) == 5 else 1


if __name__ == "__main__":
    sys.exit(main())
