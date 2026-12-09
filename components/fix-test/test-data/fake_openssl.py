"""A fake openssl for the tests of fix_test.py. It stands in for `openssl dgst -sha256 -verify <key> -signature <file> <data>`.

It records its arguments, and the bytes of the signing input and of the signature that it was given, in the JSON lines file named
by FAKE_OPENSSL_LOG. It accepts a signature that is FAKE_PREFIX plus the SHA-256 of the data (256 bytes, a 2048-bit key's size), and it needs the key file
to exist. Anything else is a verification failure, exit 1.

`verify` does the same work in the caller's own process. The offline cases use it, because a process for each token made the
suite take minutes. The cases that run the shim as a real process still start this file.
"""
import base64
import hashlib
import json
import os
import sys

FAKE_PREFIX = b"fake-signature:" + b"." * 209  # 224 bytes: with the 32 of the SHA-256, the 256 bytes of a 2048-bit key


def verify(args, log_path):
    """(stdout text, exit code) for the arguments of one openssl call, and the record of the call appended to log_path."""
    record = {"args": args}
    try:
        signature_path, data_path = args[args.index("-signature") + 1], args[-1]
        with open(signature_path, "rb") as f:
            signature = f.read()
        with open(data_path, "rb") as f:
            data = f.read()
        record["signature"] = base64.b64encode(signature).decode("ascii")
        record["data"] = base64.b64encode(data).decode("ascii")
        key_ok = os.path.exists(args[args.index("-verify") + 1])
        if key_ok:
            with open(args[args.index("-verify") + 1], "rb") as f:
                record["key"] = base64.b64encode(f.read()).decode("ascii")
        good = key_ok and signature == FAKE_PREFIX + hashlib.sha256(data).digest()
    except (ValueError, IndexError, OSError):
        good = False
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
    return ("Verified OK\n" if good else "Verification failure\n"), (0 if good else 1)


if __name__ == "__main__":
    text, code = verify(sys.argv[1:], os.environ["FAKE_OPENSSL_LOG"])
    sys.stdout.write(text)
    raise SystemExit(code)
