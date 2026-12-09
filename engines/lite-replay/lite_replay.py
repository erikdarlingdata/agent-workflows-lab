"""A recorded Lite: an MCP server that answers the tool calls of the morning check from one authored night.

    python engines/lite-replay/lite_replay.py [--port 5161] [--night lab-night-1]

It is for an engine that cannot reach Lite. It speaks the part of MCP Streamable HTTP that the two clients of the lab use
(the Claude CLI, and the client in engines/step-runner/agents/claude_cli.py), over POST with JSON-RPC and plain JSON
answers: initialize, notifications/initialized (202, no body), ping, tools/list and tools/call. GET and DELETE answer 405.
A request with no `Authorization: Bearer <token>` header answers 401, as Lite does. Any token is accepted, because the
data is test data.

A night is a folder, nights/<night>/, with one file for each tool: <tool>.json. A file maps a key to the text result of
the tool. The key is `<server_name>/<collector_name>` for a call that names a collector, else `<server_name>`, else `_`
for a tool with no server argument. A value that is text is the result as it is, and any other value is written as JSON.
A call with no recording answers a tool result with `isError` true that names the tool and the server, never an empty
result. A tool that tools/list does not hold answers JSON-RPC error -32602.

The night holds one window, in nights/<night>/night.json: `as_of`, `hours_back` and the `query_id` that the two duration
trends answer for. A call to a tool whose input schema has one of those arguments must send the recorded value, or it gets
the same kind of error result, whose text names the window of the night (#227). `as_of` is compared as an instant, so
`2026-01-15T06:00:00Z`, `2026-01-15T06:00:00+00:00` and `2026-01-15T01:00:00-05:00` are one value. Without this a read for
another window would get the answer of this night, and a wiring that reads the wrong window would report "nothing found"
for a night that it did not read.

night.json also holds `captured_at`, the time inside the window when the night's state was read, and the answer of
get_server_config gives it back as its `captured_at`. The morning check takes the read time of the blocked process
threshold from there. A live Lite gives `captured_at` too, but it is the time Lite last connected to the server, not a
time of the night (#603). An answer with no `captured_at` is read at the clock of the check (#471). A recorded get_server_config answer
that holds its own captured_at keeps it. A night whose captured_at is missing, not a time with an offset in the form that
the morning check reads (mc_common.parse_time: 2026-01-15T05:30:00Z, a fraction and an offset such as -05:00 allowed), or
outside the window is refused at start.

The server binds to 127.0.0.1 only, and answers 400 to a request whose Host header is not 127.0.0.1 or localhost, as Lite
does, so an engine that works here also works against Lite. Python 3.10 or later, standard library only.
"""
import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
NIGHTS = HERE / "nights"
DEFAULT_PORT = 5161
DEFAULT_NIGHT = "lab-night-1"
MAX_BODY = 1_000_000
PROTOCOL_VERSION = "2025-03-26"
NO_SERVER = "(no server_name)"
NIGHT_FILE = "night.json"
NIGHT_NAME = re.compile(r"[A-Za-z0-9_.-]+")
ALLOWED_HOSTS = ("127.0.0.1", "localhost")


def load_tools(path=None):
    """The tool definitions of tools/list: a list of {name, description, inputSchema}."""
    return json.loads(Path(path or HERE / "tools.json").read_text(encoding="utf-8"))["tools"]


def check_night_name(night):
    """Raises ValueError unless `night` is a plain folder name under nights/: letters, digits, `_`, `.` and `-`, and not
    `.` or `..`. `--night ../..` would otherwise name a folder that is not a night (#227)."""
    if not isinstance(night, str) or night in (".", "..") or not NIGHT_NAME.fullmatch(night):
        raise ValueError(f"the night {str(night)[:80]!r} is not a plain name of a folder under nights/ "
                         "(letters, digits, _, . and -), and a path is not a name")


