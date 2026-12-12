"""The port of the resume link and the resume's link check: `python engines/langgraph/tests/test_resume_port.py`.

Each case runs the engine's `listen()` or `main()` in this process on a stand-in graph that waits for approval (its
interrupt carries a link, as `wait_for_approval` makes it, and its one request the link of `build_approvals`), with no
step runner, no step and no checkpoint file. The socket is the engine's own AnswerServer, except that a port under 1024
is refused with the PermissionError (errno 13) that Linux gives an account that is not root, so a case gives the same
answer as root and on every system. The real bind as an account that is not root was run once on a Linux test box
(named in the pull request of #491).
- default-port: `resume --listen` through `main()` with no --resume-url gives the build and the listener the
  default's link (RESUME_BASE, the parser's default), and its port is 1024 or more (the stand-in refuses that bind with
  EADDRINUSE, so the case never holds the fixed port).
- listen-after: `resume --listen` reads the wait's end from the step the file names in approval.after (`after` of main()),
  not from the state key `approvals`: with the key `gate` and after `gate` it goes on to the bind, and with the default
  after it stops with "the wait has no wait_until".
- no-port: a --resume-url with no port ends with exit 1 and one line that names --resume-url, 127.0.0.1:80, the note
  "(80: the link gives no port)" and root, no traceback and no bind of any other port.
- port-80: the same with a --resume-url that gives port 80, without the note.
- perm-1024: a PermissionError at port 1023 names root, and one at port 1024 does not (the hint is for a port under
  1024 only).
- port-0: a --resume-url with port 0 ends with one line that names --resume-url and port 0, and nothing is bound.
- old-night: a night whose requests carry the link that has no port (`http://127.0.0.1/langgraph/morning-check/resume`),
  in three shapes: it waited before the default changed (the interrupt has that link too), it was picked up after the
  report write with no --resume-url (the interrupt has the default's link), and its wait has no request link (the
  interrupt's link is read). resume --listen with the default link ends with one line that names the night's link and
  ends with `--resume-url <the night's base>`, and nothing is bound; that base, taken from the line, goes for
  127.0.0.1:80.
- approval-link: `resume --approval` through `main()` on the night picked up with the default: with no --resume-url it
  ends with exit 1 and the same line, before any step; with the night's base it resumes once with the file's answer.
- pickup-link: `run` through `main()` on a night that stopped past the wait (at decide, fix_tests and
  fixes, or at `stopped` with one of them in the stop record, as a failed fixes write leaves it: no interrupt, the night's link in the requests of the state's
  approvals) with no --resume-url ends with exit 1 and one line that names the night's link, says `give run the base
  that run had` and ends with the night's base, before any step; with the night's base it picks up once. A night that
  stopped at the report write (at `stopped`, stop step `write`, before the wait) is picked up with another base, as its
  requests keep their link, and told to run the stopped step again. The
  night's base with a CR or LF at its end, a tab in its host, an empty query (`?#x`) or a full-width slash in its host
  ends with the parser's exit 2 and a line that names --resume-url and the tab, CR or LF, before any step. A night whose
  link differs from the base given only by what a split drops (a CR, an empty query) is not picked up (exit 1), as the
  fixes write compares the links as text.
- key-file: `run` through `main()` with the real Runner and a --key-file that is not read (a ~ path and a full path
  that are not there, a ~name path for an account that does not exist, a folder, a file that is not UTF-8, a key pasted
  for the path) or a key that is not printable ASCII with no space (a line break, a space, a tab, DEL, U+0085, U+FEFF
  or a letter outside ASCII inside, or no key) ends with exit 1, nothing on stderr and one line that is
  KeyFileUnread's own for the value given and the error's type: --key-file as given when it holds / or ~ (else a fixed
  text), no traceback, no home folder that was not typed and no byte of the file. A key file that is there runs with
  the key as written (hex, base64url, with a CR LF at its end, or after a UTF-8 BOM).
- free-port (control): a --resume-url with a free port above 1023 binds 127.0.0.1 at that port, the printed `listening`
  link is the night's link, a POST with no Content-Length at its path gets 411 (so the listener is on that link), and
  the wait ends as expired at wait_until with the call that carries no token.
Plants, each a text change of `morning_check.py` unless the line says `interpreter.py` (its `pick_up_of`), each caught by the cases named:
- the default put back (`RESUME_BASE` with no port): default-port.
- the early check removed (the `except OSError` around `AnswerServer` in `listen()` taken out): no-port, port-80.
- the bind line put back (`cannot listen on 127.0.0.1:{port}: {type(e).__name__}`): no-port, port-80.
- the link check removed (the `listen_refused` call in `listen()` taken out): port-0, old-night.
- the interrupt's own link read in place of the requests' (`night_link` returns the interrupt's): old-night,
  approval-link.
- the requests' link only, with no interrupt link when no request has one: old-night.
- the night's full link shown in place of its base: old-night, approval-link.
- the link check before the invoke of `resume` taken out: approval-link.
- the note "(80: the link gives no port)" taken out: no-port.
- the hint for a PermissionError at any port: perm-1024.
- the parser's default for --resume-url set back to the old link, RESUME_BASE kept: default-port.
- the hint's advice of resume --approval put back: no-port, port-80, perm-1024.
- the hint without --key-file as a full path: no-port, port-80, perm-1024.
- the link check of the pick-up past the wait taken out (`interpreter.py`, its `if` false): pickup-link.
- decide taken out of the nodes past the wait (`interpreter.py`, `then_ids`): pickup-link.
- the pick-up's refusal not returned (`interpreter.py`, its `if stop` false): pickup-link.
- the pick-up's link read from the interrupts (`interpreter.py`, none past the wait) in place of the state's requests: pickup-link.
- the `except KeyFileUnread` in `main()` taken out: key-file.
- the key read catching OSError only (a file that is not UTF-8 is a traceback): key-file.
- the error's own text in the line in place of its type: key-file.
- the path with ~ put in (expanduser) in the line: key-file.
- RuntimeError out of the key read's except (a ~name path with no such account is a traceback): key-file.
- the "run" argument dropped from the pick-up's link_refused call (`interpreter.py`, the line names resume): pickup-link.
- the `_pickup` update (`interpreter.py`, `graph.update_state(config, {"_pickup": True})`) not made, or made for a run that waits at a
  node and not at `stopped`: pickup-link, which checks the updates of every shape (one for a run at `stopped`, a stop at the report
  write included, and none for a run at decide, fix_tests or fixes).
- the refusal in resume_link of a link that a split does not give back as it is taken out: pickup-link.
- the refusal of a tab, CR or LF only in resume_link, in place of the split check: pickup-link.
- urlsplit's own ValueError let out of resume_link (its line names no --resume-url): pickup-link.
- the night's link split before link_refused compares it (`urlsplit(night).geturl()`): pickup-link.
- the key file read as utf-8 in place of utf-8-sig (a BOM is refused): key-file.
- the key's check taken out (a key with a line break inside is sent): key-file.
- a space let through by the key's check: key-file.
- an empty key let through: key-file.
- `print(e, file=sys.stderr)` in the key read's except: key-file.
- the line naming the byte of a file that is not UTF-8 (`{e.object[e.start:e.end]!r}`): key-file.
- the line showing the first 8 bytes of the file (`{e.object[:8]!r}`): key-file.
- --key-file echoed as given whatever it holds: key-file.
It prints one FLAG line for each case and exits 1 if one fails.
"""
import base64
import builtins
import contextlib
import datetime
import errno
import io
import json
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import interpreter  # noqa: E402
import morning_check as m  # noqa: E402

