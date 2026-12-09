"""A fake openssl command for the tests of sign_approval.py.

It records its arguments and the bytes it was given on standard input in the JSON file named by
FAKE_OPENSSL_LOG, then signs. Without FAKE_OPENSSL_REAL it prints a fixed stand-in signature, so a
test can tell what was signed. With FAKE_OPENSSL_REAL it runs that real openssl with the same
arguments plus `-passin env:FAKE_OPENSSL_PASSPHRASE`, which is how the one real-signing test gives a
throwaway key its passphrase. The signer itself never passes `-passin`.
"""
import base64
import hashlib
import json
import os
import subprocess
import sys

data = sys.stdin.buffer.read()
with open(os.environ["FAKE_OPENSSL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": sys.argv[1:], "stdin": base64.b64encode(data).decode("ascii")}) + "\n")

real = os.environ.get("FAKE_OPENSSL_REAL")
if real:
    command = [real] + sys.argv[1:2] + ["-passin", "env:FAKE_OPENSSL_PASSPHRASE"] + sys.argv[2:]
    run = subprocess.run(command, input=data, stdout=subprocess.PIPE)
    sys.stdout.buffer.write(run.stdout)
    sys.stdout.buffer.flush()
    raise SystemExit(run.returncode)

if os.environ.get("FAKE_OPENSSL_FAIL"):
    raise SystemExit(1)
sys.stdout.buffer.write(b"fake-signature:" + hashlib.sha256(data).digest())
sys.stdout.buffer.flush()
