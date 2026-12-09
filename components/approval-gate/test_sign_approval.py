"""Tests for sign_approval.py. Run: python components/approval-gate/test_sign_approval.py

The signer runs with a fake `openssl` first on PATH (fake_openssl.py), and a local HTTP server on
127.0.0.1 takes the POST. Two kinds of test:

1. Scenarios. Each pins the exact exit code, the exact refusal reasons and what reached the server
   and the fake openssl. They cover the claims and the header, a tampered file, a changed `shows`,
   an unencrypted key, and that the token never reaches standard output or standard error.
   One more test signs for real with a throwaway encrypted key and verifies the signature with
   `openssl dgst -sha256 -verify`. It is skipped, with a message, when openssl is missing.
2. Planted defects, one at a time. Each breaks one rule of the signer. The test fails if a
   planted defect passes every scenario, because scenarios that pass a broken signer prove nothing.
"""
import base64
import contextlib
import copy
import hashlib
import http.server
import io
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import approval_gate  # noqa: E402
import sign_approval  # noqa: E402

FAKE = os.path.join(HERE, "fake_openssl.py")
SIGNER = os.path.join(HERE, "sign_approval.py")
REAL_OPENSSL = shutil.which("openssl")
APPROVER = "dba.on.call"
EXPIRES_AT = "2026-01-14T09:10:00Z"
EXP = int(datetime(2026, 1, 14, 9, 10, tzinfo=timezone.utc).timestamp())
ENCRYPTED_KEY = "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIFHDBOBgkqhkiG9w0BBQ0wQTApBgkqhkiG9w0BBQwwHAQI\n-----END ENCRYPTED PRIVATE KEY-----\n"

STATE = {}


def setUpModule():
    folder = tempfile.mkdtemp(prefix="sign-approval-test-")
    STATE["folder"] = folder
    STATE["bin"] = os.path.join(folder, "bin")
    STATE["empty"] = os.path.join(folder, "empty")
    os.mkdir(STATE["bin"])
    os.mkdir(STATE["empty"])
    if os.name == "nt":
        wrapper = os.path.join(STATE["bin"], "openssl.cmd")
        text = f'@echo off\r\n"{sys.executable}" "{FAKE}" %*\r\n'
    else:
        wrapper = os.path.join(STATE["bin"], "openssl")
        text = f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n'
    with open(wrapper, "w", newline="") as f:
        f.write(text)
    os.chmod(wrapper, os.stat(wrapper).st_mode | stat.S_IXUSR)
    STATE["keys"] = {}
    for name, text in (
        ("encrypted", ENCRYPTED_KEY),
        ("plain", "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\n"),
        ("legacy", "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n-----END RSA PRIVATE KEY-----\n"),
        ("garbage", "not a key\n"),
        ("empty", ""),
        ("later", "-----BEGIN PRIVATE KEY-----\n-----BEGIN ENCRYPTED PRIVATE KEY-----\n"),
    ):
        path = os.path.join(folder, f"{name}.pem")
        with open(path, "w", newline="") as f:
            f.write(text)
        STATE["keys"][name] = path
    STATE["keys"]["missing"] = os.path.join(folder, "missing.pem")

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append({"path": self.path, "authorization": self.headers.get("Authorization"), "body": body})
            if self.path.startswith("/redirect"):
                self.send_response(int(self.path.rpartition("/")[2] or 302) if self.path != "/redirect" else 302)
                self.send_header("Location", "/leak")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 403 if self.path == "/forbidden" else 200
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):  # what a followed redirect turns the POST into
            hits.append({"path": self.path, "authorization": self.headers.get("Authorization"), "body": b"", "method": "GET"})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    STATE["server"] = server
    STATE["hits"] = hits
    STATE["base"] = f"http://127.0.0.1:{server.server_address[1]}"
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    STATE["closed"] = f"http://127.0.0.1:{closed.getsockname()[1]}/ok"
    closed.close()


def tearDownModule():
    STATE["server"].shutdown()
    STATE["server"].server_close()
    shutil.rmtree(STATE["folder"], ignore_errors=True)