# main() runs the pick-up of workflows/morning-check.json as interpreter.py gives it.
PICK_UP = interpreter.pick_up_of(json.loads((m.ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")))
THREAD = "port-night"
OLD_BASE = "http://127.0.0.1/langgraph/morning-check/resume"
CASES = 11


def end_in(seconds):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Graph:
    """A thread that waits for approval: `night` in its interrupt (the link of the process that ran wait_for_approval),
    `asked` in its one request (the link of build_approvals; no request when None), the end in the approval file."""

    def __init__(self, night, end, asked=None, key="approvals"):
        requests = [{"finding_id": "f1", "request": {"request_id": "r1", "resume_url": asked}}] if asked else []
        self.snap = SimpleNamespace(next=("wait_for_approval",), created_at="2026-01-15T08:00:00Z",
                                    interrupts=[SimpleNamespace(value={"requests": requests, "resume_url": night,
                                                                       "wait_until": end})],
                                    values={key: {"output": {"wait_until": end}}})
        self.calls = []

    def get_state(self, config):
        return self.snap

    def invoke(self, arg, config, durability=None):
        self.calls.append(arg)


class PastWait(Graph):
    """A thread that stopped with no interrupt: at the node `at` (past the wait when `at` is decide, fix_tests or fixes), or
    at `stopped` with the failed step `step` in its stop record, as the interpreter leaves a run whose step failed.
    `asked` is in the one request of the state's approvals, as the approval file holds it."""

    def __init__(self, at, asked, step=None):
        super().__init__(None, end_in(3), asked)
        requests = self.snap.interrupts[0].value["requests"]
        values = {"approvals": {"output": {"requests": requests, "wait_until": end_in(3)}}}
        if step:
            values["stop"] = {"step": step, "status": "error", "outcome": None}
        self.snap = SimpleNamespace(next=(at,), created_at="2026-01-15T08:00:00Z", interrupts=[], values=values)
        self.updates = []

    def update_state(self, config, values):
        self.updates.append(values)


class Built:
    """The `build` main() is given, as a stand-in: records the base it is given and compiles to the case's graph."""

    def __init__(self, graph):
        self.graph, self.bases, self.steps = graph, [], []

    def __call__(self, step, lite, thread_id, resume_base=None):
        self.bases.append(resume_base)
        self.steps.append(step)
        return self

    def compile(self, checkpointer=None):
        return self.graph


class Linux(m.AnswerServer):
    """The engine's listener, with the answer Linux gives an account that is not root for a port under 1024."""
    tried = []
    bound = []

    def server_bind(self):
        Linux.tried.append(self.server_address[1])
        if 0 < self.server_address[1] < 1024:
            raise PermissionError(errno.EACCES, "Permission denied")
        super().server_bind()
        Linux.bound.append(self.socket.getsockname())


class Denied(m.AnswerServer):
    """Refuses every port with a PermissionError (errno 13), as a port that another program keeps can give."""
    tried = []

    def server_bind(self):
        Denied.tried.append(self.server_address[1])
        raise PermissionError(errno.EACCES, "Permission denied")


class Held(m.AnswerServer):
    """Records the port of the bind and refuses it as taken, so a case never holds a fixed port."""
    tried = []

    def server_bind(self):
        Held.tried.append(self.server_address[1])
        raise OSError(errno.EADDRINUSE, "Address already in use")


def run_listen(base, cls, night=None, seconds=3, probe=None, asked=None):
    calls, buf = [], io.StringIO()
    cls.tried = []
    if hasattr(cls, "bound"):
        cls.bound = []
    real = m.AnswerServer
    m.AnswerServer = cls
    worker = threading.Thread(target=probe, daemon=True) if probe else None
    try:
        if worker:
            worker.start()
        with contextlib.redirect_stdout(buf):
            result = m.listen(Graph(night or m.resume_link(base, THREAD), end_in(seconds), asked), {}, base, THREAD,
                              calls.append)
    except Exception as e:
        result = ("traceback", f"{type(e).__name__}: {e}")
    finally:
        m.AnswerServer = real
    if worker:
        worker.join(timeout=10)
    return result, buf.getvalue(), calls


def run_main(args, graph, cls=None, command="resume", runner=False, err=None, keys=None, after="approvals"):
    """main([command, ...]) on the stand-in graph, with no checkpoint file or saver, and no runner unless `runner` (the
    engine's Runner, which reads the key file and builds nothing else): the exit code (or the error), the printed JSON
    lines, and the bases main gave the build. stderr goes to `err` when it is given, and the key of each runner main
    gave the build to the list `keys`. The pick-up and the last line are interpreter.py's, as `interpreter.main` gives them."""
    built, buf = Built(graph), io.StringIO()
    saved = {k: getattr(m, k) for k in ("checkpoint_file", "Runner", "WrittenLastSaver", "AnswerServer")}
    m.checkpoint_file = lambda path, command: sqlite3.connect(":memory:")
    m.Runner, m.WrittenLastSaver = (m.Runner if runner else (lambda *a: None)), (lambda conn: None)
    if cls:
        cls.tried = []
        m.AnswerServer = cls
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err if err is not None else sys.stderr):
            # run and resume need a Lite flag; the build is a stand-in, so no request goes to this address.
            # A path in the temp folder: a path inside the repository is refused (#267). No file is made, the saver is a
            # stand-in.
            night = str(Path(tempfile.gettempdir()) / "night.sqlite")
            code = m.main([command, "--checkpoints", night, "--thread", THREAD, "--lite-url",
                           "http://127.0.0.1:9/", *args], build=built, pick_up=PICK_UP, ended=interpreter.ended, after=after)
    except BaseException as e:
        code = f"{type(e).__name__}: {e}"
    finally:
        for k, v in saved.items():
            setattr(m, k, v)
        if keys is not None:
            keys.extend(getattr(s, "key", None) for s in built.steps)
    try:
        lines = [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]
    except ValueError:
        lines = [buf.getvalue()]
    return code, lines, built.bases


def one_line(result, *words):
    """A stop with exit 1, one line, naming every word."""
    if not (isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], dict) and result[1] == 1):
        return False
    text = result[0].get("stopped")
    return isinstance(text, str) and "\n" not in text and all(w in text for w in words)


