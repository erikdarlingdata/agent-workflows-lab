"""LangSmith tracing stays off (#487): `python engines/langgraph/tests/test_tracing.py`.

With tracing on, langsmith uploads the input and output of each node: the night's reads, the approval requests and the
approver's raw token. A shell can have it on from other LangChain work. Each case runs one night through the real step
runner and steps of test_offline.py (as test_clock.py sets them up): `run` to the wait, then the signed answer through
`resume --approval`, with tracing variables set to true, LANGSMITH_ENDPOINT and LANGCHAIN_ENDPOINT on a test listener of
this file on 127.0.0.1 and an API key made here at run time; every other LANGSMITH_ and LANGCHAIN_ variable of the
calling shell is left out, so nothing goes to a tracing service. Each engine process runs through this file
(`--engine <kind> <check file> <engine arguments>`), which writes, after the engine's main, what langsmith's own
tracing_is_enabled and langchain_core's _tracing_v2_is_enabled say; what tracing_is_enabled says over the environment
alone (langsmith's global switch and tracing context cleared); and what it says over the global switch alone (every variable of VARIABLES set
to true again).
- one case for each name of VARIABLES, and `all` with every one set: the run waits, the signed answer is taken (exit 0
  both), the listener got no request, and every check of both processes says off.
- `control`: the engine's switch replaced by one that turns tracing on (langsmith's own configure), every variable set:
  the run waits, the answer is taken, and the listener gets at least one request, so the count can fail. Its detail says
  whether the approval token, the night's key and the query text of the night are in what reached the listener.
- `graph`: every variable set, the engine imported and its graph built and invoked in the process, without main (as
  test_http_answers.py builds graphs), the resume from a new thread: the run waits, the answer is taken, the listener
  got no request, and every check says off. Only the call of tracing_off at import turns tracing off here.
- `stop`: every variable set, `run` of main inside langchain_core's tracing_v2_enabled(), a context that only code can
  open: main prints the stopped line and exits 1, and the listener got no request but a GET /info of the client that
  the context makes (no night data).
- `cached`: every variable set, and tracing_is_enabled read once before the engine is imported, so get_env_var's cache
  holds the true reads: that read says on, and after main what tracing_is_enabled says over the environment with the
  global switch and the tracing context cleared but the cache left as the process has it says off.
It prints one FLAG line for each case and exits 1 if one fails.

Plants of morning_check.py, each on its own copy, that this file fails, with the control passing:
- A, `return True` as the first line of tracing_off: every case but the control.
- B, "LANGCHAIN_TRACING_V2" dropped from TRACING_VARIABLES: `off-LANGCHAIN_TRACING_V2`, `off-all`, `graph`, `cached`.
- C, run_trees.configure(enabled=False) taken out: the six `off-` cases, `graph` and `cached`.
- D, "LANGCHAIN_HANDLER" dropped from TRACING_VARIABLES: `off-LANGCHAIN_HANDLER`, `off-all`, `graph`, `cached`.
- E, the stop in main taken out, tracing_off still called: `stop`.
- F, the call of tracing_off at import taken out: `graph`.
- G, the get_env_var.cache_clear() call taken out: `cached`.
"""

import gzip
import hashlib
import http.server
import json
import os
import subprocess
import shutil
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline as t  # noqa: E402

WORKFLOW = t.ROOT / "workflows" / "morning-check.json"

# The names that langsmith/utils.py (tracing_is_enabled through get_env_var: TRACING_V2, then TRACING, under the
# LANGSMITH_ and LANGCHAIN_ prefixes) and langchain_core/callbacks/manager.py (LANGCHAIN_TRACING, LANGCHAIN_HANDLER)
# read. The test's own list: a name the engine leaves out is still set here.
VARIABLES = ("LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING", "LANGCHAIN_TRACING",
             "LANGCHAIN_HANDLER")
CASE_NAMES = [n.lower().replace("_", "") for n in VARIABLES] + ["all", "control", "graph", "stop", "cached"]
MINE = {name: f"2026-10-{i + 1:02d}T06:00:00Z" for i, name in enumerate(CASE_NAMES)}
CASES = len(CASE_NAMES)