def action(statement):
    return {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": statement}}


def approval_file(statements=("SELECT 1;", "SELECT 2;"), path="/ok"):
    requests = []
    for statement in statements:
        built = approval_gate.request({
            "action": action(statement), "run_key": "morning-check:2026-01-14", "approvers": [APPROVER],
            "expires_in_minutes": 120, "now": "2026-01-14T07:10:00Z", "resume_url": STATE["base"] + path,
        })
        requests.append({
            "request_id": built["request"]["request_id"], "payload_hash": built["request"]["payload_hash"],
            "action": built["request"]["action"], "shows": built["shows"],
        })
    return {
        "run_key": "morning-check:2026-01-14", "resume_url": STATE["base"] + path, "expires_at": EXPIRES_AT,
        "requests": requests,
    }


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def run_signer(document, typed, *, key="encrypted", approver=APPROVER, openssl="fake", extra_env=None, raw=None):
    """One run in this process. Returns what the approver, the server and openssl saw."""
    folder = STATE["folder"]
    file_path = os.path.join(folder, "run.approval.json")
    if raw is not None:
        with open(file_path, "wb") as f:
            f.write(raw)
    elif document is not None:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(document, f)
    elif os.path.exists(file_path):
        os.remove(file_path)
    log = os.path.join(folder, "openssl.log")
    if os.path.exists(log):
        os.remove(log)
    STATE["hits"].clear()
    env = {
        "PATH": (STATE["empty"] if openssl == "missing" else STATE["bin"] + os.pathsep + os.environ["PATH"]),
        "FAKE_OPENSSL_LOG": log,
        "FAKE_OPENSSL_FAIL": "1" if openssl == "fail" else "",
    }
    env.update(extra_env or {})
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = sign_approval.main(
                ["sign_approval.py", file_path, "--approver", approver, "--key", STATE["keys"].get(key, key)],
                io.StringIO(typed), out, err,
            )
        except Exception as problem:  # a crash is a result of its own, so the scenario that met it names it
            code = f"crashed with {problem.__class__.__name__}"
    calls = []
    if os.path.exists(log):
        with open(log, encoding="utf-8") as f:
            calls = [json.loads(line) for line in f if line.strip()]
    return {"code": code, "stdout": out.getvalue(), "stderr": err.getvalue(), "hits": list(STATE["hits"]), "calls": calls}


def token_of(result):
    """The token that reached the server, split. None when none did."""
    if len(result["hits"]) != 1 or not (result["hits"][0]["authorization"] or "").startswith("Bearer "):
        return None
    token = result["hits"][0]["authorization"][len("Bearer "):]
    head, claims, signature = token.split(".")
    return {
        "token": token, "header": json.loads(b64url_decode(head)), "claims": json.loads(b64url_decode(claims)),
        "signature": b64url_decode(signature), "signing_input": (head + "." + claims).encode("ascii"),
    }


def want_claims(*decisions, document=None):
    """The claims the signer must send, without iat and jti. decisions are (index, word)."""
    document = document or approval_file()
    return {
        "iss": "agent-workflows-lab", "sub": APPROVER, "aud": document["resume_url"], "exp": EXP,
        "decisions": [
            {"request_id": document["requests"][i]["request_id"], "payload_hash": document["requests"][i]["payload_hash"], "decision": word}
            for i, word in decisions
        ],
    }


PLAIN_HTTP = "resume_url is a plain http link to a host other than 127.0.0.1, ::1 or localhost"
FAKE_BLOCK = (
    "\nExactly this payload:\nSELECT 1;\nPayload hash: 0123456789ab\n"
    "Answer by 2026-01-14T09:10:00Z. If nobody answers by then, nothing happens."
)
DROP = {"statement": "DROP TABLE dbo.Posts;"}
# What each forged action does to a terminal: hides the real text, replaces a line, or reorders or splits it.
FORGERIES = (
    ("a fake block then ESC [8m in the target", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy" + FAKE_BLOCK + "\x1b[8m", "payload": DROP}),
    ("a CR and a fake Kind line in the kind", {
        "kind": "run_sql_on_copy\rKind: read_only_check", "target": "StackOverflow2013 copy", "payload": DROP}),
    ("U+202E in a payload string", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "DROP TABLE dbo.Posts;\u202e"}}),
    ("U+2028 in a payload string", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;\u2028Payload hash: 0123456789ab"}}),
    ("a fake block with newlines only in the target", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy" + FAKE_BLOCK, "payload": DROP}),
)


def forged_file(forged_action):
    """A file whose hash, request_id and shows are honest for an action that approval_gate.request refuses."""
    document = approval_file(statements=("SELECT 1;",))
    run_key = document["run_key"]
    digest = approval_gate.payload_hash(forged_action)
    request_id = approval_gate.request_id_for(run_key, digest)
    expires_at = approval_gate.parse_time(document["expires_at"], "expires_at", [])
    document["requests"] = [{
        "request_id": request_id, "payload_hash": digest, "action": forged_action,
        "shows": approval_gate.shows_text(request_id, forged_action, digest, expires_at),
    }]
    return document


def refusal(result, reasons):
    """Refused: exit 1, the exact reasons, nothing shown, nothing signed, nothing sent."""
    want_err = "".join(f"refused: {reason}\n" for reason in reasons)
    ok = result["code"] == 1 and result["stderr"] == want_err and result["hits"] == [] and result["calls"] == []
    return ok


def scenario_problems(stop_early=False):
    """Every scenario. A planted defect needs one failing scenario, so stop_early stops at the first section that fails."""
    problems = []
    document = approval_file()
    first, second = document["requests"]

    # The happy path: the claims, the header, the signature input, what is shown and what is printed.
    result = run_signer(document, "approve\nreject\n")
    token = token_of(result)
    if result["code"] != 0 or result["stderr"] != "" or not result["stdout"].endswith("HTTP 200\n"):
        problems.append(f"signed: exit {result['code']}, stderr {result['stderr']!r}, stdout ends {result['stdout'][-20:]!r}")
    if token is None:
        problems.append("signed: no token reached the server")
        return problems
    if token["header"] != {"alg": "RS256", "typ": "JWT"}:
        problems.append(f"signed: the header is {token['header']}")
    claims = dict(token["claims"])
    iat, jti = claims.pop("iat", None), claims.pop("jti", None)
    if claims != want_claims((0, "approve"), (1, "reject")):
        problems.append(f"signed: the claims are {claims}")
    if not isinstance(iat, int) or abs(iat - datetime.now(timezone.utc).timestamp()) > 300:
        problems.append(f"signed: iat is {iat!r}")
    if not isinstance(jti, str) or len(jti) < 16:
        problems.append(f"signed: jti is {jti!r}")
    if result["hits"][0]["path"] != "/ok":
        problems.append(f"signed: posted to {result['hits'][0]['path']}")
    try:
        body = json.loads(result["hits"][0]["body"])
    except ValueError:
        body = None
    if body != {"token": token["token"]}:
        problems.append("signed: the POST body is not {\"token\": <the token of the Authorization header>}")
    for number, entry in enumerate(document["requests"], 1):
        if entry["shows"] not in result["stdout"] or f"Request {number} of 2" not in result["stdout"]:
            problems.append(f"signed: the approver did not see request {number}")
    if len(result["calls"]) != 1 or result["calls"][0]["args"] != ["dgst", "-sha256", "-sign", STATE["keys"]["encrypted"]]:
        problems.append(f"signed: openssl was called as {[c['args'] for c in result['calls']]}")
    elif base64.b64decode(result["calls"][0]["stdin"]) != token["signing_input"]:
        problems.append("signed: openssl was not given header.payload")
    if token["signature"] != b"fake-signature:" + hashlib.sha256(token["signing_input"]).digest():
        problems.append("signed: the token's signature is not the one openssl gave")
    if token["token"] in result["stdout"] or token["token"] in result["stderr"] or token["signature"].hex() in result["stdout"]:
        problems.append("signed: the token reached the output")
    if any(piece in result["stdout"] + result["stderr"] for piece in token["token"].split(".")[1:]):
        problems.append("signed: a part of the token reached the output")

    again = token_of(run_signer(document, "approve\nreject\n"))
    if again is None or again["claims"]["jti"] == token["claims"]["jti"]:
        problems.append("two runs gave the same jti")

    if problems and stop_early:
        return problems
    # A skip is not a decision. All skipped sends nothing.
    result = run_signer(document, "skip\napprove\n")
    token = token_of(result)
    got = dict(token["claims"]) if token else None
    if got:
        got.pop("iat"), got.pop("jti")
    if got != want_claims((1, "approve")):
        problems.append(f"skip then approve: {got}")
    result = run_signer(document, "reject\nskip\n")
    token = token_of(result)
    got = dict(token["claims"]) if token else None
    if got:
        got.pop("iat"), got.pop("jti")
    if got != want_claims((0, "reject")):
        problems.append(f"reject then skip: {got}")
    result = run_signer(document, "skip\nskip\n")
    if (result["code"], result["stdout"].endswith("Every request was skipped. Nothing was signed or sent.\n"),
            result["hits"], result["calls"], result["stderr"]) != (0, True, [], [], ""):
        problems.append(f"all skipped: {result['code']}, {result['stdout'][-60:]!r}, {result['hits']}, {result['calls']}")

    if problems and stop_early:
        return problems
    # Only the three words count, typed in full. Anything else asks again.
    result = run_signer(document, "\nyes\nApprove\n a\nreject\nskip\n")
    token = token_of(result)
    got = dict(token["claims"]) if token else None
    if got:
        got.pop("iat"), got.pop("jti")
    if got != want_claims((0, "reject")) or result["stdout"].count("Type approve, reject or skip.\n") != 4:
        problems.append(f"answers that are not a word: {got}, asked again {result['stdout'].count('Type approve, reject or skip.')} times")
    result = run_signer(document, "approve\n")
    if not refusal(result, ["no answer was typed, so nothing was signed or sent"]):
        problems.append(f"input ends before every answer: {result['code']}, {result['stderr']!r}, hits {len(result['hits'])}")
    result = run_signer(document, "")
    if not refusal(result, ["no answer was typed, so nothing was signed or sent"]):
        problems.append(f"no input: {result['code']}, {result['stderr']!r}")

    if problems and stop_early:
        return problems
    # A changed file is refused whole, before anything is shown.
    def edit(change, base=None):
        value = copy.deepcopy(base or document)
        change(value)
        return value

    h = "the payload_hash is not the hash of its action"
    i = "the request_id is not the one built from the run key and the action"
    s = "shows is not the text built from its action"

    def action_edited(v):
        v["requests"][0]["action"]["payload"]["statement"] = "DROP TABLE dbo.Posts;"

    def action_edited_in_second(v):
        v["requests"][1]["action"]["payload"]["statement"] = "DROP TABLE dbo.Posts;"

    def hash_edited(v):
        v["requests"][0]["payload_hash"] = "0" * 64

    def id_edited(v):
        v["requests"][0]["request_id"] = "0" * 16

    def shows_edited(v):
        v["requests"][0]["shows"] = v["requests"][0]["shows"].replace("SELECT 1;", "SELECT 0;")

    def deadline_edited(v):
        v["requests"][0]["shows"] = v["requests"][0]["shows"].replace("09:10:00Z", "23:10:00Z")

    def hash_shown_edited(v):
        v["requests"][0]["shows"] = v["requests"][0]["shows"].replace("Payload hash: ", "Payload hash: 0")

    def shows_hides_a_line(v):
        lines = v["requests"][0]["shows"].split("\n")
        v["requests"][0]["shows"] = "\n".join(lines[:3] + lines[4:])

    def expires_edited(v):
        v["expires_at"] = "2026-01-14T23:10:00Z"

    def run_key_edited(v):
        v["run_key"] = "morning-check:2026-01-13"

    def duplicated(v):
        v["requests"][1] = copy.deepcopy(v["requests"][0])

    for label, change, reasons in (
        ("an action edited", action_edited, [f"request 1: {h}", f"request 1: {i}", f"request 1: {s}"]),
        ("an action edited in the second request", action_edited_in_second, [f"request 2: {h}", f"request 2: {i}", f"request 2: {s}"]),
        ("a payload_hash edited", hash_edited, [f"request 1: {h}"]),
        ("a request_id edited", id_edited, [f"request 1: {i}"]),
        ("a shows text edited", shows_edited, [f"request 1: {s}"]),
        ("a deadline in shows edited", deadline_edited, [f"request 1: {s}"]),
        ("the hash shown edited", hash_shown_edited, [f"request 1: {s}"]),
        ("a line of shows removed", shows_hides_a_line, [f"request 1: {s}"]),
        ("expires_at edited", expires_edited, [f"request 1: {s}", f"request 2: {s}"]),
        ("the run_key edited", run_key_edited, [f"request 1: {i}", f"request 1: {s}", f"request 2: {i}", f"request 2: {s}"]),
        ("a request twice", duplicated, ["two requests have the same request_id"]),
    ):
        result = run_signer(edit(change), "approve\napprove\n")
        if not refusal(result, reasons) or result["stdout"] != "":
            problems.append(f"{label}: exit {result['code']}, stderr {result['stderr']!r}, stdout {result['stdout'][:40]!r}, hits {len(result['hits'])}")

    if problems and stop_early:
        return problems
    # An action that holds a control or format character is refused whole, even when its hash, ID and shown text
    # were rebuilt honestly from it, as a file written without approval_gate.request would have them.
    hidden = "request {}: the action holds a control or format character, so the text shown could differ from it"
    for label, forged in FORGERIES:
        result = run_signer(forged_file(forged), "approve\n")
        if not refusal(result, [hidden.format(1)]) or result["stdout"] != "":
            problems.append(f"{label}: exit {result['code']}, stderr {result['stderr']!r}, stdout {result['stdout'][:40]!r}, hits {len(result['hits'])}")
    mixed = approval_file()
    mixed["requests"].append(forged_file(FORGERIES[1][1])["requests"][0])
    result = run_signer(mixed, "approve\napprove\napprove\n")
    if not refusal(result, [hidden.format(3)]) or result["stdout"] != "":
        problems.append(f"a forged third request: exit {result['code']}, stderr {result['stderr']!r}, hits {len(result['hits'])}")

    if problems and stop_early:
        return problems
    # More than the text shown: a key of the action that the approver never sees, a shows with a line added at the
    # end, and a hash in capitals. Each is refused whole.
    extra = approval_gate.extra_keys_reason(["run_as"])
    extra_action = copy.deepcopy(action("SELECT 1;"))
    extra_action["run_as"] = "sa"
    note_action = copy.deepcopy(action("SELECT 1;"))
    note_action["_note"] = "ok"
    kind_action = copy.deepcopy(action("SELECT 1;"))
    kind_action["Kind"] = "x"
    keys_action = copy.deepcopy(action("SELECT 1;"))
    keys_action.update({"kind ": 1, "k\u0456nd": 2, "a_long_key_name_of_the_action": 3})  # a space, a Cyrillic letter, a long name
    false_action = copy.deepcopy(action("SELECT 1;"))
    false_action["dry_run"] = False
    empty_action = copy.deepcopy(action("SELECT 1;"))
    empty_action.update({"notes": "", "tags": [], "opts": {}, "retries": 0})  # each is a value that a filter might skip (#72)
    for label, forged, reasons in (
        ("an action with a run_as key", forged_file(extra_action), [f"request 1: {extra}"]),
        ("an action with a key that starts with an underscore", forged_file(note_action),
         ['request 1: the action holds keys the approver would not see: "_note"']),
        ("an action with Kind next to kind", forged_file(kind_action),
         ['request 1: the action holds keys the approver would not see: "Kind"']),
        # From the second review of PR 52: a key whose value is false is still a key that the hash covers.
        ("an action with an extra key whose value is false", forged_file(false_action),
         ['request 1: the action holds keys the approver would not see: "dry_run"']),
        # From the third review of PR 52 and the review of PR 70 (#72): an empty string, list, object and the integer 0, in one case.
        ("an action with extra keys whose values are an empty string, list and object and 0", forged_file(empty_action),
         ['request 1: the action holds keys the approver would not see: "notes", "opts", "retries", "tags"']),
        # From the review of PR 52: one case with a key of each class that a filter might skip. The reason lists every one.
        ("an action with a kind with a space, a kind with a Cyrillic letter and a long name", forged_file(keys_action),
         ['request 1: the action holds keys the approver would not see: "a_long_key_name_of_the_action", "kind ", "k\\u0456nd"']),
        ("a shows with a line added at the end", edit(lambda v: v["requests"][0].update(
            shows=v["requests"][0]["shows"] + "\nThe approver is the on-call DBA.")), [f"request 1: {s}"]),
        ("a payload_hash in capitals", edit(lambda v: v["requests"][0].update(
            payload_hash=v["requests"][0]["payload_hash"].upper())), [f"request 1: {h}"]),
    ):
        result = run_signer(forged, "approve\napprove\n")
        if not refusal(result, reasons) or result["stdout"] != "":
            problems.append(f"{label}: exit {result['code']}, stderr {result['stderr']!r}, stdout {result['stdout'][:40]!r}, hits {len(result['hits'])}")

    if problems and stop_early:
        return problems
    # A file that is not an approval file at all.
    def drop_top(field):
        def change(v):
            del v[field]
        return change

    def drop_in_first(field):
        def change(v):
            del v["requests"][0][field]
        return change

    def put_top(field, value):
        def change(v):
            v[field] = value
        return change

    def action_without(field):
        def change(v):
            del v["requests"][0]["action"][field]
        return change

    for label, change, reasons in (
        ("no run_key", drop_top("run_key"), ["the approval file has no run_key"]),
        ("no resume_url", drop_top("resume_url"), ["the approval file has no resume_url"]),
        ("no expires_at", drop_top("expires_at"), ["the approval file has no expires_at"]),
        ("no requests", drop_top("requests"), ["the approval file has no requests"]),
        ("a blank run_key", put_top("run_key", ""), ["run_key is not text"]),
        ("a run_key that is a number", put_top("run_key", 7), ["run_key is not text"]),
        ("a resume_url that is not a URL", put_top("resume_url", "the resume link"), ["resume_url is not an http or https URL"]),
        ("a resume_url on another scheme", put_top("resume_url", "file:///etc/passwd"), ["resume_url is not an http or https URL"]),
        ("a resume_url with a space", put_top("resume_url", "http://127.0.0.1/a b"), ["resume_url is not an http or https URL"]),
        ("a resume_url with an IPv6 host that never closes", put_top("resume_url", "http://[::1/ok"), ["resume_url is not an http or https URL"]),
        ("a resume_url with a port that is not a number", put_top("resume_url", "http://127.0.0.1:port/ok"), ["resume_url is not an http or https URL"]),
        ("a resume_url with a port out of range", put_top("resume_url", "http://127.0.0.1:99999/ok"), ["resume_url is not an http or https URL"]),
        ("a resume_url with no host", put_top("resume_url", "https:///ok"), ["resume_url is not an http or https URL"]),
        ("a plain http resume_url to another host", put_top("resume_url", "http://example.test/ok"), [PLAIN_HTTP]),
        ("a plain http resume_url to a look-alike of localhost", put_top("resume_url", "http://localhost.example.test/ok"), [PLAIN_HTTP]),
        ("a plain http resume_url to a look-alike of 127.0.0.1", put_top("resume_url", "http://127.0.0.1.example.test/ok"), [PLAIN_HTTP]),
        ("a plain http resume_url with the loopback name in the user part", put_top("resume_url", "http://localhost@example.test/ok"), [PLAIN_HTTP]),
        ("an expires_at with no zone", put_top("expires_at", "2026-01-14T09:10:00"), ["expires_at has no time zone"]),
        ("an expires_at that is not a time", put_top("expires_at", "after lunch"), ["expires_at is not an ISO 8601 time"]),
        ("an empty requests list", put_top("requests", []), ["requests is not a list with at least one request"]),
        ("requests that is an object", put_top("requests", first), ["requests is not a list with at least one request"]),
        ("a request that is text", put_top("requests", ["approve"]), ["request 1 is not an object"]),
        ("a request with no shows", drop_in_first("shows"), ["request 1 has no shows"]),
        ("a request with no action", drop_in_first("action"), ["request 1 has no action"]),
        ("a request with no request_id or payload_hash", lambda v: (v["requests"][0].pop("request_id"), v["requests"][0].pop("payload_hash")),
         ["request 1 has no request_id", "request 1 has no payload_hash"]),
        ("an action with no target", action_without("target"), ["request 1: the action needs kind, target and payload"]),
        ("an action with no payload", action_without("payload"), ["request 1: the action needs kind, target and payload"]),
    ):
        result = run_signer(edit(change), "approve\napprove\n")
        if not refusal(result, reasons) or result["stdout"] != "":
            problems.append(f"{label}: exit {result['code']}, stderr {result['stderr']!r}, hits {len(result['hits'])}")
    for label, kwargs, reasons in (
        ("a list as the file", {"raw": b"[]"}, ["the approval file is not a JSON object"]),
        ("text that is not JSON", {"raw": b"not json"}, ["the approval file could not be read as JSON: JSONDecodeError"]),
        ("NaN in the file", {"raw": b'{"run_key": NaN}'}, ["the approval file could not be read as JSON: ValueError"]),
        ("no file", {"document": None}, ["the approval file could not be read as JSON: FileNotFoundError"]),
    ):
        result = run_signer(kwargs.get("document"), "approve\n", raw=kwargs.get("raw"))
        if not refusal(result, reasons):
            problems.append(f"{label}: exit {result['code']}, stderr {result['stderr']!r}")

    if problems and stop_early:
        return problems
    # A key that is not an encrypted private key is refused before anything is shown.
    for name, reasons in (
        ("plain", ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]),
        ("legacy", ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]),
        ("garbage", ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]),
        ("empty", ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]),
        ("later", ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]),
        ("missing", ["the key file could not be read: FileNotFoundError"]),
    ):
        result = run_signer(document, "approve\napprove\n", key=name)
        if not refusal(result, reasons) or result["stdout"] != "":
            problems.append(f"the {name} key: exit {result['code']}, stderr {result['stderr']!r}, hits {len(result['hits'])}")

    if problems and stop_early:
        return problems
    # The rest of the setup.
    for label, kwargs, reasons in (
        ("a blank approver", {"approver": "  "}, ["--approver is blank"]),
        ("no openssl on PATH", {"openssl": "missing"}, ["the openssl command was not found on PATH"]),
    ):
        result = run_signer(document, "approve\napprove\n", **kwargs)
        if not refusal(result, reasons) or result["stdout"] != "":
            problems.append(f"{label}: exit {result['code']}, stderr {result['stderr']!r}")
    result = run_signer(document, "approve\napprove\n", openssl="fail")
    if (result["code"], result["stderr"], result["hits"]) != (1, "refused: openssl did not sign, so nothing was sent\n", []):
        problems.append(f"openssl fails: {result['code']}, {result['stderr']!r}, hits {len(result['hits'])}")

    if problems and stop_early:
        return problems
    # What the server says. The token is never printed, and a redirect is never followed.
    result = run_signer(approval_file(path="/forbidden"), "approve\napprove\n")
    token = token_of(result)
    if result["code"] != 1 or not result["stdout"].endswith("HTTP 403\n") or token is None or token["token"] in result["stdout"] + result["stderr"]:
        problems.append(f"a 403: exit {result['code']}, stdout ends {result['stdout'][-12:]!r}")
    result = run_signer(approval_file(path="/redirect"), "approve\napprove\n")
    if result["code"] != 1 or not result["stdout"].endswith("HTTP 302\n") or [h["path"] for h in result["hits"]] != ["/redirect"]:
        problems.append(f"a redirect: exit {result['code']}, stdout ends {result['stdout'][-12:]!r}, paths {[h['path'] for h in result['hits']]}")
    for code in (301, 302, 303, 307, 308):
        result = run_signer(approval_file(path=f"/redirect/{code}"), "approve\napprove\n")
        if result["code"] != 1 or not result["stdout"].endswith(f"HTTP {code}\n") or [h["path"] for h in result["hits"]] != [f"/redirect/{code}"]:
            problems.append(f"a {code} redirect: exit {result['code']}, stdout ends {result['stdout'][-12:]!r}, paths {[h['path'] for h in result['hits']]}")
    for url in ("http://localhost:1/ok", "http://[::1]:1/ok", "http://127.0.0.1:1/ok", "https://example.test:1/ok"):
        if sign_approval.resume_url_problems(url) != []:
            problems.append(f"{url} is refused: {sign_approval.resume_url_problems(url)}")
    if sign_approval.post("http://[::1/ok", "x.y.z") is not None:
        problems.append("a link that urllib cannot use is not reported as unreachable")
    unreachable = approval_file()
    unreachable["resume_url"] = STATE["closed"]
    result = run_signer(unreachable, "approve\napprove\n")
    if (result["code"], result["stdout"].endswith("The resume URL could not be reached.\n"), result["hits"]) != (1, True, []):
        problems.append(f"an unreachable URL: exit {result['code']}, stdout ends {result['stdout'][-40:]!r}")
    return problems


