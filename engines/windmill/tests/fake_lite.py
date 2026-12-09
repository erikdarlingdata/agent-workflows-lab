"""A stand-in for Lite's MCP server, for runs of the Windmill wiring with no Lite test server. Test values only.

It answers the Lite tools of the morning check from one made-up night: the window that ends at --window-end, three made-up
servers, and runs of every collector every 5 minutes. It is not a copy of Lite and not a recording. It holds no logic of the
morning check: it only hands over fixed answers, the way a recorded night would.

    fixture-a   passes the gate. Two blocked process reports (a finding), one Query Store regression with its whole text
                (a finding that can get a fix request), and no deadlocks.
    fixture-b   passes the gate and is quiet: every read is empty.
    fixture-c   fails the gate: its blocked process collector stopped three hours before the window end.

A tool that has no answer here gets a JSON-RPC error that names the tool, never an empty answer. tools/list gives every
tool of components/investigation-step/tools.json too, so the agent step's tool check passes.

    python fake_lite.py --port <port> --token-file <file> [--window-end 2026-12-05T06:00:00Z] [--calls <calls.jsonl>]

It listens on 127.0.0.1 only. Every request needs "Authorization: Bearer <the text of the token file>", or it gets 401.
"""
import argparse
import hmac
import json
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
COLLECTORS = ["blocked_process_report", "dmv_blocking_snapshot", "deadlocks", "query_store"]
SERVERS = ["fixture-a", "fixture-b", "fixture-c"]
COPY_OF = "StackOverflow2013"
QUERY_TEXT = ("SELECT TOP (10) p.Id, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 "
              "ORDER BY p.Score DESC;")
EXTRA_TOOLS = ["get_collection_log", "get_collector_schedules", "get_server_config", "get_query_store_health"]


