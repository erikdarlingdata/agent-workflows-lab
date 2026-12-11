"""A small HTTP runner that lets a workflow engine call the components of the lab.

Run it from the root of the repository:

    python engines/step-runner/step_runner.py [--port 5199] [--steps engines/step-runner/steps.json]

    GET  /health          -> {"ok": true, "steps": ["name", ...]}
    POST /steps/<name>    -> runs the command that steps.json gives for <name>, with the request body on stdin,
                             and answers {"status": word, "continue": bool, "exit_code": n,
                             "output": <stdout parsed as JSON, or null>, "stderr_tail": "..."}

The runner holds no logic of any step. It listens on 127.0.0.1 only. Only the names in steps.json run, so a
request cannot choose a path or a command. A request that carries an Origin header (a web page in a browser) or a
Host header other than 127.0.0.1, localhost or host.docker.internal on the runner's port is refused. Every request
must carry the key of the runner in the header X-Step-Runner-Key, or it gets 401 and nothing runs. At most
max_concurrent_runs runs of one step happen at once. Every answer, 200 included, is JSON with "status" (a word of
CONTRIBUTING.md) and "continue", and every refusal and stop has "continue": false. Python 3.10 or later, standard
library only.
"""
import argparse
import hmac
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "127.0.0.1"
DEFAULT_PORT = 5199
# The default of max_body_bytes. The build call of the morning check sends the collection logs of every server in one body: five
# servers with four collectors each, a run a minute over 12 hours, come to about 1.45 million bytes with each run cut to the three
# fields that the steps read. The default is above four times that (#319).
DEFAULT_MAX_BODY_BYTES = 6_000_000
STDERR_TAIL_CHARS = 2000
DEFAULT_MAX_CONCURRENT_RUNS = 1
# The names a caller may use for the runner. n8n in a container uses host.docker.internal.
ALLOWED_HOST_NAMES = ("127.0.0.1", "localhost", "host.docker.internal")
KEY_HEADER = "X-Step-Runner-Key"
MIN_KEY_CHARS = 16
# The step gets its own time limit in this variable, so an agent step can refuse a limit it cannot meet (#17 finding 7).
TIMEOUT_ENV = "STEP_RUNNER_TIMEOUT_SECONDS"
# The config file the runner was started with, so a step reads the same settings (the ledger login, for one). The name is the
# one in engines/morning-check/mc_common.py.
CONFIG_ENV = "STEP_RUNNER_CONFIG"
# After a kill, the most seconds to wait for the pipes of the step to close. A process that left the tree and kept a
# pipe would otherwise hold the answer, and the slot of the step, for as long as it lives.
KILL_WAIT_SECONDS = 10
# The longest wait that the runner asks of a step (about 23 days). A finite limit such as 1e300 is taken from steps.json, but
# subprocess fails with OverflowError on a wait of more than 2,147,483 s (poll takes milliseconds in a C int), so it is capped (#636).
MAX_WAIT_SECONDS = 2_000_000
# On Linux and macOS a stopping runner sends SIGTERM to each step's group and waits at most this long, in all, for the steps to
# end, then sends SIGKILL. An agent step uses the wait to kill its CLI, which is in a session of its own (#492).
TERM_WAIT_SECONDS = 5
# The most that max_body_bytes may be set to (100 MB). Above it the config is refused at start (#348).
MAX_BODY_BYTES_BOUND = 100_000_000
# A caller that has not shown the key must not hold the runner (#475). Every read on a connection waits at most
# SOCKET_TIMEOUT_SECONDS: the time of a step is not a read, so a run is not cut by it.
SOCKET_TIMEOUT_SECONDS = 30
# At most this many connections are open before their request has shown the key. When one more arrives, the oldest of them is
# closed, so the caller with the key (whose head arrives at once) is never the one that waits.
MAX_UNKEYED_CONNECTIONS = 32
# A connection that has not shown the key after this long is closed when the next connection arrives, so a caller that sends
# the head one byte at a time does not hold its place.
UNKEYED_SECONDS = 10
# A request that is refused before the key was shown has at most this much of its body read, in at most DISCARD_SECONDS. The read
# is there so the refusal reaches the caller on Windows, and the rest of the body is left.
DISCARD_BYTES = 65_536
DISCARD_SECONDS = 5
# What the runner still reads and drops of an over-cap body after its 413, at most, and for how long (Handler._drain).
# The bytes are read in pieces of 64 KiB and dropped, so the byte bound costs time, not memory. It is MAX_BODY_BYTES_BOUND,
# the largest body that any runner config takes, so a sender whose body was sized for a runner with a larger max_body_bytes
# still sends it whole and reads its 413. The time bound is not set against the read timeout of a connection
# (SOCKET_TIMEOUT_SECONDS): it gives an honest sender room to finish a body of the byte bound (well under a second on
# loopback) on a loaded machine, and then frees the thread. Only a caller that has shown the key reaches the 413 (the key is
# checked first), so this drain never holds the connection of a caller without it. A caller without the key has at most
# DISCARD_BYTES of its body read, in at most DISCARD_SECONDS, on every refusal (#475).
DRAIN_MAX_BYTES = MAX_BODY_BYTES_BOUND
DRAIN_SECONDS = 10
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
# The `refused` value of the 413 answer (GW29 of #243). It tells the caller that the step did not run for the size of the body, and
# no other answer has the key. It is not an `outcome`, so the stop record of a workflow keeps outcome null for it (GW9).
REFUSED_TOO_LARGE = "body_too_large"