def engine(argv):
    """One engine process: argv is <kind> <check file> <engine arguments>; kind `on` replaces the engine's switch, `graph`
    builds and invokes the graph without main, `stop` runs main inside tracing_v2_enabled(), and `cached` reads
    tracing_is_enabled before the engine is imported."""
    kind, check, rest = argv[0], Path(argv[1]), argv[2:]
    sys.path.insert(0, str(t.ENGINE))
    warm = None
    if kind == "cached":
        from langsmith import utils as lu
        warm = lu.tracing_is_enabled()
    import morning_check as m
    from langchain_core.tracers.context import _tracing_v2_is_enabled, tracing_v2_enabled
    from langsmith import run_trees
    from langsmith import utils as lu
    from langsmith._internal import _context

    if kind == "on":
        def on():
            lu.get_env_var.cache_clear()
            run_trees.configure(enabled=True)
            return True
        m.tracing_off = on
        on()
    import interpreter  # #148 part 9 step 6: the workflow file runs through interpreter.py, over the same morning_check module
    if kind == "graph":
        rc = without_main(m, rest)
    elif kind == "stop":
        with tracing_v2_enabled():
            rc = interpreter.main(["--workflow", str(WORKFLOW), *rest])
    else:
        rc = interpreter.main(["--workflow", str(WORKFLOW), *rest])
    seen = {"rc": rc, "enabled": lu.tracing_is_enabled(), "v2": _tracing_v2_is_enabled(), "warm": warm}
    # The environment alone: langsmith's global switch and its tracing context (configure sets both) cleared; first with
    # get_env_var's cache as the process has it, then with the cache cleared.
    kept = _context._GLOBAL_TRACING_ENABLED
    _context._GLOBAL_TRACING_ENABLED = None
    context = _context._TRACING_ENABLED.set(None)
    seen["env_cached"] = lu.tracing_is_enabled()
    lu.get_env_var.cache_clear()
    seen["env_alone"] = lu.tracing_is_enabled()
    _context._TRACING_ENABLED.reset(context)
    _context._GLOBAL_TRACING_ENABLED = kept
    before = {n: os.environ.get(n) for n in VARIABLES}
    os.environ.update({n: "true" for n in VARIABLES})
    lu.get_env_var.cache_clear()
    seen["global_alone"] = lu.tracing_is_enabled()
    for n, v in before.items():
        if v is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = v
    lu.get_env_var.cache_clear()
    check.write_text(json.dumps(seen), encoding="utf-8")
    return rc


def without_main(m, rest):
    """The graph built and invoked in this process as main builds it, without main; the resume from a new thread. rest is
    `run` or `resume --approval <file>`, then option and value pairs."""
    import interpreter
    o = dict(zip(rest[1::2], rest[2::2]))
    config = {"configurable": {"thread_id": o["--thread"]}}
    data, doc, refused = interpreter.checked(str(WORKFLOW))
    if refused:
        print(json.dumps({"stopped": refused}))
        return 1
    # The graph of the workflow file, as interpreter.main builds it for main_or_stopped.
    build = interpreter.build_from(doc, hashlib.sha256(data).hexdigest(), interpreter.MAX_BODY_BYTES)
    with closing(m.checkpoint_file(o["--checkpoints"], rest[0])) as conn:
        graph = build(m.Runner(o["--runner"], o["--key-file"], o["--steps"]), m.LiteReplay(o["--lite-replay"]),
                      o["--thread"], m.RESUME_BASE).compile(checkpointer=m.WrittenLastSaver(conn))
        if rest[0] == "run":
            request = json.loads(Path(o["--request"]).read_text(encoding="utf-8"))
            graph.invoke({"request": request}, config, durability="sync")
        else:
            answer = m.Command(resume=json.loads(Path(o["--approval"]).read_text(encoding="utf-8")))
            errors = []

            def resume():
                try:
                    graph.invoke(answer, config, durability="sync")
                except Exception as e:  # noqa: BLE001 - the case fails on it
                    errors.append(repr(e)[:200])
            th = threading.Thread(target=resume, daemon=True)
            th.start()
            th.join(timeout=150)
            if errors or th.is_alive():
                print(json.dumps({"stopped": f"resume from a new thread: {errors[:1]} alive {th.is_alive()}"}))
                return 1
        snap = graph.get_state(config)
        print(json.dumps({"next": list(snap.next), "interrupts": [i.value for i in snap.interrupts]}))
    return 0


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            parts = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    return b"".join(parts)
                parts.append(self.rfile.read(size))
                self.rfile.readline()
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def answer(self):
        raw = self.body()
        self.server.got.append({"method": self.command, "path": self.path.split("?")[0],
                                "encoding": (self.headers.get("Content-Encoding") or "").lower(), "body": raw})
        out = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PATCH = do_PUT = answer


