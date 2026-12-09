"""sign_approval: the approver's side of the approval step. Run it on your own machine.

usage:
    python sign_approval.py <run_key>.approval.json --approver <name> [--key <private key file>]

It reads the approval file that the workflow wrote, shows each request, asks approve,
reject or skip, signs one RS256 token with your private key, and POSTs the token to the
resume URL in the file, as `Authorization: Bearer <token>` and as the body `{"token": "<token>"}`,
for an engine whose wait passes no header to the flow. The token names that URL as its audience, so it is good for that wait only.
A plain http URL is refused unless its host is 127.0.0.1, ::1 or localhost. The token is the proof of who answered: the engine checks its signature
against your public key, and approval_gate.py answer builds the answer from its claims.

Before it shows anything it rebuilds the shown text, the payload hash and the request ID
from each action with approval_gate's own functions, and it refuses the whole file when
any value differs. It also refuses the whole file when an action holds a control or format
character, or a line or paragraph separator, because a terminal acts on those and can show
another action than the one hashed. So the text you read is the text that the hash covers.

The signature comes from the openssl command (`openssl dgst -sha256 -sign`). openssl asks
for the key's passphrase on the terminal. This script never takes the passphrase, never
passes `-passin`, and refuses a key that is not an encrypted private key. It prints the
HTTP status of the POST and never the token. Standard library plus openssl.

Exit codes: 0 when the token was sent and answered 2xx, or when every request was skipped
and nothing was sent. 1 for everything else.
"""
import argparse
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True

import approval_gate  # noqa: E402

ISSUER = approval_gate.ISSUER
HEADER_ALG = "RS256"
DEFAULT_KEY = os.path.join("~", ".approval", "key.pem")
ENCRYPTED_KEY_HEADER = "-----BEGIN ENCRYPTED PRIVATE KEY-----"
URL_PATTERN = re.compile(r"^https?://\S+$")
# A plain http link is allowed only to this machine. Anywhere else the token would cross the network in the clear.
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
FILE_FIELDS = ("run_key", "resume_url", "expires_at", "requests")
REQUEST_FIELDS = ("request_id", "payload_hash", "action", "shows")


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def request_problems(number, entry, expires_at, run_key):
    """What is wrong with one request, from the action up. Nothing from the file is trusted but the action."""
    label = f"request {number}"
    if not isinstance(entry, dict):
        return [f"{label} is not an object"]
    missing = [field for field in REQUEST_FIELDS if field not in entry]
    if missing:
        return [f"{label} has no {field}" for field in missing]
    action = entry["action"]
    if not isinstance(action, dict) or not action.get("kind") or not action.get("target") or "payload" not in action:
        return [f"{label}: the action needs kind, target and payload"]
    extra = approval_gate.extra_action_keys(action)
    if extra:
        # The hash covers every key, and the shown text holds only kind, target and payload.
        return [f"{label}: {approval_gate.extra_keys_reason(extra)}"]
    digest = approval_gate.payload_hash(action)
    request_id = approval_gate.request_id_for(run_key, digest)
    # Before the shows comparison: text rebuilt honestly from an action that holds a control or format
    # character still prints as another action on a terminal, so the file is refused whatever it shows.
    if approval_gate.hidden_characters(action, approval_gate.shows_text(request_id, action, digest, expires_at)):
        return [f"{label}: the action holds a control or format character, so the text shown could differ from it"]
    problems = []
    if entry["payload_hash"] != digest:
        problems.append(f"{label}: the payload_hash is not the hash of its action")
    if entry["request_id"] != request_id:
        problems.append(f"{label}: the request_id is not the one built from the run key and the action")
    if entry["shows"] != approval_gate.shows_text(request_id, action, digest, expires_at):
        problems.append(f"{label}: shows is not the text built from its action")
    return problems


def resume_url_problems(resume_url):
    """The link must be one that urllib can use, and a plain http link only to this machine."""
    if not isinstance(resume_url, str) or not URL_PATTERN.match(resume_url):
        return ["resume_url is not an http or https URL"]
    try:
        parts = urllib.parse.urlsplit(resume_url)
        host = parts.hostname
        parts.port  # noqa: B018  a port that is not a number raises ValueError here
    except ValueError:
        return ["resume_url is not an http or https URL"]
    if not host:
        return ["resume_url is not an http or https URL"]
    if parts.scheme == "http" and host not in LOOPBACK_HOSTS:
        return ["resume_url is a plain http link to a host other than 127.0.0.1, ::1 or localhost"]
    return []


def file_problems(document):
    """Every reason to refuse the whole file, and the parsed expires_at (None when it cannot be read)."""
    if not isinstance(document, dict):
        return ["the approval file is not a JSON object"], None
    missing = [field for field in FILE_FIELDS if field not in document]
    if missing:
        return [f"the approval file has no {field}" for field in missing], None
    problems = []
    run_key = document["run_key"]
    if not isinstance(run_key, str) or not run_key:
        problems.append("run_key is not text")
    problems += resume_url_problems(document["resume_url"])
    expires_at = approval_gate.parse_time(document["expires_at"], "expires_at", problems)
    requests = document["requests"]
    if not isinstance(requests, list) or not requests:
        problems.append("requests is not a list with at least one request")
    if problems:
        return problems, expires_at
    for number, entry in enumerate(requests, 1):
        problems += request_problems(number, entry, expires_at, run_key)
    ids = [e["request_id"] for e in requests if isinstance(e, dict) and "request_id" in e]
    if len(set(map(str, ids))) != len(ids):
        problems.append("two requests have the same request_id")
    return problems, expires_at