PATH_HINT = " A ~ or a % may reach the runner as text on Windows, so give the whole path."


def path_text(named):
    """A path as it was given, in quotes, and its full form when that differs (#687): an empty path or a relative path then says
    where it points. Nothing is read from the path."""
    full = os.path.abspath(named)
    return f'"{named}"' if full == named else f'"{named}" (in full "{full}")'


def path_hint(named):
    """The hint about a ~ or a % in a path, only for a path that holds one (#687)."""
    return PATH_HINT if "~" in named or "%" in named else ""


def load_runner_config(path):
    """Reads the runner settings from config.json: port, max_concurrent_runs and max_body_bytes. Missing keys take the
    defaults. Raises ValueError if a value is not valid, or if the JSON of the file is not an object."""
    config = {"port": DEFAULT_PORT, "max_concurrent_runs": DEFAULT_MAX_CONCURRENT_RUNS,
              "max_body_bytes": DEFAULT_MAX_BODY_BYTES}
    path = Path(path)
    if path.is_file():
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            # #687: valid JSON that is not an object (5, [], "x") was a traceback or, for a list, a runner on the defaults
            # with no word. The message names no value of the file.
            raise ValueError("the config file must hold a JSON object")
        for key in config:
            if key in doc:
                config[key] = doc[key]
    port, cap, body_cap = config["port"], config["max_concurrent_runs"], config["max_body_bytes"]
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError(f"port must be a whole number from 0 to 65535, not {port!r}")
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise ValueError(f"max_concurrent_runs must be a whole number of at least 1, not {cap!r}")
    if (isinstance(body_cap, bool) or not isinstance(body_cap, int) or body_cap < 1
            or body_cap > MAX_BODY_BYTES_BOUND):
        # #348: the config is the owner's, so the upper bound is a typo guard (a value with a stray digit).
        raise ValueError(f"max_body_bytes must be a whole number from 1 to {MAX_BODY_BYTES_BOUND}, not {body_cap!r}")
    return config