def lite_time(moment):
    """Lite writes run times in UTC with seven digits of fraction and no Z."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.0000000")


def z(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_z(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


class Night:
    def __init__(self, window_end):
        self.end = parse_z(window_end)
        self.start = self.end - timedelta(hours=12)
        self.store_start = self.end - timedelta(days=30)

    def runs(self, server, collector, as_of, hours_back):
        """Every 5 minutes, 2 minutes after the mark, from 13 hours before the window end up to as_of."""
        stop_at = as_of
        if server == "fixture-c" and collector == "blocked_process_report":
            stop_at = min(as_of, self.end - timedelta(hours=3))
        first = self.end - timedelta(hours=13) + timedelta(minutes=2)
        out = []
        moment = first
        since = as_of - timedelta(hours=hours_back)
        while moment <= stop_at:
            if moment >= since:
                out.append(moment)
            moment += timedelta(minutes=5)
        out.reverse()
        return out

    def collection_log(self, args):
        server, collector = args.get("server_name"), args.get("collector_name")
        as_of = parse_z(args.get("as_of") or z(self.end))
        hours_back = int(args.get("hours_back") or 12)
        runs = [{"collector": collector, "collection_time": lite_time(m), "duration_ms": 90, "rows_collected": 0,
                 "status": "SUCCESS", "error_message": None} for m in self.runs(server, collector, as_of, hours_back)]
        answer = {"server": server, "collector_name": collector, "hours_back": hours_back,
                  "effective_start": lite_time(self.store_start) + "Z", "window_truncated": False, "truncated": False,
                  "order": "collection_time_desc", "run_count": len(runs), "runs": runs}
        if runs:
            answer["newest_returned_collection_time"] = runs[0]["collection_time"] + "Z"
            answer["oldest_returned_collection_time"] = runs[-1]["collection_time"] + "Z"
        return answer

    def schedules(self, args):
        return {"status": "empty", "collector": args.get("collector_name"), "server": args.get("server_name"),
                "overrides": [], "server_schedules": [{"server": args.get("server_name"), "schedule": "default"}],
                "code_default": {"enabled": True, "frequency_minutes": 5, "retention_days": 30}}

    def empty(self, what):
        return {"status": "empty", "message": f"No {what} found in this window.",
                "hints": {"effective_start": z(self.store_start), "window_truncated": False, "truncation_note": None}}

    def blocking(self, args):
        server = args.get("server_name")
        if server != "fixture-a":
            return self.empty("blocked process reports")
        reports = [
            {"event_time": z(self.end - timedelta(hours=4, minutes=10)), "database_name": COPY_OF, "wait_time_ms": 41250,
             "wait_resource": "KEY: 5:72057594045595648 (8194443284a0)", "blocked_spid": 61, "blocking_spid": 58},
            {"event_time": z(self.end - timedelta(hours=4, minutes=9)), "database_name": COPY_OF, "wait_time_ms": 61875,
             "wait_resource": "KEY: 5:72057594045595648 (8194443284a0)", "blocked_spid": 61, "blocking_spid": 58},
        ]
        return {"server": server, "hours_back": args.get("hours_back"), "reports_returned": len(reports),
                "truncated": False, "reports": reports, "effective_start": z(self.store_start), "window_truncated": False}

    def deadlocks(self, args):
        return self.empty("deadlocks")

    def regressions(self, args):
        server = args.get("server_name")
        if server != "fixture-a":
            return self.empty("Query Store regressions")
        full = bool(args.get("full_text"))
        row = {"database_name": COPY_OF, "query_id": 4242, "plan_count": 2,
               "query_text": QUERY_TEXT if full else QUERY_TEXT[:240], "query_text_truncated": False,
               "baseline_avg_cpu_ms": 620, "recent_avg_cpu_ms": 4180, "recent_executions": 1733,
               "cpu_increase_percent": 574, "regression_reason": "cost"}
        return {"server": server, "hours_back": args.get("hours_back"), "regressions_returned": 1, "truncated": False,
                "regressions": [row], "effective_start": z(self.store_start), "window_truncated": False}

    def server_config(self, args):
        return {"server": args.get("server_name"), "settings": [
            {"name": "blocked process threshold (s)", "value_configured": 5, "value_in_use": 5, "values_match": True}]}

    def query_store_health(self, args):
        return {"server": args.get("server_name"), "captured_at": z(self.end - timedelta(minutes=30)), "databases": [
            {"database_name": COPY_OF, "actual_state": "READ_WRITE", "desired_state": "READ_WRITE",
             "state_matches_desired": True}]}

    def list_servers(self, args):
        return {"servers": [{"server_name": s, "display_name": None, "status": "online"} for s in SERVERS]}

    def answer(self, name, args):
        table = {
            "list_servers": self.list_servers,
            "get_collector_schedules": self.schedules,
            "get_collection_log": self.collection_log,
            "get_blocked_process_reports": self.blocking,
            "get_deadlocks": self.deadlocks,
            "get_query_store_regressions": self.regressions,
            "get_server_config": self.server_config,
            "get_query_store_health": self.query_store_health,
        }
        if name not in table:
            return None
        server = args.get("server_name")
        if name != "list_servers" and server not in SERVERS:
            return {"status": "error", "message": f"no server named {server}"}
        return table[name](args)


def tool_names():
    listed = json.loads((REPO / "components" / "investigation-step" / "tools.json").read_text(encoding="utf-8"))["tools"]
    return sorted(set(listed) | set(EXTRA_TOOLS))


def make_handler(night, token, calls_path):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, doc):
            body = json.dumps(doc).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            given = self.headers.get("Authorization") or ""
            if not hmac.compare_digest(given.encode(), ("Bearer " + token).encode()):
                self._send(401, {"error": "unauthorized"})
                return
            try:
                req = json.loads(raw)
            except ValueError:
                self._send(400, {"error": "not JSON"})
                return
            rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
            if method == "tools/list":
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": n} for n in tool_names()]}})
                return
            if method != "tools/call":
                self._send(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"no method {method}"}})
                return
            name, args = params.get("name"), params.get("arguments") or {}
            if calls_path:
                with open(calls_path, "a", encoding="utf-8") as log:
                    log.write(json.dumps({"tool": name, "arguments": args}) + "\n")
            answer = night.answer(name, args)
            if answer is None:
                self._send(200, {"jsonrpc": "2.0", "id": rid,
                                 "error": {"code": -32602, "message": f"the fixture night has no answer for the tool {name}"}})
                return
            self._send(200, {"jsonrpc": "2.0", "id": rid,
                             "result": {"content": [{"type": "text", "text": json.dumps(answer)}], "isError": False}})

        def log_message(self, fmt, *args):
            pass

    return Handler


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--window-end", default="2026-12-05T06:00:00Z")
    p.add_argument("--calls", help="append one JSON line for each tool call to this file")
    a = p.parse_args(argv)
    token = Path(a.token_file).read_text(encoding="utf-8").strip()
    if not token:
        sys.exit("the token file is empty")
    server = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(Night(a.window_end), token, a.calls))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