def load_night(night, nights_dir=None, tools=None):
    """{tool: {key: recorded result}} for a night folder. Raises ValueError for a night name that is not a plain name, a
    folder that is not there or holds no recording, a file that is not a JSON object, or a file named for a tool that
    tools/list does not hold."""
    check_night_name(night)
    folder = Path(nights_dir or NIGHTS) / night
    if not folder.is_dir():
        raise ValueError(f"there is no night folder {folder}")
    names = {t["name"] for t in (tools if tools is not None else load_tools())}
    recorded = {}
    for path in sorted(folder.glob("*.json")):
        if path.name == NIGHT_FILE:
            continue  # the window of the night, read by load_window
        if path.stem not in names:
            raise ValueError(f"{path.name} is a recording for {path.stem}, which tools/list does not hold")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(f"{path.name} is not JSON: {e}") from None
        if not isinstance(doc, dict):
            raise ValueError(f"{path.name} must be a JSON object that maps a server name to a result")
        recorded[path.stem] = doc
    if not recorded:
        # A folder with no recording would start, say "26 tools" and answer every call with no recording.
        raise ValueError(f"the night folder {folder} holds no recording")
    return recorded


def parse_instant(value):
    """The instant of an ISO 8601 text with an offset, as an aware datetime, or None for anything else. Python 3.10's
    fromisoformat does not take a trailing Z, so it is read as +00:00. A time with no offset is not an instant."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


# The pattern of mc_common.parse_time in engines/morning-check, which reads `captured_at` in the morning check, with the
# offset required. fromisoformat takes more forms from Python 3.11 on, so a check with it starts on texts that the morning
# check reads as an error, and its answer depends on the Python.
READ_TIME = re.compile(r"(\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)")


def parse_read_time(value):
    """The instant of a `captured_at` text as an aware UTC datetime, or None for anything else. It reads what
    mc_common.parse_time(text, require_offset=True) reads, the same way: the text is stripped, the fraction is cut to 6
    digits, hour 24 is refused, and a time with no UTC value is refused. So the replay starts only on a read time that the
    morning check reads, with one answer on every Python. The offset is required because night.json is authored, and a time
    with no offset is UTC on one machine and local time on another."""
    if not isinstance(value, str):
        return None
    m = READ_TIME.fullmatch(value.strip())
    if not m:
        return None
    base, fraction, offset = m.groups()
    fraction = "." + fraction[:6].ljust(6, "0") if fraction else ""
    try:
        return datetime.fromisoformat(base + fraction + ("+00:00" if offset == "Z" else offset)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def load_window(night, nights_dir=None):
    """The window of a night, from nights/<night>/night.json: {as_of (an aware datetime), as_of_text, hours_back,
    query_id, captured_at_text}. Raises ValueError when the file is missing or holds anything but a time with an offset
    and two whole numbers, or a captured_at (the time the state was read) that is not a time with an offset inside the
    window. The replay refuses such a night at start, as it refuses a bad as_of."""
    check_night_name(night)
    path = Path(nights_dir or NIGHTS) / night / NIGHT_FILE
    if not path.is_file():
        raise ValueError(f"night {night} has no {NIGHT_FILE}, which holds its as_of, hours_back, query_id and captured_at")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"{NIGHT_FILE} is not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{NIGHT_FILE} must be a JSON object")
    as_of = parse_instant(doc.get("as_of"))
    if as_of is None:
        raise ValueError(f"{NIGHT_FILE} needs an as_of that is an ISO 8601 time with an offset")
    for key in ("hours_back", "query_id"):
        if isinstance(doc.get(key), bool) or not isinstance(doc.get(key), int):
            raise ValueError(f"{NIGHT_FILE} needs a {key} that is a whole number")
    return {"as_of": as_of, "as_of_text": doc["as_of"], "hours_back": doc["hours_back"], "query_id": doc["query_id"],
            "captured_at_text": read_time_of(doc, as_of)}


def read_time_of(doc, as_of):
    """`captured_at` of night.json, the time the night's state was read, which get_server_config gives back. It must be a
    time with an offset inside the window of the night, the start and as_of included: the morning check refuses a state
    read before the window, and one read after it is the case of a rerun on a later day (#471), not a recorded night. It is
    read by parse_read_time, as the morning check reads it."""
    captured_at = parse_read_time(doc.get("captured_at"))
    if captured_at is None:
        raise ValueError(f"{NIGHT_FILE} needs a captured_at that is an ISO 8601 time with an offset: the time the night's "
                         "state was read, which get_server_config gives back")
    if not as_of - timedelta(hours=doc["hours_back"]) <= captured_at <= as_of:
        raise ValueError(f"{NIGHT_FILE} needs a captured_at inside the window of the night (the {doc['hours_back']} hours "
                         f"to as_of {doc['as_of']}): a state read outside it does not stand for the night")
    return doc["captured_at"]


def host_ok(header):
    """True for a Host header of 127.0.0.1 or localhost, with or without a port of ASCII digits. Lite answers 400 to any
    other Host. A digit outside ASCII (an Arabic-Indic or a full-width digit) is not a port: `str.isdigit` alone takes it."""
    name, colon, port = (header or "").strip().lower().partition(":")
    return name in ALLOWED_HOSTS and (not colon or (port.isascii() and port.isdigit()))


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class Replay:
    """The answers of one night. `handle` takes one parsed JSON-RPC request and returns the response dict, or None for a
    notification."""

    def __init__(self, night, nights_dir=None, tools=None):
        self.night = night
        self.tools = tools if tools is not None else load_tools()
        self.recorded = load_night(night, nights_dir, self.tools)
        self.window = load_window(night, nights_dir)

    def lookup(self, name, arguments):
        """(text, server) of the recording for this call, or (None, server) when there is none."""
        server = arguments.get("server_name")
        server = server if isinstance(server, str) else None
        collector = arguments.get("collector_name")
        table = self.recorded.get(name, {})
        # The keys are built from these two texts, with a `/` between them. A `/` in either would let the key of a
        # collector answer for a server alone (a server_name of `lab-a/deadlocks`), so it has no recording (#227).
        if (server is not None and "/" in server) or (isinstance(collector, str) and "/" in collector):
            return None, server
        keys = []
        if server is not None and isinstance(collector, str):
            keys.append(f"{server}/{collector}")
        keys.append(server if server is not None else "_")
        for key in keys:
            if key in table:
                value = table[key]
                return (value if isinstance(value, str) else json.dumps(value)), server
        return None, server

    def wrong_window(self, name, arguments):
        """The text that says what the night holds, for a call that sends another window or another query_id than the one
        recorded, else None. Only a tool whose input schema has the argument is checked, and an argument that is missing
        is another window: Lite reads a missing as_of as now, which is not this night (#227)."""
        properties = next(t for t in self.tools if t["name"] == name).get("inputSchema", {}).get("properties", {})
        window, parts = self.window, []
        hours = arguments.get("hours_back")
        as_of_wrong = "as_of" in properties and parse_instant(arguments.get("as_of")) != window["as_of"]
        hours_wrong = "hours_back" in properties and (isinstance(hours, bool) or hours != window["hours_back"])
        if as_of_wrong or hours_wrong:
            parts.append(f"the night holds one window, as_of {window['as_of_text']} with hours_back {window['hours_back']}, "
                         "so ask again with that window")
        query_id = arguments.get("query_id")
        if "query_id" in properties and (isinstance(query_id, bool) or query_id != window["query_id"]):
            parts.append(f"the night holds the trend of query_id {window['query_id']} only, so ask again with that query_id")
        return ". ".join(parts) or None

    def call(self, request_id, params):
        name = params.get("name")
        if not isinstance(name, str) or name not in {t["name"] for t in self.tools}:
            return rpc_error(request_id, -32602, f"unknown tool: {str(name)[:80]}")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return rpc_error(request_id, -32602, f"the arguments of {name} must be an object")
        text, server = self.lookup(name, arguments)
        if text is None:
            text = f"no recording of {name} for server {server if server is not None else NO_SERVER} in night {self.night}"
            result = {"content": [{"type": "text", "text": text}], "isError": True}
        elif (why := self.wrong_window(name, arguments)) is not None:
            text = f"no recording of {name} for server {server if server is not None else NO_SERVER} in night {self.night}: {why}"
            result = {"content": [{"type": "text", "text": text}], "isError": True}
        else:
            result = {"content": [{"type": "text", "text": self.with_read_time(name, text)}], "isError": False}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def with_read_time(self, name, text):
        """The answer of get_server_config with `captured_at` of night.json, the time the night's state was read. A live
        Lite gives `captured_at` as the time it last connected, not a time of the night (#603), and an answer with none is
        read at the clock of the morning check, so a replay run on a later day would read the state as read after the
        window (#471). An answer that holds its own `captured_at` is given as recorded: that is the
        time its state was read, and the morning check judges it, so a recorded read after the window reads as late, never as
        one inside it. Any other answer, and one that is not a JSON object or holds a `status` that is not null, is given as
        it is: the morning check reads a null `status` as data (controls.read_doc), so such an answer gets the read time."""
        if name != "get_server_config":
            return text
        try:
            doc = json.loads(text)
        except ValueError:
            return text
        if not isinstance(doc, dict) or doc.get("status") is not None or "captured_at" in doc:
            return text
        return json.dumps({**doc, "captured_at": self.window["captured_at_text"]})

    def handle(self, request):
        if isinstance(request, dict) and isinstance(request.get("id"), (list, dict)):
            # The answer echoes the id, and on Python 3.10 and 3.11 an id that nests just under the recursion limit parses and then
            # cannot be written back, which dropped the connection. Only a list or an object is refused: any other id, true, false
            # and the non-finite numbers the parser reads included, is echoed as it came, except an integer that the parser refuses
            # for its length (more than 4300 digits (4300 by default)), which gets 400 and -32700 like any body that is not JSON.
            return rpc_error(None, -32600, "the id must not be a list or an object")
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return rpc_error(request.get("id") if isinstance(request, dict) else None, -32600, "not a JSON-RPC 2.0 request")
        method, request_id = request["method"], request.get("id")
        params = request.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" not in request:
            return None  # a notification, such as notifications/initialized
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": wanted if isinstance(wanted, str) and wanted else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "lite-replay", "version": "1"}}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.tools}}
        if method == "tools/call":
            return self.call(request_id, params)
        return rpc_error(request_id, -32601, f"method not found: {method[:80]}")


def has_bearer(header):
    """True for `Bearer <token>` with a token. Which token it is does not matter."""
    parts = (header or "").split(None, 1)
    return len(parts) == 2 and parts[0].lower() == "bearer" and bool(parts[1].strip())


class ReplayHandler(BaseHTTPRequestHandler):
    """One request. `replay` is set by make_server on a subclass."""

    replay = None

    def _send(self, status, body=None, headers=()):
        data = b"" if body is None else json.dumps(body).encode("utf-8")
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse_method(self):
        self._send(405, None, [("Allow", "POST")])

    do_GET = do_DELETE = do_PUT = _refuse_method

    def _read_body(self):
        """(size, body): size is -1 for a Content-Length that is missing, bad or over MAX_BODY, and the body is then empty."""
        try:
            size = int(self.headers.get("Content-Length") or "")
        except ValueError:
            size = -1
        return size, (self.rfile.read(size) if 0 <= size <= MAX_BODY else b"")

    def parse_request(self):
        """Every method goes through here, so a Host that is not 127.0.0.1 or localhost gets 400 whatever the method is
        (#227). Lite does the same, so an engine that reaches this server as another host name fails here as it would there."""
        if not super().parse_request():
            return False
        if host_ok(self.headers.get("Host")):
            return True
        self._read_body()  # read before the refusal, for the reason given in do_POST
        self._send(400, {"error": "the Host header must be 127.0.0.1 or localhost"})
        return False

    def do_POST(self):
        # The body is read before any refusal. A server that answers 401 and closes with the request body unread makes
        # the socket reset on Windows, and the client then sees a connection abort instead of the 401.
        size, body = self._read_body()
        if not has_bearer(self.headers.get("Authorization")):
            self._send(401, {"error": "a bearer token is required"}, [("WWW-Authenticate", "Bearer")])
            return
        if not 0 <= size <= MAX_BODY:
            self._send(400, rpc_error(None, -32600, "the request needs a Content-Length of at most 1000000"))
            return
        try:
            request = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):  # a body nested past the recursion limit is refused like any other bad JSON
            self._send(400, rpc_error(None, -32700, "the request is not JSON"))
            return
        response = self.replay.handle(request)
        if response is None:
            self._send(202)
        else:
            self._send(200, response)

    def log_message(self, fmt, *args):
        pass  # the log would hold the paths of calls, and nothing reads it


def make_server(replay, port=0, handler=ReplayHandler):
    """A ThreadingHTTPServer on 127.0.0.1 that answers from `replay`. Port 0 picks a free one."""
    return ThreadingHTTPServer(("127.0.0.1", port), type("Handler", (handler,), {"replay": replay}))


def main(argv=None):
    parser = argparse.ArgumentParser(description="A recorded Lite for the morning check. Test data only.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--night", default=DEFAULT_NIGHT)
    args = parser.parse_args(argv)
    try:
        replay = Replay(args.night)
        server = make_server(replay, args.port)
    except (ValueError, OSError) as e:
        print(f"lite-replay: {e}", file=sys.stderr)
        return 2
    print(f"lite-replay: night {args.night}, {len(replay.tools)} tools, listening on http://127.0.0.1:{server.server_address[1]}/ "
          "(test data only)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