def stopped(result):
    return result[0].get("stopped") if one_line(result) else ""


def free_port():
    with closing_socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def closing_socket():
    return contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM))


def flag(results, name, ok, detail):
    results[name] = bool(ok)
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}", flush=True)


def main():
    results = {}
    night, default = m.resume_link(OLD_BASE, THREAD), m.resume_link(m.RESUME_BASE, THREAD)
    tail = f"--resume-url {OLD_BASE}"

    # default-port
    want = urllib.parse.urlsplit(default).port
    code, lines, bases = run_main(["--listen"], Graph(default, end_in(3)), Held)
    text = lines[0].get("stopped") if len(lines) == 1 and isinstance(lines[0], dict) else None
    ok = (want is not None and want >= 1024 and bases == [m.RESUME_BASE] and Held.tried == [want] and code == 1
          and one_line((lines[0] if lines else None, code), "--resume-url", f"127.0.0.1:{want}") and text)
    flag(results, "default-port", ok, f"base={m.RESUME_BASE} given={bases} tried={Held.tried} code={code} lines={lines}"[:300])

    # no-port and port-80
    for name, base in (("no-port", OLD_BASE), ("port-80", "http://127.0.0.1:80/langgraph/morning-check/resume")):
        r, printed, calls = run_listen(base, Linux)
        text = stopped(r)
        ok = (one_line(r, "--resume-url", "127.0.0.1:80", "PermissionError", "root", "1024") and Linux.tried == [80]
              and ("(80: the link gives no port)" in text) == (name == "no-port") and "--approval" not in text
              and "--key-file as a full path" in text and Linux.bound == [] and printed == "" and calls == [])
        flag(results, name, ok, f"tried={Linux.tried} result={r!r}"[:300])

    # perm-1024
    seen = []
    for port in (1023, 1024):
        r, printed, calls = run_listen(f"http://127.0.0.1:{port}/langgraph/morning-check/resume", Denied)
        seen.append((Denied.tried, one_line(r, "--resume-url", f"127.0.0.1:{port}", "PermissionError"),
                     "root" in stopped(r), "--approval" in stopped(r), "--key-file as a full path" in stopped(r), r))
    ok = ([s[:5] for s in seen] == [([1023], True, True, False, True), ([1024], True, False, False, False)])
    flag(results, "perm-1024", ok, f"1023: {seen[0]!r} 1024: {seen[1]!r}"[:400])

    # port-0
    r, printed, calls = run_listen("http://127.0.0.1:0/langgraph/morning-check/resume", Linux)
    ok = one_line(r, "--resume-url", "127.0.0.1:0") and Linux.tried == [] and printed == "" and calls == []
    flag(results, "port-0", ok, f"tried={Linux.tried} result={r!r}"[:300])

    # old-night: waited before the default changed, picked up with the default after the report write, no request link
    oks, details = [], []
    for shape, wait, asked in (("waited", night, night), ("picked-up", default, night), ("no-request-link", night, None)):
        r1, printed1, calls1 = run_listen(m.RESUME_BASE, Held, night=wait, asked=asked)
        text = stopped(r1)
        ok1 = one_line(r1, "--resume-url", night) and text.endswith(tail) and Held.tried == [] and printed1 == ""
        tried1 = list(Held.tried)
        pasted = text.split()[-1] if text else ""
        r2, printed2, calls2 = run_listen(pasted, Held, night=wait, asked=asked)
        ok2 = Held.tried == [80] and one_line(r2, "--resume-url", "127.0.0.1:80") and calls1 == calls2 == []
        oks.append(ok1 and ok2)
        details.append(f"{shape}: default tried={tried1} {text[-90:]!r} pasted={pasted} tried={Held.tried}")
    flag(results, "old-night", all(oks), " | ".join(details)[:600])

    # approval-link
    graph = Graph(default, end_in(3), asked=night)
    with tempfile.TemporaryDirectory() as d:
        answer = Path(d) / "answer.json"
        answer.write_text("{}", encoding="utf-8")
        code1, lines1, _ = run_main(["--approval", str(answer)], graph)
        calls1 = list(graph.calls)
        code2, lines2, bases2 = run_main(["--approval", str(answer), "--resume-url", OLD_BASE], graph)
    text = lines1[0].get("stopped", "") if len(lines1) == 1 and isinstance(lines1[0], dict) else ""
    ok = (code1 == 1 and "--resume-url" in text and night in text and text.endswith(tail) and calls1 == []
          and code2 == 0 and bases2 == [OLD_BASE] and len(graph.calls) == 1
          and getattr(graph.calls[0], "resume", None) == {})
    flag(results, "approval-link", ok, f"default: code={code1} lines={lines1} calls={calls1} old base: code={code2} "
                                       f"calls={len(graph.calls)}"[:400])

    # pickup-link
    oks, details = [], []
    # The nodes past the wait wait at their own name, or (a failed step) at `stopped` with the step in the stop record. A
    # run at `stopped` is told to run its stopped step again (`_pickup`) once the link is checked.
    for at, step in (("decide", None), ("fix_tests", None), ("fixes", None), ("stopped", "decide"),
                     ("stopped", "fix_tests"), ("stopped", "fixes")):
        graph = PastWait(at, night, step)
        code1, lines1, _ = run_main([], graph, command="run")
        calls1, updates1 = list(graph.calls), list(graph.updates)
        code2, lines2, bases2 = run_main(["--resume-url", OLD_BASE], graph, command="run")
        text = lines1[0].get("stopped", "") if len(lines1) == 1 and isinstance(lines1[0], dict) else ""
        oks.append(code1 == 1 and text.startswith("Not picked up: --resume-url") and night in text
                   and "give run the base that run had" in text and text.endswith(tail) and "\n" not in text
                   and calls1 == [] and updates1 == [] and code2 == 0 and bases2 == [OLD_BASE] and graph.calls == [None]
                   and graph.updates == ([{"_pickup": True}] if at == "stopped" else []))
        details.append(f"{at}/{step}: default code={code1} {text[-80:]!r} calls={calls1} old base code={code2} "
                       f"calls={graph.calls} updates={graph.updates}")
    # A run that stopped at the report write (before the wait) has no link check: it is picked up with any base, and told to
    # run the stopped step again (`_pickup`).
    graph = PastWait("stopped", night, "write")
    code, lines, _ = run_main([], graph, command="run")
    oks.append(code == 0 and graph.calls == [None] and graph.updates == [{"_pickup": True}])
    details.append(f"stopped/write: code={code} calls={graph.calls} lines={lines}")
    for shape, base in (("cr-end", OLD_BASE + "\r"), ("lf-end", OLD_BASE + "\n"),
                        ("tab-host", OLD_BASE.replace("127.0.0.1", "127.0.\t0.1")), ("empty-query", OLD_BASE + "?#x"),
                        ("wide-slash-host", OLD_BASE.replace("127.0.0.1", "127.0.0.1" + chr(0xFF0F) + "5170"))):
        graph, err = PastWait("fixes", night), io.StringIO()
        with contextlib.redirect_stderr(err):
            code, lines, bases = run_main(["--resume-url", base], graph, command="run")
        oks.append(code == "SystemExit: 2" and lines == [] and bases == [] and graph.calls == []
                   and "--resume-url" in err.getvalue() and "tab, CR or LF" in err.getvalue())
        details.append(f"{shape}: code={code} calls={graph.calls} err={err.getvalue().strip()[-60:]!r}")
    # A night started where a split dropped a CR or an empty query from its link, picked up with the base as a split
    # reads it: the fixes write compares the links as text and would refuse it after the fix tests.
    for shape, asked, base in (("cr-night", f"{OLD_BASE}\r/{THREAD}", OLD_BASE),
                               ("empty-query-night", f"{OLD_BASE}?#x/{THREAD}", OLD_BASE + "#x")):
        graph = PastWait("fixes", asked)
        code, lines, _ = run_main(["--resume-url", base], graph, command="run")
        text = lines[0].get("stopped", "") if len(lines) == 1 and isinstance(lines[0], dict) else ""
        oks.append(code == 1 and text.startswith("Not picked up: --resume-url") and graph.calls == [])
        details.append(f"{shape}: code={code} calls={graph.calls} {text[:60]!r}")
    flag(results, "pickup-link", all(oks), " | ".join(details)[:1400])

    # key-file
    oks, details = [], []
    home = str(Path.home())
    with tempfile.TemporaryDirectory() as d:
        token = "k" + "".join(f"{b:02x}" for b in os.urandom(8))
        unread = Path(d) / "unread"
        unread.write_bytes(token.encode("ascii") + bytes([0xff, 0xfe]) + token.encode("ascii"))
        typed_home = f"~/no-such-{token[1:9]}/key"
        # A ~name with no such account: Path.expanduser raises RuntimeError on POSIX; on Windows it names a folder
        # beside the home folder, which is not there.
        no_user = f"~nosuch{os.urandom(4).hex()}/key"
        shapes = [("home", typed_home, "FileNotFoundError"), ("full", str(Path(d) / "no-such" / "key"), "FileNotFoundError"),
                  ("no-user", no_user, "RuntimeError" if os.name == "posix" else None),
                  ("folder", d, None), ("not-utf8", str(unread), "UnicodeDecodeError"), ("pasted", token, None)]
        for shape, inside in (("two-line", "\n"), ("space", " "), ("tab", "\t"), ("del", chr(0x7F)), ("nel", chr(0x85)),
                              ("bom-inside", chr(0xFEFF)), ("letter", chr(0xE9)), ("empty", None)):
            bad = Path(d) / f"key-{shape}"
            bad.write_text("" if inside is None else token + inside + token, encoding="utf-8")
            shapes.append((shape, str(bad), "ValueError"))
        for shape, typed, why in shapes:
            graph, err = PastWait("fixes", night), io.StringIO()
            code, lines, _ = run_main(["--key-file", typed, "--resume-url", OLD_BASE], graph, command="run", runner=True,
                                      err=err)
            text = lines[0].get("stopped", "") if len(lines) == 1 and isinstance(lines[0], dict) else ""
            # The line is KeyFileUnread's own for the value given and an error of the type named (the type the line
            # names where it differs by system: a folder, a ~name path on Windows).
            named = re.search(r" was not read \((\w+)\)", text)
            named = why or (named.group(1) if named else "")
            want = str(m.KeyFileUnread(typed, type(named, (Exception,), {})()))
            oks.append(code == 1 and text == want and err.getvalue() == "" and "\n" not in text and graph.calls == []
                       and isinstance(getattr(builtins, named, None), type)
                       and issubclass(getattr(builtins, named), (OSError, RuntimeError, ValueError))
                       and (shape == "pasted" or f"--key-file {typed} " in text) and (home in typed or home not in text)
                       and token not in text and "0xff" not in text)
            details.append(f"{shape}: code={code} err={len(err.getvalue())} lines={lines}"[:220])
        b64 = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii")
        for shape, data, key in (("there", token.encode("ascii"), token), ("crlf-end", token.encode("ascii") + b"\r\n", token),
                                 ("bom", bytes([0xEF, 0xBB, 0xBF]) + token.encode("ascii"), token),
                                 ("base64url", b64.encode("ascii"), b64)):
            good = Path(d) / f"good-{shape}"
            good.write_bytes(data)
            graph, err, keys = PastWait("fixes", night), io.StringIO(), []
            code, lines, _ = run_main(["--key-file", str(good), "--resume-url", OLD_BASE], graph, command="run",
                                      runner=True, err=err, keys=keys)
            oks.append(code == 0 and graph.calls == [None] and keys == [key] and err.getvalue() == "")
            details.append(f"{shape}: code={code} calls={graph.calls} key={'as written' if keys == [key] else 'other'}")
    flag(results, "key-file", all(oks), " | ".join(details)[:2600])

    # listen-after: the wait's end is read from the step the file names in approval.after, not from the state key `approvals`
    gate = Graph(default, end_in(3), key="gate")
    code, lines, bases = run_main(["--listen"], gate, Held, after="gate")
    stop = lines[0].get("stopped") if len(lines) == 1 and isinstance(lines[0], dict) else ""
    tried = list(Held.tried)
    ok = (code == 1 and tried == [urllib.parse.urlsplit(default).port] and "no wait_until" not in stop and "cannot listen on" in stop)
    kept = run_main(["--listen"], Graph(default, end_in(3), key="gate"), Held)
    stop_kept = kept[1][0].get("stopped") if len(kept[1]) == 1 and isinstance(kept[1][0], dict) else ""
    ok = ok and kept[0] == 1 and "no wait_until" in stop_kept
    flag(results, "listen-after", ok, f"named: code={code} tried={tried} line={stop!r} | default key: {stop_kept!r}"[:400])

    # free-port (control)
    lport = free_port()
    base = f"http://127.0.0.1:{lport}/langgraph/morning-check/resume"
    path = urllib.parse.urlsplit(m.resume_link(base, THREAD)).path
    seen = {}

    def probe():
        for _ in range(200):
            if Linux.bound:
                break
            time.sleep(0.01)
        try:
            with closing_socket() as s:
                s.settimeout(5)
                s.connect(("127.0.0.1", lport))
                s.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("ascii"))
                seen["status"] = s.recv(64).split(b" ")[1].decode("ascii")
        except (OSError, IndexError) as e:
            seen["status"] = type(e).__name__

    r, printed, calls = run_listen(base, Linux, probe=probe)
    lines = [json.loads(x) for x in printed.splitlines() if x.strip()]
    ok = (isinstance(r, tuple) and r[1] == 0 and Linux.bound == [("127.0.0.1", lport)]
          and len(lines) == 1 and lines[0].get("listening") == m.resume_link(base, THREAD)
          and seen.get("status") == "411" and len(calls) == 1
          and getattr(calls[0], "resume", None) == {"authorization": None, "body": None})
    flag(results, "free-port", ok, f"bound={Linux.bound} printed={lines} status={seen.get('status')} calls={len(calls)} "
                                   f"result={r!r}"[:400])

    return 0 if all(results.values()) and len(results) == CASES else 1


if __name__ == "__main__":
    sys.exit(main())