def all_problems(stop_early=False):
    try:
        return scenario_problems(stop_early)
    except Exception as problem:  # a defect that crashes a scenario is found too
        return [f"a scenario crashed: {problem.__class__.__name__}: {problem}"]


# Planted defects. Each breaks one rule of sign_approval.py.

REAL = {name: getattr(sign_approval, name) for name in (
    "request_problems", "file_problems", "resume_url_problems", "key_problems", "build_claims", "sign", "post", "ask", "run",
)}


def dropping(prefix):
    """A file check that never reports a problem that starts with prefix."""
    def check(document):
        problems, expires_at = REAL["file_problems"](document)
        return [p for p in problems if not p.startswith(prefix) and not (prefix in p)], expires_at
    return check


def request_check_without(fragment):
    def check(number, entry, expires_at, run_key):
        return [p for p in REAL["request_problems"](number, entry, expires_at, run_key) if fragment not in p]
    return check


def signs_a_skip(approver, requests, answers, expires_at, now, resume_url):
    claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
    claims["decisions"] = [
        {"request_id": e["request_id"], "payload_hash": e["payload_hash"], "decision": "approve" if w == "skip" else w}
        for e, w in zip(requests, answers)
    ]
    return claims


def claims_with(**changes):
    def build(approver, requests, answers, expires_at, now, resume_url):
        claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
        claims.update(changes)
        return claims
    return build