def approver_problems(name):
    return [] if name.strip() else ["--approver is blank"]


def find_openssl():
    return shutil.which("openssl")


def key_problems(path):
    """The key must be an encrypted private key, so the passphrase has to be typed for each approval."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096).decode("ascii", errors="replace")
    except OSError as problem:
        return [f"the key file could not be read: {problem.__class__.__name__}"]
    lines = [line.strip() for line in head.splitlines() if line.strip()]
    if not lines or lines[0] != ENCRYPTED_KEY_HEADER:
        return ["the key is not an ENCRYPTED PRIVATE KEY, so no passphrase would protect it"]
    return []


def ask(stdin, stdout):
    """approve, reject or skip, typed in full. Anything else asks again. The end of input stops the run."""
    while True:
        stdout.write("approve, reject or skip? ")
        stdout.flush()
        line = stdin.readline()
        if line == "":
            return None
        word = line.strip()
        if word in ("approve", "reject", "skip"):
            return word
        stdout.write("Type approve, reject or skip.\n")


def build_claims(approver, requests, answers, expires_at, now, resume_url):
    return {
        "iss": ISSUER,
        "sub": approver,
        "aud": resume_url,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": secrets.token_hex(16),
        "decisions": [
            {"request_id": entry["request_id"], "payload_hash": entry["payload_hash"], "decision": word}
            for entry, word in zip(requests, answers)
            if word in ("approve", "reject")
        ],
    }


def sign(signing_input, key_path, openssl):
    """RS256: the openssl signature over `header.payload`. openssl asks for the passphrase on the terminal."""
    run = subprocess.run(
        [openssl, "dgst", "-sha256", "-sign", key_path],
        input=signing_input, stdout=subprocess.PIPE,
    )
    if run.returncode != 0 or not run.stdout:
        return None
    return run.stdout


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the token to whatever address it names."""

    def redirect_request(self, *args, **kwargs):
        return None


def opener_for(url):
    """An opener that follows no redirect. The HTTPS handler loads the system certificates, so only an https URL gets it."""
    opener = urllib.request.OpenerDirector()
    handlers = [urllib.request.HTTPHandler(), NoRedirect(), urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()]
    if url.startswith("https:"):
        handlers.append(urllib.request.HTTPSHandler())
    for handler in handlers:
        opener.add_handler(handler)
    return opener


def post(resume_url, token):
    """The HTTP status of the POST, or None when the URL could not be reached."""
    try:
        http = urllib.request.Request(
            resume_url, data=json.dumps({"token": token}).encode("ascii"), method="POST",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        with opener_for(resume_url).open(http, timeout=60) as response:
            return response.status
    except urllib.error.HTTPError as problem:
        return problem.code
    except (urllib.error.URLError, OSError, ValueError):
        return None


def read_document(path):
    with open(path, "rb") as f:
        return json.loads(approval_gate.decode(f.read()), parse_constant=approval_gate.refuse_constant)


def run(args, stdin, stdout, stderr):
    def refuse(reasons):
        for reason in reasons:
            stderr.write(f"refused: {reason}\n")
        return 1

    problems = approver_problems(args.approver)
    if problems:
        return refuse(problems)
    try:
        document = read_document(args.file)
    except (OSError, ValueError) as problem:
        return refuse([f"the approval file could not be read as JSON: {problem.__class__.__name__}"])
    problems, expires_at = file_problems(document)
    if problems:
        return refuse(problems)
    key_path = os.path.expanduser(args.key)
    problems = key_problems(key_path)
    if problems:
        return refuse(problems)
    openssl = find_openssl()
    if openssl is None:
        return refuse(["the openssl command was not found on PATH"])

    requests = document["requests"]
    answers = []
    for number, entry in enumerate(requests, 1):
        stdout.write(f"\n--- Request {number} of {len(requests)} ---\n{entry['shows']}\n\n")
        word = ask(stdin, stdout)
        if word is None:
            return refuse(["no answer was typed, so nothing was signed or sent"])
        answers.append(word)
    claims = build_claims(args.approver, requests, answers, expires_at, datetime.now(timezone.utc), document["resume_url"])
    if not claims["decisions"]:
        stdout.write("Every request was skipped. Nothing was signed or sent.\n")
        return 0
    header = {"alg": HEADER_ALG, "typ": "JWT"}
    signing_input = (
        b64url(json.dumps(header, separators=(",", ":")).encode("ascii")) + "."
        + b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    )
    signature = sign(signing_input.encode("ascii"), key_path, openssl)
    if signature is None:
        return refuse(["openssl did not sign, so nothing was sent"])
    status = post(document["resume_url"], signing_input + "." + b64url(signature))
    if status is None:
        stdout.write("The resume URL could not be reached.\n")
        return 1
    stdout.write(f"HTTP {status}\n")
    return 0 if 200 <= status < 300 else 1


def main(argv, stdin=None, stdout=None, stderr=None):
    parser = argparse.ArgumentParser(prog="sign_approval.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("file", help="the <run_key>.approval.json file that the workflow wrote")
    parser.add_argument("--approver", required=True, help="the name the workflow lists as approver")
    parser.add_argument("--key", default=DEFAULT_KEY, help="your encrypted private key (default ~/.approval/key.pem)")
    args = parser.parse_args(argv[1:])
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    return run(args, stdin, stdout, stderr)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")  # a console code page cannot stop the text from showing
    raise SystemExit(main(sys.argv))