def load_steps(path):
    """Reads steps.json. Returns {name: {"command": [...], "timeout_seconds": n}}. Raises ValueError if it is invalid."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    steps = {}
    for entry in doc.get("steps", []):
        name, command, timeout = entry.get("name"), entry.get("command"), entry.get("timeout_seconds")
        if not isinstance(name, str) or not name or "/" in name:
            raise ValueError(f"a step needs a name without '/': {name!r}")
        if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
            raise ValueError(f"step {name}: command must be a list of strings")
        # NaN, Infinity, -Infinity and a number such as 1e309 are read by json as floats, and nan <= 0 is false, so the finite
        # check is needed (#636). An int is always finite, and math.isfinite would raise on one past the float range.
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0
                or (isinstance(timeout, float) and not math.isfinite(timeout))):
            raise ValueError(f"step {name}: timeout_seconds must be a number above 0")
        if name in steps:
            raise ValueError(f"step {name} is listed twice")
        steps[name] = {"command": command, "timeout_seconds": timeout}
    return steps


# The steps that start openssl, and the command they need (#411). The fix test checks the signature of the approval token with
# it, and approval-check-resume checks that signature again before it resumes a run.
OPENSSL_STEPS = ("fix-test", "approval-check-resume")


def check_openssl(steps, path=None):
    """Raises ValueError, naming the command, when steps holds fix-test or approval-check-resume and openssl is not on PATH.
    Without this a run reaches the signed approval and fails only there (#411). path is the PATH to search (default: the PATH of
    the runner, which the steps inherit)."""
    if not any(name in steps for name in OPENSSL_STEPS):
        return
    if shutil.which("openssl", path=path) is None:
        raise ValueError(f"the command openssl is not on PATH, and the steps {' and '.join(OPENSSL_STEPS)} need it"
                         " to check the signature of the approval token. On Windows, Git ships one in its mingw64\\bin folder."
                         " Put that folder on the PATH of the runner and start it again")


def default_key_file():
    """Where the key of the runner lives: a file under the home folder of the user that runs it, outside the repository."""
    return Path.home() / ".step-runner" / "key"


def load_or_create_key(path):
    """Returns the key in the file, and on the first start makes the file with a random key that only this user can read.
    Raises ValueError if the file holds a key that is too short to protect anything."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_EXCL: never overwrite a key, and the file is private from its first byte on a system with Unix modes.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key = path.read_text(encoding="utf-8").strip()
        if len(key) < MIN_KEY_CHARS:
            raise ValueError(f"the key file {path} holds fewer than {MIN_KEY_CHARS} characters. Delete it to make a new key")
        return key
    key = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(key + "\n")
    if os.name == "nt":
        # Windows ignores the mode above. Drop the inherited permissions and keep only the current user.
        user = os.environ.get("USERNAME")
        done = user and subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
                                       capture_output=True).returncode == 0
        if not done:
            sys.stderr.write(f"warning: could not limit {path} to the current user, check its permissions\n")
    return key


def top_level(exit_code, output):
    """The status word and continue that every 200 answer carries, as (status, continue, reason).

    They come from the output of the step only when it has one of the six words and a boolean continue, and the exit code
    and the status do not contradict it. Everything else is an error that stops, with the reason, so n8n never reads
    a crash or a stray exit code as a go-ahead."""
    if not isinstance(output, dict):
        return "error", False, "the step wrote no JSON object" + (f" (exit code {exit_code})" if exit_code else "")
    status, cont = output.get("status"), output.get("continue")
    if status not in STATUS_WORDS or not isinstance(cont, bool):
        return "error", False, "the output of the step has no status word and boolean continue"
    if exit_code != 0 and cont:
        return "error", False, f"the step exited with code {exit_code} but its output says continue is true"
    if status == "error" and cont:
        return "error", False, "the output of the step says error and continue true, and error never continues"
    return status, cont, None