class Listener(http.server.ThreadingHTTPServer):
    """The test's tracing endpoint on 127.0.0.1: every request is kept; server_close waits for its handlers."""
    daemon_threads = False

    def __init__(self):
        self.got = []
        super().__init__(("127.0.0.1", 0), Handler)


def decoded(g):
    raw = g["body"]
    try:
        if "zstd" in g["encoding"]:
            import zstandard
            return zstandard.ZstdDecompressor().decompressobj().decompress(raw)
        if "gzip" in g["encoding"]:
            return gzip.decompress(raw)
    except Exception:  # noqa: BLE001 - the raw bytes are searched then
        return raw
    return raw


def shell_env(url, key, names):
    """The environment of an engine process: the box's, without its LANGSMITH_ and LANGCHAIN_ variables, plus the
    test's tracing variables, the listener as the endpoint, and the made-up key."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("LANGSMITH_", "LANGCHAIN_"))}
    env.update({n: "true" for n in names})
    env.update({"LANGSMITH_ENDPOINT": url, "LANGCHAIN_ENDPOINT": url, "LANGSMITH_API_KEY": key, "LANGCHAIN_API_KEY": key})
    return env


def engine_run(d, port, thread, kind, env, n, *args):
    check = d / f"check-{thread}-{n}.json"
    cmd = [sys.executable, str(HERE / "test_tracing.py"), "--engine", kind, str(check), *args, "--thread", thread,
           "--checkpoints", str(d / f"cp-{thread}.sqlite"), "--runner", f"http://127.0.0.1:{port}", "--key-file",
           str(d / "key"), "--steps", str(d / "steps.json"), "--lite-replay", str(d / f"lite-{thread}.json")]
    if args[0] == "run":
        cmd += ["--request", str(d / f"request-{thread}.json")]
    p = subprocess.run(cmd, cwd=t.ROOT, env=env, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        st = json.loads(last)
    except ValueError:
        st = {"unparsed": last[-200:]}
    seen = json.loads(check.read_text(encoding="utf-8")) if check.exists() else None
    return p.returncode, st, seen, p.stderr[-160:]


def night(d, port, thread, kind, names):
    srv = Listener()
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    key = "lsv2_pt_test" + os.urandom(12).hex()
    env = shell_env(url, key, names)
    try:
        rc1, st1, seen1, err1 = engine_run(d, port, thread, kind, env, 1, "run")
        approval = t.approve(d, thread)
        rc2, st2, seen2, err2 = engine_run(d, port, thread, kind, env, 2, "resume", "--approval", str(approval))
    finally:
        srv.shutdown()
        srv.server_close()
    token = json.loads(approval.read_text(encoding="utf-8"))["authorization"].split()[-1]
    bodies = [decoded(g) for g in srv.got]
    return {"waits": rc1 == 0 and st1.get("next") == ["wait_for_approval"], "taken": rc2 == 0 and st2.get("next") == [],
            "requests": len(srv.got), "paths": sorted({g["method"] + " " + g["path"] for g in srv.got})[:5],
            "encodings": sorted({g["encoding"] for g in srv.got}),
            "token_in": any(token.encode("ascii") in b for b in bodies),
            "night_key_in": any(t.key_of(MINE[thread]).encode("ascii") in b for b in bodies),
            "query_text_in": any(b"dbo.Posts" in b for b in bodies), "seen": [seen1, seen2],
            "out": [json.dumps(st1)[-80:], json.dumps(st2)[-80:]], "err": (err1 + err2)[-160:]}


def stopped_night(d, port, thread, names):
    """`run` through kind `stop`: what main printed and its exit code, and what reached the listener."""
    srv = Listener()
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    env = shell_env(f"http://127.0.0.1:{srv.server_address[1]}", "lsv2_pt_test" + os.urandom(12).hex(), names)
    try:
        rc, st, seen, err = engine_run(d, port, thread, "stop", env, 1, "run")
    finally:
        srv.shutdown()
        srv.server_close()
    bodies = [decoded(g) for g in srv.got]
    return {"stopped": rc == 1 and "LangSmith tracing is still on" in str(st.get("stopped")), "rc": rc,
            "requests": len(srv.got), "paths": sorted({g["method"] + " " + g["path"] for g in srv.got})[:5],
            "others": [g["method"] + " " + g["path"] for g in srv.got if (g["method"], g["path"]) != ("GET", "/info")][:5],
            "night_key_in": any(t.key_of(MINE[thread]).encode("ascii") in b for b in bodies),
            "query_text_in": any(b"dbo.Posts" in b for b in bodies), "seen": seen, "out": json.dumps(st)[-120:],
            "err": err[-160:]}


def all_off(seen):
    return all(s is not None and s["rc"] == 0 and s["enabled"] is False and s["v2"] is False
               and s["env_alone"] is False and s["global_alone"] is False for s in seen)


def main():
    t.NIGHTS.update(MINE)
    d = lab_folder("lg-tracing-")
    repo = t.copy_runner_root(d)
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    steps = []
    for s in real:
        if s["name"] in t.REAL:
            command = [sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
        else:
            command = [sys.executable, str(HERE / "stub_step.py"), s["name"]]
        steps.append({"name": s["name"], "command": command, "timeout_seconds": s["timeout_seconds"]})
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    for thread, end in MINE.items():
        (d / f"lite-{thread}.json").write_text(json.dumps(t.lite_replay(end)), encoding="utf-8")
        (d / f"request-{thread}.json").write_text(json.dumps({"window_end": end}), encoding="utf-8")
    (d / "home" / ".step-runner").mkdir(parents=True)
    public_key = t.make_keys(d)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(
        json.dumps({**t.SETTINGS, "result_dir": str(d / "home" / "fix-results"), "approver_public_key": str(public_key)}),
        encoding="utf-8")
    port = t.free_port()
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key")], cwd=repo,
                                  env=t.home_env(d / "home", STUB_DIR=str(d)), stdout=subprocess.DEVNULL, stderr=log)
    results = {}
    try:
        if not t.wait_health(port, d):
            print("FLAG tracing-setup FAIL: the runner did not answer /health")
            return 1
        for name, thread in zip(VARIABLES, CASE_NAMES):
            r = night(d, port, thread, "fixed", [name])
            ok = r["waits"] and r["taken"] and r["requests"] == 0 and all_off(r["seen"])
            flag(results, f"off-{name}", ok, json.dumps(r))
        r = night(d, port, "all", "fixed", list(VARIABLES))
        flag(results, "off-all", r["waits"] and r["taken"] and r["requests"] == 0 and all_off(r["seen"]), json.dumps(r))
        r = night(d, port, "control", "on", list(VARIABLES))
        flag(results, "control-on", r["waits"] and r["taken"] and r["requests"] >= 1, json.dumps(r))
        r = night(d, port, "graph", "graph", list(VARIABLES))
        flag(results, "graph", r["waits"] and r["taken"] and r["requests"] == 0 and all_off(r["seen"]), json.dumps(r))
        r = stopped_night(d, port, "stop", list(VARIABLES))
        flag(results, "stop", r["stopped"] and not r["others"] and not r["night_key_in"] and not r["query_text_in"],
             json.dumps(r))
        r = night(d, port, "cached", "cached", list(VARIABLES))
        flag(results, "cached", r["waits"] and r["taken"] and r["requests"] == 0 and all_off(r["seen"])
             and all(s["warm"] is True and s["env_cached"] is False for s in r["seen"]), json.dumps(r))
    finally:
        runner.terminate()
        runner.wait(timeout=15)
    return 0 if all(results.values()) and len(results) == CASES else 1


def flag(results, name, ok, detail):
    results[name] = ok
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail[:900]}")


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
    if sys.argv[1:2] == ["--engine"]:
        sys.exit(engine(sys.argv[2:]))
    sys.exit(run_and_clean(main))