def claims_with_fixed_jti(approver, requests, answers, expires_at, now, resume_url):
    claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
    claims["jti"] = "0" * 32
    return claims


def claims_with_short_exp(approver, requests, answers, expires_at, now, resume_url):
    claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
    claims["exp"] = claims["iat"] + 3600
    return claims


def claims_with_hash_from_the_action(approver, requests, answers, expires_at, now, resume_url):
    claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
    for d in claims["decisions"]:
        d["payload_hash"] = d["payload_hash"][::-1]
    return claims


def claims_without_aud(approver, requests, answers, expires_at, now, resume_url):
    claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
    del claims["aud"]
    return claims


def claims_with_a_fixed_aud(approver, requests, answers, expires_at, now, resume_url):
    claims = REAL["build_claims"](approver, requests, answers, expires_at, now, resume_url)
    claims["aud"] = "http://127.0.0.1:8080/resume/0"
    return claims


def shows_checked_by_its_start(number, entry, expires_at, run_key):
    """The shows text must only start with the rebuilt text."""
    problems = REAL["request_problems"](number, entry, expires_at, run_key)
    action = entry["action"]
    digest = approval_gate.payload_hash(action)
    rebuilt = approval_gate.shows_text(approval_gate.request_id_for(run_key, digest), action, digest, expires_at)
    if isinstance(entry["shows"], str) and entry["shows"].startswith(rebuilt):
        problems = [p for p in problems if "shows is not" not in p]
    return problems