class LiveProcs:
    """The step processes that are running now, so a stopping runner can kill them."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs = set()

    def add(self, proc):
        with self._lock:
            self._procs.add(proc)

    def discard(self, proc):
        with self._lock:
            self._procs.discard(proc)

    def kill_all(self):
        with self._lock:
            procs = list(self._procs)
        try:
            if os.name != "nt":
                # SIGTERM to each step's group first. An agent step started its CLI in a session of its own, which the kill
                # of the group below does not reach, so the step catches SIGTERM and kills the CLI's tree itself (#492).
                for proc in procs:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                end = time.monotonic() + TERM_WAIT_SECONDS
                for proc in procs:
                    try:
                        proc.wait(timeout=max(0, end - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            # A second stop signal raises out of the wait above, and a step that is slow to end on SIGTERM must still be killed.
            for proc in procs:
                _kill_tree(proc)


def missing_files(command, root):
    """Returns the .py files named in the command that do not exist, so a step that is not merged yet fails clearly.
    Every .py argument is looked for from root, except the value after --checks: agents/claude_cli.py reads that plain
    file name in the --component folder, so it is looked for there, from root (#216). With no --component it is looked
    for from root."""
    component = None
    checks_at = None
    for i, c in enumerate(command[:-1]):
        if c == "--component":
            component = command[i + 1]
        elif c == "--checks":
            checks_at = i + 1
    missing = []
    for i, c in enumerate(command):
        if not c.lower().endswith(".py"):
            continue
        base = Path(root) / component if i == checks_at and component is not None else Path(root)
        if not (base / c).is_file():
            missing.append(c)
    return missing


def _kill_tree(proc):
    """Kills the process that the runner started and the processes it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.kill()


def _write_body(pipe, body):
    """Writes the body to the stdin pipe of a step and closes it (#338, Windows). A step that has exited or been killed breaks
    the pipe, which is the normal end here, not an error."""
    try:
        pipe.write(body)
    except OSError:  # BrokenPipeError is one
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def run_step(step, name, body, root, live=None, config_path=None):
    """Runs one step. Returns (http_status, response dict). live is the LiveProcs that holds the running step. config_path is
    the config file of the runner, which the step gets in the environment variable STEP_RUNNER_CONFIG."""
    command = list(step["command"])
    if command[0] == "python":
        command[0] = sys.executable
    missing = missing_files(command, root)
    if missing:
        return 503, {"exit_code": None, "output": None, "stderr_tail": "",
                     "error": f"step {name} cannot run, file not found: {', '.join(missing)}"}
    # The step is told the limit that the runner waits (capped), so an agent step does not plan a deadline past it (#636).
    # The body goes in as UTF-8 and the output comes back as UTF-8 bytes. A Python step on Windows reads stdin and
    # writes stdout in the ANSI code page unless UTF-8 mode is on, which garbles N'Zürich' and crashes on an arrow.
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", **{TIMEOUT_ENV: str(min(step["timeout_seconds"], MAX_WAIT_SECONDS))})
    if config_path is not None:
        env[CONFIG_ENV] = str(config_path)
    else:
        # #687: the runner is on its defaults, so a step must not read a file that the runner did not (a STEP_RUNNER_CONFIG that
        # the shell passed in with the rest of the environment).
        env.pop(CONFIG_ENV, None)
    popen_args = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "cwd": str(root),
                  "env": env}
    if os.name != "nt":
        popen_args["start_new_session"] = True
    else:
        # Its own process group, so a Ctrl+Break sent to the runner does not also reach the step: the runner kills it.
        popen_args["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        proc = subprocess.Popen(command, **popen_args)
    except OSError as e:
        return 503, {"exit_code": None, "output": None, "stderr_tail": "",
                     "error": f"step {name} cannot start: {e.__class__.__name__}: {e}"}
    if live is not None:
        live.add(proc)
    writer = None
    to_send = body
    if os.name == "nt":
        # #338: on Windows before 3.13 communicate() writes the whole body with a blocking write before it applies the timeout,
        # so a step that never reads a body over the pipe's buffer was never killed at its limit. (3.13 writes the input in its
        # own thread, so this thread keeps the limit on every version.) A thread here writes the body and closes
        # the pipe. proc.stdin is cleared so that communicate neither writes nor closes the pipe that the thread owns, and its
        # readers and its timeout work as they do elsewhere. The kill breaks the pipe, which ends the thread.
        writer = threading.Thread(target=_write_body, args=(proc.stdin, body), daemon=True)
        proc.stdin = None
        to_send = None
        writer.start()
    try:
        try:
            out, err = proc.communicate(to_send, timeout=min(step["timeout_seconds"], MAX_WAIT_SECONDS))
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                out, err = proc.communicate(timeout=KILL_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                err = b""  # something outside the tree still holds a pipe, so stop waiting for it
            return 504, {"exit_code": None, "output": None, "stderr_tail": _tail(err),
                         "error": f"step {name} timed out after {step['timeout_seconds']} s and was killed"}
    finally:
        if live is not None:
            live.discard(proc)
        if writer is not None:
            writer.join(timeout=1)  # it ends once the pipe breaks or the body is written
    output = _parse(out)
    status, cont, reason = top_level(proc.returncode, output)
    if (isinstance(output, dict) and output.get("continue") is True
            and (proc.returncode != 0 or output.get("status") not in STATUS_WORDS)):
        # #320: an engine with a step contract of its own reads output.continue and never sees the exit code or the
        # status word. When the output says continue true and the exit code is not 0, or the status is not one of the
        # six words, the output is withheld here and both readings stop. The reason above says why. Status error with
        # continue true at exit code 0 is the partial build that #320 settled on: the top level stops, but the output
        # stays whole, so the findings it carries are not lost.
        output = None
    doc = {"status": status, "continue": cont, "exit_code": proc.returncode, "output": output,
           "stderr_tail": _tail(err)}
    if reason:
        doc["error"] = reason
    return 200, doc


def _parse(out):
    try:
        return json.loads(out.decode("utf-8"))
    except ValueError:
        return None


def _tail(err):
    return err.decode("utf-8", errors="replace")[-STDERR_TAIL_CHARS:]


def _shown(text):
    """Text for the log with each control character as a hex escape such as \\x1b and each backslash doubled, so a caller cannot write
    into the console of the operator, make one line look like two, or send a backslash and x1b that reads as an escape (#492 item 2)."""
    return re.sub(r"[\\\x00-\x1f\x7f-\x9f]", lambda m: "\\\\" if m.group() == "\\" else "\\x%02x" % ord(m.group()), text)


class _Unkeyed:
    """The connections whose request has not yet shown the key. A connection over the cap, or older than seconds, is shut, so
    the handler thread that waits on it ends (#475)."""

    def __init__(self, cap, seconds):
        self.cap = cap
        self.seconds = seconds
        self._lock = threading.Lock()
        self._open = {}  # socket -> time it arrived, oldest first

    def add(self, conn):
        now = time.monotonic()
        with self._lock:
            victims = [c for c, started in self._open.items() if now - started > self.seconds]
            for c in victims:
                del self._open[c]
            self._open[conn] = now
            while len(self._open) > self.cap:
                oldest = next(iter(self._open))
                del self._open[oldest]
                victims.append(oldest)
        for c in victims:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def remove(self, conn):
        with self._lock:
            self._open.pop(conn, None)

    def count(self):
        with self._lock:
            return len(self._open)


class _Server(ThreadingHTTPServer):
    # The default turns SO_REUSEADDR on. On Windows that lets a second runner bind the port while the first one lives,
    # and then two runners hold the steps and their counts of runs at once. Without it the second bind fails there too.
    allow_reuse_address = os.name != "nt"


def make_server(steps, root, key, port=DEFAULT_PORT, host=HOST, max_concurrent=DEFAULT_MAX_CONCURRENT_RUNS, config_path=None,
                max_body_bytes=DEFAULT_MAX_BODY_BYTES):
    """Returns a server that is bound but not started. Port 0 picks a free port. key is what every request must send in
    X-Step-Runner-Key. max_concurrent is the most runs of one step at once: each step has its own cap, so a long agent
    run does not hold up the quick gate. max_body_bytes is the most that a request body may hold, else the answer is 413, sent before the body
    is read, and the body is then read and dropped (DRAIN_MAX_BYTES, DRAIN_SECONDS). config_path is the config file that every step gets in STEP_RUNNER_CONFIG. server.live holds the running steps, and server.live.kill_all() ends them."""
    if not isinstance(key, str) or len(key) < MIN_KEY_CHARS:
        raise ValueError(f"the key must be text of at least {MIN_KEY_CHARS} characters")
    key_bytes = key.encode("utf-8")
    live = LiveProcs()
    # A run that is over the cap is refused, not queued, because n8n would wait on it with its own timeout.
    slots = {name: threading.BoundedSemaphore(max_concurrent) for name in steps}
    unkeyed = _Unkeyed(MAX_UNKEYED_CONNECTIONS, UNKEYED_SECONDS)
    discard_bytes, discard_seconds = DISCARD_BYTES, DISCARD_SECONDS

    class Handler(BaseHTTPRequestHandler):
        # #475: a read with no timeout waits as long as the caller likes. The step's own run is not a read of the socket.
        timeout = SOCKET_TIMEOUT_SECONDS
        keyed = False
        # The Server header of every answer names the Python that runs the runner, which tells a caller what to look up.
        server_version = ""
        sys_version = ""

        def setup(self):
            super().setup()
            unkeyed.add(self.connection)

        def handle(self):
            try:
                super().handle()
            except ConnectionError:
                pass  # the caller left, or this connection was shut by the cap on connections without a key

        def finish(self):
            unkeyed.remove(self.connection)
            super().finish()

        def _send(self, status, doc):
            data = json.dumps(doc).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def send_error(self, code, message=None, explain=None):
            """The base server calls this for a method that has no do_ method (501), a request line it cannot read (400) and a
            line or header that is too long (414, 431), and its answer is an HTML page. Here the answer is the JSON of every other
            stop. It does not go through _stop: that reads a body, and the caller of a request that could not be read has sent
            none that this server can place. The connection is closed. A request line that could not be read leaves the version at
            HTTP/0.9, which has no status line, so the answer is made an HTTP/1.0 one."""
            self.log_error("code %d, message %s", code, message)
            if self.request_version == "HTTP/0.9":
                self.request_version = "HTTP/1.0"
            self.close_connection = True
            self._send(code, {"status": "error", "continue": False, "error": message or self.responses.get(code, ("error",))[0]})

        def _discard_body(self):
            """Reads a body that is not going to be used. Closing the connection with it unread makes Windows reset
            the connection, and the caller can lose the answer. A body over the limit or with a bad length is left. A request
            that has not shown the key has at most discard_bytes read, in at most discard_seconds (#475)."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            if not 0 < length <= max_body_bytes:
                return
            if self.keyed:
                self.rfile.read(length)
                return
            deadline = time.monotonic() + discard_seconds
            left = min(length, discard_bytes)
            try:
                while left > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.connection.settimeout(remaining)
                    chunk = self.rfile.read1(min(left, 8192))
                    if not chunk:
                        break
                    left -= len(chunk)
            except OSError:
                pass  # a sender that stalls gets its refusal without the rest of the body
            self.connection.settimeout(self.timeout)
            self.close_connection = True

        def _stop(self, http_status, message, word="error", body_read=False):
            """An answer that says the step did not run, in the shape of every other stop."""
            if not body_read:
                self._discard_body()
            self._send(http_status, {"status": word, "continue": False, "error": message})

        def _refuse_foreign_request(self):
            """True (after answering) when the request does not come from n8n or a person at a terminal. A browser sends
            Origin on every cross-origin POST, and n8n, curl and wget send none. The Host check stops a DNS rebinding
            page, which reaches 127.0.0.1 under its own name."""
            if self.headers.get("Origin") is not None:
                self._stop(403, "a request with an Origin header is refused, the runner is not for web pages")
                return True
            allowed = {f"{name}:{self.server.server_address[1]}" for name in ALLOWED_HOST_NAMES}
            if (self.headers.get("Host") or "").lower() not in allowed:
                self._stop(400, "the Host header is not one of: " + ", ".join(sorted(allowed)))
                return True
            return False

        def _refuse_without_key(self):
            """True (after answering) unless the request carries the key. The Origin and Host checks stop a browser. The key
            stops every other program on the machine that can reach the port, such as a container or another user."""
            sent = (self.headers.get(KEY_HEADER) or "").encode("utf-8")
            if hmac.compare_digest(sent, key_bytes):
                self.keyed = True
                unkeyed.remove(self.connection)
                return False
            self._stop(401, f"the {KEY_HEADER} header is missing or wrong")
            return True

        def do_GET(self):
            if self._refuse_foreign_request() or self._refuse_without_key():
                return
            if self.path == "/health":
                self._send(200, {"ok": True, "steps": sorted(steps)})
            else:
                self._stop(404, "not found")

        def do_POST(self):
            if self._refuse_foreign_request() or self._refuse_without_key():
                return
            prefix = "/steps/"
            name = self.path[len(prefix):] if self.path.startswith(prefix) else None
            if name is None or name not in steps:
                self._stop(404, f"no step named {name!r}" if name is not None else "not found")
                return
            if self.headers.get("Transfer-Encoding") is not None:
                # #348: the body is read by its length only, so a chunked body would be read as empty and the step run on it.
                self.close_connection = True
                self._stop(501, "Transfer-Encoding is not supported, send the body with a Content-Length", body_read=True)
                return
            lengths = self.headers.get_all("Content-Length") or []
            # #348: a length that is empty or only blanks says nothing, so it is the 411 of a missing one and never an empty body.
            if not lengths or (len(lengths) == 1 and not lengths[0].strip(" \t")):
                self.close_connection = True
                self._stop(411, "a POST needs a Content-Length header", body_read=True)
                return
            # #348: ASCII digits only, matched whole, and one header only. int() alone reads `1_1` as 11, and a second header
            # would leave it open which of the two the request means. #374: RFC 9110 lets spaces and tabs stand at both ends of
            # a field value, and the header parser drops them at the front only, so they come off the back here, and `12 ` and
            # a tab, 12, a tab read as 12. A blank inside (`1 2`) is still refused.
            if len(lengths) > 1 or not re.fullmatch(r"[0-9]+", lengths[0].strip(" \t")):
                self.close_connection = True
                self._stop(400, "Content-Length is not a whole number", body_read=True)
                return
            try:
                length = int(lengths[0])
            except ValueError:  # a run of digits past the digit limit of int() on a newer Python
                self.close_connection = True
                self._stop(400, "Content-Length is not a whole number", body_read=True)
                return
            if length > max_body_bytes:
                # The answer goes before the body is read, the body is then read and dropped, and the connection is not reused.
                # It is a stop that also says why the step did not run (REFUSED_TOO_LARGE).
                self.close_connection = True
                self._send(413, {"status": "error", "continue": False, "refused": REFUSED_TOO_LARGE,
                                 "error": f"the body is over {max_body_bytes} bytes (max_body_bytes of the runner config)"})
                self._drain()
                return
            body = self.rfile.read(length) if length else b""
            if not slots[name].acquire(blocking=False):
                self._stop(429, f"step {name} is already running, the most at once is {max_concurrent}. Try again later",
                           word="unavailable", body_read=True)
                return
            try:
                status, doc = run_step(steps[name], name, body, root, live, config_path)
            finally:
                slots[name].release()
            if status != 200:  # a 200 carries the status word and continue that run_step worked out
                doc = {"status": "error", "continue": False, **doc}
            self._send(status, doc)

        def _drain(self):
            """After the 413 of an over-cap body, which is answered before the body is read. A socket closed with unread
            data sends a reset, which comes after the answer on the wire, and a Windows client drops the answer that it
            holds unread when the reset lands. So the write side is shut (the sender sees the end of the answer at once), and what the
            sender still sends is read and dropped until it closes: at most DRAIN_MAX_BYTES within DRAIN_SECONDS. Past
            either bound the socket is closed as it is. It holds this request's own thread only: the server starts a
            thread for each request, and the 413 comes before a run slot is taken."""
            self.close_connection = True
            end = time.monotonic() + DRAIN_SECONDS
            left = DRAIN_MAX_BYTES
            try:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
                while left > 0:
                    wait = end - time.monotonic()
                    if wait <= 0:
                        return
                    self.connection.settimeout(wait)
                    chunk = self.rfile.read1(min(left, 65536))
                    if not chunk:
                        return
                    left -= len(chunk)
            except OSError:
                return

        def log_message(self, fmt, *args):
            # #492 item 2: the request line is the caller's text, so its control characters are shown as escapes.
            sys.stderr.write("%s %s\n" % (self.log_date_time_string(), _shown(fmt % args)))

    server = _Server((host, port), Handler)
    server.daemon_threads = True
    server.live = live
    server.unkeyed = unkeyed  # so a test can read how many connections have not shown the key
    return server


def _stop_signal(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="HTTP runner for the components of the lab. Run it from the repository root.")
    p.add_argument("--config", default=None,
                   help="the runner config: port, max_concurrent_runs and max_body_bytes. A path that is not a file stops the"
                        " runner (default: config.json next to this file, and the defaults when that file is missing)")
    p.add_argument("--port", type=int, help=f"port on {HOST} (default: port in the config, else {DEFAULT_PORT})")
    p.add_argument("--steps", default=str(here / "steps.json"), help="the steps file (default: steps.json next to this file)")
    p.add_argument("--key-file", default=str(default_key_file()),
                   help="the file with the key that every request must send (default: .step-runner/key under the home folder)."
                        " It is made with a random key on the first start")
    args = p.parse_args(argv)
    if args.config is None:
        config_file = here / "config.json"
        named = str(config_file)
    else:
        config_file = Path(args.config)
        named = args.config
        if not config_file.is_file():
            # #687: a typo in the path (a ~ that the Windows Command Prompt does not expand) gave a runner on its defaults and
            # a night that checked nothing. One line and a non-zero exit, before anything else is read or made.
            raise SystemExit(f"step runner: --config {path_text(named)} is not a file.{path_hint(named)}")
    steps = load_steps(args.steps)
    try:
        config = load_runner_config(config_file)
    except (OSError, ValueError) as e:
        # #687: a file that cannot be read, or that holds bad JSON or a bad value, was a traceback. One line with the path and
        # the class of the error. The text of the error can quote a value of the file, so it is not shown.
        raise SystemExit(f"step runner: the config file {path_text(named)} could not be read: {e.__class__.__name__}")
    try:
        check_openssl(steps)
    except ValueError as refused:
        # One line and a non-zero exit, before the key file is made and before the port is bound (#411).
        raise SystemExit(f"step runner: {refused}")
    port = config["port"] if args.port is None else args.port
    key = load_or_create_key(args.key_file)
    server = make_server(steps, Path.cwd(), key, port, max_concurrent=config["max_concurrent_runs"],
                         config_path=config_file.resolve() if config_file.is_file() else None,
                         max_body_bytes=config["max_body_bytes"])
    # SIGTERM and SIGINT (and Ctrl+Break on Windows) end serve_forever like Ctrl+C, and the finally kills the live steps.
    # A step left running would be started a second time by the next runner, because the slots are only in memory.
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop_signal)
    print(f"step runner on http://{HOST}:{server.server_address[1]}/ in {Path.cwd()}, steps: {', '.join(sorted(steps))}."
          f" Key file: {args.key_file}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.live.kill_all()
        finally:
            server.server_close()  # also when a second stop signal raised out of kill_all (#492)


if __name__ == "__main__":
    main()