def hash_compared_without_case(number, entry, expires_at, run_key):
    problems = REAL["request_problems"](number, entry, expires_at, run_key)
    if isinstance(entry["payload_hash"], str) and entry["payload_hash"].lower() == approval_gate.payload_hash(entry["action"]):
        problems = [p for p in problems if "payload_hash is not" not in p]
    return problems


def link_checked_by_pattern_only(resume_url):
    return [] if isinstance(resume_url, str) and sign_approval.URL_PATTERN.match(resume_url) else ["resume_url is not an http or https URL"]


def link_checked_without_the_host(resume_url):
    return [p for p in REAL["resume_url_problems"](resume_url) if "plain http" not in p]


def post_that_lets_a_value_error_out(resume_url, token):
    http = sign_approval.urllib.request.Request(
        resume_url, data=b"{}", method="POST", headers={"Authorization": "Bearer " + token})
    try:
        with sign_approval.opener_for(resume_url).open(http, timeout=60) as response:
            return response.status
    except sign_approval.urllib.error.HTTPError as problem:
        return problem.code
    except (sign_approval.urllib.error.URLError, OSError):
        return None


class FollowsAllButOne(sign_approval.urllib.request.HTTPRedirectHandler):
    """A handler that blocks the 302 it was written for. The base class sends 301, 303, 307 and 308 to its own code."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise sign_approval.urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def sign_with_passin(signing_input, key_path, openssl):
    run = subprocess.run(
        [openssl, "dgst", "-sha256", "-sign", key_path, "-passin", "pass:hunter2"],
        input=signing_input, stdout=subprocess.PIPE,
    )
    return run.stdout or None


def sign_the_wrong_input(signing_input, key_path, openssl):
    return REAL["sign"](signing_input.split(b".")[1], key_path, openssl)


def sign_that_never_fails(signing_input, key_path, openssl):
    return REAL["sign"](signing_input, key_path, openssl) or b"unsigned"


def post_that_prints_the_token(resume_url, token):
    print("sending", token)
    return REAL["post"](resume_url, token)


def post_without_bearer(resume_url, token):
    http = sign_approval.urllib.request.Request(resume_url, data=b"{}", method="POST", headers={"Authorization": token})
    try:
        with sign_approval.opener_for(resume_url).open(http, timeout=60) as response:
            return response.status
    except sign_approval.urllib.error.HTTPError as problem:
        return problem.code


def post_that_hides_a_failure(resume_url, token):
    status = REAL["post"](resume_url, token)
    return 200 if status is None or status >= 400 else status


def post_with_a_body(resume_url, token, body):
    http = sign_approval.urllib.request.Request(
        resume_url, data=body, method="POST", headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with sign_approval.opener_for(resume_url).open(http, timeout=60) as response:
            return response.status
    except sign_approval.urllib.error.HTTPError as problem:
        return problem.code
    except (sign_approval.urllib.error.URLError, OSError, ValueError):
        return None


def post_with_an_empty_body(resume_url, token):
    return post_with_a_body(resume_url, token, b"{}")


def post_with_bearer_in_the_body(resume_url, token):
    return post_with_a_body(resume_url, token, json.dumps({"token": "Bearer " + token}).encode("ascii"))


def ask_that_treats_the_end_as_a_skip(stdin, stdout):
    word = REAL["ask"](stdin, stdout)
    return "skip" if word is None else word


def ask_that_approves_unless_told_otherwise(stdin, stdout):
    stdout.write("approve, reject or skip? ")
    line = stdin.readline()
    if line == "":
        return None
    word = line.strip().lower()
    return word if word in ("reject", "skip") else "approve"


def ask_that_is_not_case_exact(stdin, stdout):
    while True:
        stdout.write("approve, reject or skip? ")
        line = stdin.readline()
        if line == "":
            return None
        word = line.strip().lower()
        if word and "approve".startswith(word) or "reject".startswith(word) or "skip".startswith(word):
            return "approve" if "approve".startswith(word) else ("reject" if "reject".startswith(word) else "skip")
        stdout.write("Type approve, reject or skip.\n")


def key_check_that_reads_the_whole_file(path):
    try:
        with open(path, "rb") as f:
            text = f.read().decode("ascii", errors="replace")
    except OSError as problem:
        return [f"the key file could not be read: {problem.__class__.__name__}"]
    return [] if "ENCRYPTED PRIVATE KEY" in text else ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]


class FollowsRedirects(sign_approval.urllib.request.HTTPRedirectHandler):
    pass


def no_approver_check(*args):
    return []


def no_openssl(*args):
    return "openssl-that-is-not-installed"


class GateWithAnExtraKeyFilter:
    """The approval_gate module as the signer sees it, with the check of extra action keys loosened by `skip`."""

    def __init__(self, skip, skip_value=lambda value: False):
        self.skip = skip
        self.skip_value = skip_value

    def __getattr__(self, name):
        return getattr(approval_gate, name)

    def extra_action_keys(self, action):
        return sorted(key for key in action
                      if key not in approval_gate.ACTION_KEYS and not self.skip(key) and not self.skip_value(action[key]))


DEFECTS = [
    ("no check that payload_hash is the hash of the action", {"request_problems": request_check_without("payload_hash")}),
    ("no check that request_id is built from the run key and the action", {"request_problems": request_check_without("request_id is not")}),
    ("no check that shows is the text built from the action", {"request_problems": request_check_without("shows is not")}),
    ("no check for the same request twice", {"file_problems": dropping("two requests")}),
    ("no check of resume_url", {"file_problems": dropping("resume_url")}),
    ("no check of expires_at", {"file_problems": dropping("expires_at")}),
    ("no check of run_key", {"file_problems": dropping("run_key")}),
    ("no check that requests is a list", {"file_problems": dropping("requests is not")}),
    ("no check that the action holds no control or format character", {"request_problems": request_check_without("control or format")}),
    ("no check that a request is an object", {"request_problems": request_check_without("is not an object")}),
    ("no check that a request has every field", {"request_problems": request_check_without(" has no ")}),
    ("no check that the action has kind, target and payload", {"request_problems": request_check_without("the action needs")}),
    ("an unencrypted key is accepted", {"key_problems": lambda path: []}),
    ("the key is read as encrypted when the header appears anywhere in it", {"key_problems": key_check_that_reads_the_whole_file}),
    ("openssl gets -passin", {"sign": sign_with_passin}),
    ("openssl signs the payload only", {"sign": sign_the_wrong_input}),
    ("a failed signature is sent as a token", {"sign": sign_that_never_fails}),
    ("a skip is signed as an approval", {"build_claims": signs_a_skip}),
    ("sub is not the approver", {"build_claims": claims_with(sub="someone.else")}),
    ("iss is another issuer", {"build_claims": claims_with(iss="another-issuer")}),
    ("exp is not expires_at", {"build_claims": claims_with_short_exp}),
    ("jti is the same every time", {"build_claims": claims_with_fixed_jti}),
    ("the decision carries another hash", {"build_claims": claims_with_hash_from_the_action}),
    ("the header says HS256", {"HEADER_ALG": "HS256"}),
    # From the second review of PR 40.
    ("no check that the action holds no key beyond kind, target and payload", {"request_problems": request_check_without("keys the approver would not see")}),
    ("an action key that starts with an underscore passes", {"approval_gate": GateWithAnExtraKeyFilter(lambda key: key.startswith("_"))}),
    ("a key that differs from kind only in case passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: key.lower() in approval_gate.ACTION_KEYS)}),
    # From the review of PR 52: three more classes of key name that a filter might skip.
    ("a key that differs from kind only by a space at the end passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: key.strip() in approval_gate.ACTION_KEYS)}),
    ("a key with a letter that is not ASCII passes", {"approval_gate": GateWithAnExtraKeyFilter(lambda key: not key.isascii())}),
    ("a key longer than 8 characters passes", {"approval_gate": GateWithAnExtraKeyFilter(lambda key: len(key) > 8)}),
    # From the second review of PR 52.
    ("a key whose value is false, 0, empty or null passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: False, skip_value=lambda value: not value)}),
    # From the third review of PR 52: a filter that skips only an empty string, list or object passed both suites.
    ("a key whose value is an empty string, list or object passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: False,
                                                skip_value=lambda value: isinstance(value, (str, list, dict)) and not value)}),
    # From the review of PR 70 (#72): a filter for one of the four empty values passed the one case that held only the empty string.
    ("A11a a key whose value is an empty list passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: False, skip_value=lambda value: value == [])}),
    ("A11b a key whose value is an empty object passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: False, skip_value=lambda value: value == {})}),
    ("A11e a key whose value is the integer 0 passes",
     {"approval_gate": GateWithAnExtraKeyFilter(lambda key: False, skip_value=lambda value: type(value) is int and value == 0)}),
    ("the shows text is only checked as far as its start", {"request_problems": shows_checked_by_its_start}),
    ("the payload_hash is compared without its case", {"request_problems": hash_compared_without_case}),
    ("the token has no aud", {"build_claims": claims_without_aud}),
    ("the aud is not the resume_url of the file", {"build_claims": claims_with_a_fixed_aud}),
    ("the resume_url is checked by pattern only", {"resume_url_problems": link_checked_by_pattern_only}),
    ("a plain http link to another host is accepted", {"resume_url_problems": link_checked_without_the_host}),
    ("a link that urllib cannot use crashes the post", {"post": post_that_lets_a_value_error_out}),
    ("the token is sent without the Bearer word", {"post": post_without_bearer}),
    ("the token is printed", {"post": post_that_prints_the_token}),
    ("a refused POST reads as sent", {"post": post_that_hides_a_failure}),
    ("the body carries no token", {"post": post_with_an_empty_body}),
    ("the body's token has the Bearer word", {"post": post_with_bearer_in_the_body}),
    ("a redirect is followed", {"NoRedirect": FollowsRedirects}),
    ("only a 302 is not followed", {"NoRedirect": FollowsAllButOne}),
    ("the end of the input counts as a skip", {"ask": ask_that_treats_the_end_as_a_skip}),
    ("anything but reject or skip counts as approve", {"ask": ask_that_approves_unless_told_otherwise}),
    ("a letter or a capital counts as a word", {"ask": ask_that_is_not_case_exact}),
    ("no check that the approver is named", {"approver_problems": no_approver_check}),
    ("openssl is not looked up", {"find_openssl": no_openssl}),
]


class ScenarioTests(unittest.TestCase):
    def test_every_scenario_holds(self):
        self.assertEqual(scenario_problems(), [])

    def test_a_real_process_signs_sends_and_never_prints_the_token(self):
        folder = tempfile.mkdtemp(dir=STATE["folder"])
        document = approval_file()
        path = os.path.join(folder, "run.approval.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(document, f)
        log = os.path.join(folder, "openssl.log")
        env = dict(os.environ, PATH=STATE["bin"] + os.pathsep + os.environ["PATH"], FAKE_OPENSSL_LOG=log)
        STATE["hits"].clear()
        run = subprocess.run(
            [sys.executable, SIGNER, path, "--approver", APPROVER, "--key", STATE["keys"]["encrypted"]],
            input=b"approve\nreject\n", capture_output=True, env=env,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(STATE["hits"]), 1)
        token = STATE["hits"][0]["authorization"][len("Bearer "):]
        self.assertTrue(run.stdout.decode("utf-8").replace("\r\n", "\n").endswith("HTTP 200\n"))
        self.assertEqual(run.stderr, b"")
        for piece in token.split("."):
            self.assertNotIn(piece.encode("ascii"), run.stdout + run.stderr)

    def test_the_default_key_is_in_the_home_folder(self):
        self.assertEqual(sign_approval.DEFAULT_KEY, os.path.join("~", ".approval", "key.pem"))


@unittest.skipUnless(REAL_OPENSSL, "openssl is not on PATH, so the real signature is not checked")
class RealSignatureTests(unittest.TestCase):
    def openssl(self, *args, **kwargs):
        return subprocess.run([REAL_OPENSSL, *args], capture_output=True, **kwargs)

    def test_the_signature_verifies_against_the_public_key(self):
        folder = tempfile.mkdtemp(dir=STATE["folder"])
        passphrase = secrets.token_hex(16)  # only for this throwaway key: the signer never takes -passin
        key, pub = os.path.join(folder, "key.pem"), os.path.join(folder, "pub.pem")
        made = self.openssl(
            "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-aes-256-cbc",
            "-pass", "pass:" + passphrase, "-out", key,
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(sign_approval.key_problems(key), [], "the key openssl makes passes the encrypted-key check")
        made = self.openssl("pkey", "-in", key, "-passin", "pass:" + passphrase, "-pubout", "-out", pub)
        self.assertEqual(made.returncode, 0, made.stderr)

        result = run_signer(
            approval_file(), "approve\nreject\n", key=key,
            extra_env={"FAKE_OPENSSL_REAL": REAL_OPENSSL, "FAKE_OPENSSL_PASSPHRASE": passphrase},
        )
        self.assertEqual((result["code"], result["stderr"]), (0, ""))
        token = token_of(result)
        self.assertIsNotNone(token)
        self.assertEqual(token["header"], {"alg": "RS256", "typ": "JWT"})
        data, sig = os.path.join(folder, "data"), os.path.join(folder, "sig")
        with open(data, "wb") as f:
            f.write(token["signing_input"])
        with open(sig, "wb") as f:
            f.write(token["signature"])
        verified = self.openssl("dgst", "-sha256", "-verify", pub, "-signature", sig, data)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        with open(data, "wb") as f:
            f.write(token["signing_input"] + b"x")
        tampered = self.openssl("dgst", "-sha256", "-verify", pub, "-signature", sig, data)
        self.assertNotEqual(tampered.returncode, 0, "a signature must not verify for other data")
        self.assertNotIn(passphrase, result["stdout"] + result["stderr"])
        self.assertTrue(all("-passin" not in c["args"] and passphrase not in " ".join(c["args"]) for c in result["calls"]))


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 54)

    def test_the_scenarios_find_nothing_without_a_defect(self):
        # The control for the next test: scenarios that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_scenario(self):
        for description, patches in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.multiple(sign_approval, **patches):
                    found = all_problems(stop_early=True)
                self.assertTrue(found, f"the planted defect '{description}' passed every scenario")


if __name__ == "__main__":
    unittest.main()
