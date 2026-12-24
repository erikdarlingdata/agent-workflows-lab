"""Tests for fix_test.py. Run: python components/fix-test/test_fix_test.py

Three kinds of test:

1. Offline, with a fake sqlcmd first on PATH (test-data/fake_sqlcmd.py): the hex batch, the
   parsing, a short row, the claim file and its second use, the hash, and every check. Each
   case pins the exact list of reasons.
2. Planted defects, one at a time. Each one removes or breaks one rule of fix_test.py. The
   test fails if a planted defect passes every offline check, because checks that pass a
   broken step prove nothing.
3. Live, on a copy and an instance that hold sp_CompareQueryVariants (in master) and the login fix_test (see README.md,
   "Live cases"). They are skipped, with a message, when they are not switched on. The live
   settings file is `~/.step-runner/fix-test-live.json` or the file that FIX_TEST_SETTINGS
   names, and it has the keys of the settings file of the step, with the harness hash that
   install.sql printed. FIX_TEST_APPROVER_KEY names the private key of a throwaway RSA pair
   whose public half is `approver_public_key` of that file, and the tests sign the tokens
   with it. FIX_TEST_ADMIN_SQLCMD names a program that takes the arguments of sqlcmd and
   connects as a login that can create logins and change the copy, after it has checked
   which server it is on. The live cases are skipped unless the settings file and both variables are there.
"""
import ast
import atexit
import base64
import contextlib
import copy
import hashlib
import importlib.util
import inspect
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = Path(HERE).resolve().parents[1]
sys.path.insert(0, HERE)
sys.path.insert(0, str(ROOT / "engines" / "morning-check"))
sys.dont_write_bytecode = True

import approval_decide  # noqa: E402  (the decide step: where it reads the settings file of the fix test)
import fix_test  # noqa: E402
import approval_gate  # noqa: E402  (fix_test put approval-gate on the path)

FAKE = os.path.join(HERE, "test-data", "fake_sqlcmd.py")
FAKE_OPENSSL = os.path.join(HERE, "test-data", "fake_openssl.py")
_spec = importlib.util.spec_from_file_location("fake_openssl", FAKE_OPENSSL)
FAKE_OPENSSL_MODULE = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FAKE_OPENSSL_MODULE)
_spec = importlib.util.spec_from_file_location("sqlcmd_width", os.path.join(HERE, "test-data", "sqlcmd_width.py"))
SQLCMD_WIDTH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SQLCMD_WIDTH)
RUN_KEY = "2026-01-15T03Z"
OWNER = "dba.on.call"
FAKE_SIGNATURE = FAKE_OPENSSL_MODULE.FAKE_PREFIX  # with the SHA-256 of the signing input, 256 bytes: the size of the fake 2048-bit key
shutil_which = __import__("shutil").which
REAL_OPENSSL = shutil_which("openssl")
S = "\x1f"
PASSWORD = "Pw-for-tests-1"
HARNESS_HASH = "ab" * 32
HASH_ADVICE = ("Run install.sql again, check HARNESS_REFUSALS, COLUMNS and the harness temp table names of query-variants against the new text, "
               "and then set harness_sha256")
STATUSES = set()  # every status any offline case saw: never empty
# The end of every error whose claim stays (#63, N2).
LOGIN_TIMEOUT_LINE = "Sqlcmd: Error: Microsoft ODBC Driver 17 for SQL Server : Login timeout expired."
# The line of the Go sqlcmd v1.9.0 for a login it cannot sign in as (#167), with test values, and the step's reason for a refused login.
GO_REFUSAL = "mssql: login error: Login failed for user 'fix_test'."
GO_CANNOT = "mssql: login error: Cannot open database \"x\" requested by the login. The login failed."
REFUSED_REASON = ("the login could not sign in to the copy. The sqlcmd must read the password from SQLCMDPASSWORD, "
                  "which the sqlcmd of the ODBC tools does and the Go sqlcmd does not")
RETRY = "The claim stays, so a retry needs a new run_key and a new approval."
TEMP_SYNONYM_REASON = ("the database has a synonym whose base object is a temp table, which a variant could read from the session of the harness "
                       "(the temp tables of the harness hold the rows of the original)")
OTHER_DENY_REASON = ("the database has a DENY for the login, for public or for a role of the login other than the database-level DENY EXECUTE of the login, "
                     "which can hide a synonym or another object from the checks of this step")
ODD_TEMP_NAME_REASON = ("action.payload.variants[2] variant_sql has a # name with a character outside ASCII, which the copy's collation can read as a letter of a temp "
                        "table of the harness (#cqv_), so a variant must not hold one")


def original_hex_texts():
    return [
        "SELECT p.Id FROM dbo.Posts AS p;",
        "SELECT N'it''s', 'x'\nGO\nSELECT '$(x)', N'café 中文 \U0001f600' FROM dbo.Posts AS p;",
        "SELECT TOP (1) p.Id FROM dbo.Posts AS p;",
    ]


def make_action(config_server="test-server", config_database="CopyDb"):
    texts = original_hex_texts()
    return {
        "kind": "compare_query_variants",
        "target": f"{config_server}/{config_database}",
        "payload": {
            "finding_id": "finding-1",
            "source": {"server": "prod", "database": "Source", "query_id": 7},
            "copy": {"server": config_server, "database": config_database},
            "runs": 3,
            "result_columns": None,
            "variants": [
                {"variant_id": 1, "variant_name": "original", "variant_sql": texts[0]},
                {"variant_id": 2, "variant_name": "rewrite café 'quoted'", "variant_sql": texts[1]},
                {"variant_id": 3, "variant_name": "rewrite 3", "variant_sql": texts[2]},
            ],
        },
    }


GOOD_CHECKS = {
    "database_name": "CopyDb", "server_name": "TEST-INSTANCE", "database_is_copy": "1", "marker_present": "1", "marker_matches": "1",
    "is_source_instance": "0", "is_sysadmin": "0", "is_db_owner": "0", "is_db_datawriter": "0", "is_db_ddladmin": "0",
    "server_permissions_extra": "0", "server_permissions_extra_names": "NULL", "database_permissions_extra": "0",
    "database_permissions_extra_names": "NULL", "objects_with_changing_rights": "0", "objects_with_changing_rights_names": "NULL",
    "schemas_with_changing_rights": "0", "impersonable_principals": "0", "other_databases": "0", "linked_servers": "0",
    "instance_settings_on": "0", "instance_settings_on_names": "NULL", "is_trustworthy": "0", "is_db_chaining": "0",
    "harness_exists": "1", "harness_executable": "1", "harness_definition_visible": "1", "harness_sha256": HARNESS_HASH.upper(),
    "harness_unchanged": "1", "harness_executes_as": "0", "harness_signatures": "0", "local_object_absent": "1", "deny_execute_in_copy": "1",
    "master_changing_rights": "0", "no_temp_synonym": "1", "no_other_deny": "1",
    "catalog_snapshot_present": "1", "catalog_differences": "0", "catalog_differences_names": "NULL"}


CONTROL = "CopyDbCtl"  # the twin of the offline settings (control_database)


def no_control():
    """The compare on the twin is off, for a case of the process fake or of one call (#395): a case that gives one scenario to a real process."""
    return mock.patch.object(fix_test, "control_run", lambda payload, settings, password, out: out)


def copy_side_only():
    """The live cases that were written for the compare on the copy keep what they assert. The compare on the twin still runs, so that its answer can be
    counted (a vacuous control is a result), and what it says is not applied to `matching`. The cases of the control itself do not use this."""
    real = fix_test.control_run

    def pass_through(payload, settings, password, out):
        real(payload, settings, password, out)
        return out
    return mock.patch.object(fix_test, "control_run", pass_through)


def twin_rows(batch, witness="NO", **changes):
    """The rows of the compare on the twin for the variants of `batch`: the lowest id is the original, the witness has the answer `witness`, and every other
    variant matches. `changes` maps a variant_id to a row of harness_row_set cells."""
    rows = []
    found = re.findall(r"\((-?\d+), CONVERT\(nvarchar\(100\), 0x([0-9a-fA-F]*)\)", batch)
    first = min(int(i) for i, _ in found)
    for vid, name_hex in found:
        vid, name = int(vid), bytes.fromhex(name_hex).decode("utf-16-le")
        if vid == first:
            row = harness_row(vid, name, "original")
        elif name == fix_test.WITNESS_NAME:
            row = harness_row(vid, name, witness, missing="2", extra="1") if witness == "NO" else harness_row(vid, name, witness)
        else:
            row = harness_row(vid, name, "yes")
        if vid in changes:
            row = harness_row_set(row, **changes[vid])
        rows.append(row)
    return "".join(rows)


def check_row(**changes):
    """The first row of the output of the run batch: the checks, named as fix_test.CHECK_COLUMNS names them."""
    values = dict(GOOD_CHECKS, **changes)
    assert list(values) == list(fix_test.CHECK_COLUMNS), "the test's check row is not the step's check row"
    return S.join(values.values()) + "\r\n"


def harness_row(vid, name, match, rows="5", missing="0", extra="0", error="NULL", types="yes", control="yes", counts="0", differences="NULL", order="not checked"):
    """One row of the 31 columns of sp_CompareQueryVariants, in its order (the cpu and duration cells are decimals, as sqlcmd prints them).
    order_matches is `not checked` for every variant, as the procedure gives it with @check_order 0."""
    cells = [str(vid), name, match, types, differences, control, rows, missing, extra, counts, order, "2.00", "2", "2.00", "2", "1.00", ".000", "1.00", "1", ".50", error]
    if match == "original":
        cells[3] = "original"
        cells[7:10] = ["NULL", "NULL", "NULL"]
        cells[10] = "original"
    if match == "error":
        cells[3] = "not checked"
        cells[6:20] = ["NULL"] * 14
        cells[10] = "not checked"
    difference = ["2 rows missing, 1 extra.", '[{"side":"missing","Id":1}]'] if match == "NO" else ["NULL", "NULL"]
    more = ["1.00", ".50", "1", "0", "SOS_SCHEDULER_YIELD 1 ms", '<ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan" Version="1.599"', "estimated"]
    return S.join(cells[:6] + ["yes"] + cells[6:10] + difference + cells[10:20] + more + cells[20:]) + "\r\n"


def run_row(vid, name, run):
    """One row of the second result set of sp_CompareQueryVariants: a timed run of a variant."""
    return S.join([str(vid), name, str(run), "1", "2", ".500", "1.00", ".50", "1", "0", "NULL"]) + "\r\n"


def harness_row_set(row, **cells):
    """The row of harness_row with the cells named by column changed, for a value that the harness does not give."""
    parts = row.rstrip("\r\n").split(S)
    for name, value in cells.items():
        parts[fix_test.COLUMNS.index(name)] = value
    return S.join(parts) + "\r\n"


GOOD_RUN = (harness_row(1, "original", "original") + harness_row(2, "rewrite caf?? 'quoted'", "yes")
            + harness_row(3, "rewrite 3", "NO", missing="2", extra="1"))
RUN_ROWS = "\r\n" + "".join(run_row(vid, name, run) for vid, name in ((1, "original"), (2, "a"), (3, "b")) for run in (1, 2))
# The keys of a variant in the output of the step
READ_COLUMNS = ["variant_id", "variant_name", "results_match", "types_match", "type_differences", "control_caught", "result_rows", "missing_rows", "extra_rows",
                "counts_differ", "order_matches", "cpu_ms_avg", "cpu_ms_min", "cpu_ms_median", "cpu_ms_max", "duration_ms_avg", "duration_ms_min",
                "duration_ms_median", "duration_ms_max", "duration_vs_original", "error_message"]


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_token(action, run_key=RUN_KEY, claims=None, header=None, signature=None, sign_claims=None, signer=None):
    """The compact token that the approver's signer makes, with the fake signature of fake_openssl.py (the signing input's SHA-256).
    A value of KeyError in `claims` removes the claim. `sign_claims` are the claims that the signature covers, when they are not the claims shown."""
    digest = approval_gate.payload_hash(action)
    base = {"iss": "agent-workflows-lab", "sub": OWNER, "aud": "http://127.0.0.1:8080/resume/1", "iat": int(time.time()) - 60,
            "exp": int(time.time()) + 3600, "jti": "t1",
            "decisions": [{"request_id": approval_gate.request_id_for(run_key, digest), "payload_hash": digest, "decision": "approve"}]}
    base.update(claims or {})
    base = {k: v for k, v in base.items() if v is not KeyError}
    head = b64(json.dumps(header or {"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("ascii"))
    body = b64(json.dumps(base, separators=(",", ":")).encode("utf-8"))
    signed = b64(json.dumps(sign_claims, separators=(",", ":")).encode("utf-8")) if sign_claims else body
    signing_input = f"{head}.{signed}".encode("ascii")
    sig = signer(signing_input) if signer else FAKE_SIGNATURE + hashlib.sha256(signing_input).digest() if signature is None else signature
    return f"{head}.{body}.{b64(sig)}"


B64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
DOES_NOT_DECODE = "approval_token does not decode as a header, claims and a signature"


def der(tag, content):
    size = len(content)
    count = (size.bit_length() + 7) // 8
    return bytes([tag]) + (bytes([size]) if size < 0x80 else bytes([0x80 | count]) + size.to_bytes(count, "big")) + content


def rsa_public_pem(size, algorithm=bytes.fromhex("06092a864886f70d0101010500")):
    """A PEM SubjectPublicKeyInfo with an RSA modulus of `size` bytes (all ones, so not a real key) and the exponent 65537.
    fix_test.py reads the key's size from it; the fake openssl never reads the key. The fake signature is 256 bytes, the size of the fake key (RSA_MIN_BITS is 2048)."""
    rsa = der(0x30, der(0x02, b"\x00" + b"\xff" * size) + der(0x02, b"\x01\x00\x01"))
    spki = der(0x30, der(0x30, algorithm) + der(0x03, b"\x00" + rsa))
    return "-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(spki).decode("ascii") + "-----END PUBLIC KEY-----\n"


def make_shims(shim, fake_openssl):
    """The `sqlcmd` (and with fake_openssl the `openssl`) that PATH finds in the folder `shim`, each running its fake as a process."""
    os.makedirs(shim, exist_ok=True)
    for name, script in [("sqlcmd", FAKE)] + ([("openssl", FAKE_OPENSSL)] if fake_openssl else []):
        if os.name == "nt":
            with open(os.path.join(shim, name + ".cmd"), "w", encoding="ascii") as f:
                f.write(f'@"{sys.executable}" "{script}" %*\r\n')
        else:
            path = os.path.join(shim, name)
            with open(path, "w", encoding="ascii") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
            os.chmod(path, 0o755)


SHARED_SHIMS = {}


def shared_shims(fake_openssl):
    """One folder of shims for every in-process fake, made on first use and removed when the tests end. The in-process fake only
    needs `shutil.which` to find the programs, and the shims do not differ from one fake to the next."""
    if fake_openssl not in SHARED_SHIMS:
        folder = tempfile.TemporaryDirectory()
        atexit.register(folder.cleanup)
        make_shims(folder.name, fake_openssl)
        SHARED_SHIMS[fake_openssl] = folder.name
    return SHARED_SHIMS[fake_openssl]


class FakeSqlcmd:
    """A fake sqlcmd on PATH, a password file, a result folder, and the calls it received.

    With real=False (the default, so that the planted defects run in seconds) the call to the process is
    answered in this process, from the same scenario and with the same record of what sqlcmd was given. With
    real=True the shim runs test-data/fake_sqlcmd.py as a real process, as the one end-to-end test needs."""

    cut_at_the_limit = True  # the planted defect of problems_long_check_value_at_the_limit sets it to False

    def __init__(self, scenario, real=False, fake_openssl=True):
        self.real = real
        self.fake_openssl = fake_openssl
        self.scenario = scenario
        self.recorded = []
        self.dir = tempfile.TemporaryDirectory()
        root = self.dir.name
        self.result_dir = os.path.join(root, "results")
        self.log = os.path.join(root, "calls.jsonl")
        self.password_file = os.path.join(root, "password")
        with open(self.password_file, "w", encoding="utf-8", newline="") as f:
            f.write(PASSWORD + "\n")
        scenario_path = os.path.join(root, "scenario.json")
        if real:  # only the real process reads the scenario file: the answers of the in-process fake come from self.scenario
            with open(scenario_path, "w", encoding="utf-8") as f:
                json.dump(scenario, f)
        self.key_file = os.path.join(root, "approver.pub.pem")
        with open(self.key_file, "w", encoding="ascii") as f:
            f.write(rsa_public_pem(len(FAKE_SIGNATURE) + 32))
        self.openssl_log = os.path.join(root, "openssl.jsonl")
        shim = os.path.join(root, "bin") if real else shared_shims(fake_openssl)
        if real:
            make_shims(shim, fake_openssl)
        self.env = mock.patch.dict(os.environ, {
            "PATH": shim + os.pathsep + os.environ.get("PATH", ""), "FAKE_SCENARIO": scenario_path, "FAKE_LOG": self.log, "FAKE_OPENSSL_LOG": self.openssl_log,
            "SQLCMDUSER": "someone-else", "SQLCMDINI": "startup.sql", "SQLCMDPASSWORD": "an-old-password"})
        self.env.start()
        self.patch = None if real else mock.patch.object(fix_test, "subprocess", types.SimpleNamespace(
            run=self.answer, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL))
        if self.patch:
            self.patch.start()
        # The capped read of run_sqlcmd (#476) needs a real process, so the in-process fake answers in its place. A planted defect that replaces
        # run_sqlcmd keeps its own function, which calls the subprocess.run of the patch above.
        self.run_patch = None
        if not real and fix_test.run_sqlcmd is getattr(sys.modules[__name__], "REAL_RUN_SQLCMD", None):
            self.run_patch = mock.patch.object(fix_test, "run_sqlcmd", lambda command, env, timeout: self.answer(command, env=env, timeout=timeout))
            self.run_patch.start()

    def answer(self, command, env=None, capture_output=True, timeout=None, stdin=None):
        if "-i" not in command:
            if self.fake_openssl:  # the fake openssl runs in this process: a process for each token made the suite take minutes
                text, code = FAKE_OPENSSL_MODULE.verify(command[1:], self.openssl_log)
                return types.SimpleNamespace(returncode=code, stdout=text.encode("ascii"), stderr=b"")
            return subprocess.run(command, capture_output=capture_output, timeout=timeout, stdin=stdin)  # the real openssl
        path = command[command.index("-i") + 1]
        with open(path, encoding="ascii") as f:
            batch = f.read()
        twin = "-d" in command and command[command.index("-d") + 1] == CONTROL
        self.recorded.append({"args": command[1:], "batch": batch, "password": (env or {}).get("SQLCMDPASSWORD"), "timeout": timeout, "twin": twin,
                              "sqlcmd_variables": sorted(k for k in (env or {}) if k.upper().startswith("SQLCMD"))})
        # A scenario step marked "twin" answers the call on the twin (#395), in order; a scenario with none gives the call on the twin the answer of a
        # control that works: every variant that was sent matches, except the witness. The other steps answer the calls on the copy, in order.
        steps = [s for s in self.scenario if bool(s.get("twin")) == twin]
        seen = len([r for r in self.recorded if r["twin"] == twin])
        step = steps[min(seen - 1, len(steps) - 1)] if steps else {"stdout": check_row() + twin_rows(batch)}
        if step.get("sleep") and timeout is not None and step["sleep"] > timeout:
            # The output of a killed call is cut like the output of one that returns (the process fake cuts on both paths).
            shown = SQLCMD_WIDTH.cut_check_row(batch, step.get("stdout", "")) if self.cut_at_the_limit else step.get("stdout", "")
            raise subprocess.TimeoutExpired(command, timeout, output=shown.encode("utf-8") if step.get("output_first") else None,
                                            stderr=step.get("stderr", "").encode("utf-8"))
        err = step.get("stderr", "") + (" password was " + (env or {}).get("SQLCMDPASSWORD", "") if step.get("echo_password") else "")
        return types.SimpleNamespace(returncode=step.get("exit", 0), stdout=SQLCMD_WIDTH.cut_check_row(batch, step.get("stdout", "")).encode("utf-8"),
                                     stderr=err.encode("utf-8"))

    def close(self):
        if self.run_patch:
            self.run_patch.stop()
        if self.patch:
            self.patch.stop()
        self.env.stop()
        self.dir.cleanup()

    def settings(self, **changes):
        """The settings file as a dict. A value of KeyError removes the key."""
        base = {"server": "test-server", "database": "CopyDb", "control_database": CONTROL, "copy_of": "Source", "login": "fix_test",
                "password_file": self.password_file, "timeout_seconds": 20, "harness_sha256": HARNESS_HASH,
                "approver_public_key": self.key_file, "approver_key_owner": OWNER, "result_dir": self.result_dir}
        base.update(changes)
        return {k: v for k, v in base.items() if v is not KeyError}

    def document(self, action=None, **changes):
        action = action or make_action()
        digest = approval_gate.payload_hash(action)
        doc = {"run_key": RUN_KEY, "request_id": approval_gate.request_id_for(RUN_KEY, digest), "payload_hash": digest,
               "action": action, "approval_token": make_token(action)}
        doc.update(changes)
        return doc

    def run(self, doc, **settings):
        return fix_test.run(doc, self.settings(**settings))

    def claim_name(self, action=None):
        return f"{RUN_KEY}.fix-{approval_gate.request_id_for(RUN_KEY, approval_gate.payload_hash(action or make_action()))}.json"

    def openssl_calls(self):
        if not os.path.exists(self.openssl_log):
            return []
        with open(self.openssl_log, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def calls(self):
        if not self.real:
            return self.recorded
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def claim_files(self):
        return sorted(os.listdir(self.result_dir)) if os.path.isdir(self.result_dir) else []


def ok_scenario(run_stdout=GOOD_RUN):
    """One call: the check row comes first and the harness rows after it, as the batch prints them."""
    return [{"stdout": check_row() + run_stdout}]


def run_with(scenario, document_changes=None, action=None, config=None):
    fake = FakeSqlcmd(scenario)
    try:
        doc = fake.document(action)
        doc.update(document_changes or {})
        out = fake.run(doc, **(config or {}))
        STATUSES.add(out["status"])
        return fake, out, doc
    except BaseException:
        fake.close()
        raise


def decoded_batch_texts(batch):
    return [bytes.fromhex(h).decode("utf-16-le") for h in re.findall(r"0x([0-9a-f]+)", batch)]


# ---- the offline checks. Each returns a list of problems, [] when it holds. ----

class FoundProblem(BaseException):
    """Raised by the first problem of a case in a planted run. A BaseException, so that no `except Exception` of a case swallows it."""


class Problems(list):
    """The problems of one case. A planted defect counts as caught when its case finds one problem, so with `stop_at_first` the
    case stops at the first one and the rest of its runs are not made. The case that checks the unchanged step runs to the end."""
    stop_at_first = False

    def append(self, problem):
        super().append(problem)
        if Problems.stop_at_first:
            raise FoundProblem(problem)


def problems_ok_run_and_batch():
    problems = Problems()
    fake, out, doc = run_with(ok_scenario())
    try:
        calls = fake.calls()
        if out["status"] != "ok" or out["continue"] is not True or out["matching"] != [2] or out["reasons"] != []:
            problems.append(f"a run with a matching variant gave {out.get('status')} {out.get('continue')} {out.get('matching')} {out.get('reasons')}")
        variants = out.get("variants") or []
        if [v["variant_name"] for v in variants] != ["original", "rewrite café 'quoted'", "rewrite 3"]:
            problems.append("the variant names are not the names in the action")
        if variants[1:2] and variants[1].get("duration_vs_original") != 0.5:
            problems.append("duration_vs_original .50 was not read as 0.5")
        if len(calls) != 2:
            problems.append(f"a run with a matching variant is two calls (the copy and then the twin), each with the checks at the top of its batch, not {len(calls)} calls")
            return problems
        run_call = calls[0]
        batch = run_call["batch"]
        names = [v["variant_name"] for v in doc["action"]["payload"]["variants"]]
        texts = [v["variant_sql"] for v in doc["action"]["payload"]["variants"]]
        want = [x for pair in zip(names, texts) for x in pair]
        if decoded_batch_texts(batch.partition("INSERT #variants")[2]) != want:
            problems.append("the hex in the batch does not decode to the names and texts of the variants")
        if not batch.isascii() or "$(" in batch or re.search(r"(?im)^\s*GO\s*$", batch):
            problems.append("the batch has text from a variant in it, not only hex")
        head, _, tail = batch.partition("INSERT #variants")
        if "SELECT" not in head or "INTO #fix_test_checks" not in head or not tail:
            problems.append("the checks are not in the batch before the INSERT of the variants")
        gate = head[head.find("IF NOT EXISTS"):]
        flush = head.find("RAISERROR(N'', 0, 1) WITH NOWAIT;")
        if not 0 < head.find("FROM #fix_test_checks AS c;") < flush < head.find("IF NOT EXISTS"):
            problems.append("the check row is not sent to the client (RAISERROR WITH NOWAIT) between the check SELECT and the gate")
        for column in fix_test.CHECK_COLUMNS:
            wanted = [w for n, _, w in fix_test.CHECKS if n == column][0]
            if wanted is not None and f"c.{column} = {wanted}" not in gate:
                problems.append(f"the gate before the INSERT does not stop on {column}")
        if "RETURN;" not in gate:
            problems.append("the gate does not return before the INSERT")
        before_run, _, after_run = tail.partition("EXECUTE dbo.sp_CompareQueryVariants")
        if "FROM #variants AS v" not in before_run or "FROM #variants AS v" not in after_run or "FIXTEST_TAMPER" not in after_run:
            problems.append("the batch does not hash #variants before the harness and compare it after")
        for text in ("0x" + fix_test.hex_of("CopyDb"), "0x" + fix_test.hex_of("prod"), "0x" + HARNESS_HASH.upper()):
            if text not in head:
                problems.append("the expected database, source instance or harness hash is not in the checks")
        for number, call in enumerate(calls, 1):
            want_database = "CopyDb" if number == 1 else CONTROL  # the second call is the compare on the twin
            if call["args"][:-1] != ["-S", "test-server", "-d", want_database, "-U", "fix_test", "-x", "-b", "-h", "-1", "-W", "-k2", "-r1",
                                     "-l", "5", "-t", "10", "-s", S, "-i"]:
                problems.append(f"call {number}: sqlcmd was given {call['args'][:-1]}, not the exact arguments of the contract")
            if "-P" in call["args"] or any(PASSWORD in a for a in call["args"]) or PASSWORD in (call["batch"] or ""):
                problems.append(f"call {number}: the password is on the command line or in the batch")
            if call["password"] != PASSWORD:
                problems.append(f"call {number}: SQLCMDPASSWORD is not the password from the file")
            if call["sqlcmd_variables"] != ["SQLCMDPASSWORD"]:
                problems.append(f"call {number}: sqlcmd saw {call['sqlcmd_variables']}, not only SQLCMDPASSWORD")
            if call["args"][call["args"].index("-U") + 1] != "fix_test" or call["args"][call["args"].index("-d") + 1] != want_database:
                problems.append(f"call {number}: sqlcmd was not given the login and the database of its compare")
        if os.path.exists(run_call["args"][run_call["args"].index("-i") + 1]):
            problems.append("the batch file was left behind")
    finally:
        fake.close()
    return problems


def problems_no_match():
    problems = Problems()
    run = harness_row(1, "original", "original") + harness_row(2, "rewrite caf?? 'quoted'", "NO", missing="1", extra="1") \
        + harness_row(3, "rewrite 3", "error", error="Msg text")
    fake, out, doc = run_with(ok_scenario(run))
    try:
        if (out["status"], out["continue"], out["matching"]) != ("ok", False, []):
            problems.append(f"no matching variant gave {out['status']} continue {out['continue']} matching {out['matching']}")
    finally:
        fake.close()
    return problems


def problems_row_counts():
    problems = Problems()
    cases = [
        ("a variant with fewer rows", harness_row(1, "original", "original", rows="5") + harness_row(2, "a", "yes", rows="3") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but returned 3 rows, and the original returned 5, so it is not counted as matching"]),
        ("an original with no rows", harness_row(1, "original", "original", rows="0") + harness_row(2, "a", "yes", rows="0") + harness_row(3, "b", "NO", rows="0"),
         False, [], ["the original returned no rows, so no variant can be shown to match it"]),
        ("one variant counted and one not", harness_row(1, "original", "original", rows="5") + harness_row(2, "a", "yes", rows="5")
         + harness_row(3, "b", "yes", rows="7"),
         True, [2], ["variant 3 has results_match yes but returned 7 rows, and the original returned 5, so it is not counted as matching"]),
        # c5 (P18): the harness need not give the original first, and the original's count is the one that the others are compared with
        ("the original in the middle", harness_row(3, "b", "yes", rows="7") + harness_row(1, "original", "original", rows="5")
         + harness_row(2, "a", "yes", rows="5"),
         True, [2], ["variant 3 has results_match yes but returned 7 rows, and the original returned 5, so it is not counted as matching"]),
        # N5: a yes row is counted only with no missing and no extra row, whatever its row count
        ("a yes row with missing and extra rows", harness_row(1, "original", "original") + harness_row(2, "a", "yes", missing="2", extra="2")
         + harness_row(3, "b", "yes"),
         True, [3], ["variant 2 has results_match yes but missing_rows 2 and extra_rows 2, so it is not counted as matching"]),
        ("a yes row with an extra row only", harness_row(1, "original", "original") + harness_row(2, "a", "yes", extra="1") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but missing_rows 0 and extra_rows 1, so it is not counted as matching"]),
        ("a yes row with a missing row only", harness_row(1, "original", "original") + harness_row(2, "a", "yes", missing="1") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but missing_rows 1 and extra_rows 0, so it is not counted as matching"]),
        # #104 finding 5: when the count differs, only the count reason is given, though the row has missing rows too
        ("a yes row with another count and missing rows", harness_row(1, "original", "original") + harness_row(2, "a", "yes", rows="3", missing="2")
         + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but returned 3 rows, and the original returned 5, so it is not counted as matching"]),
        # #97 item 1: a count that is NULL is not known to be 0, so the row is not counted
        ("a yes row with a NULL missing_rows", harness_row(1, "original", "original") + harness_row(2, "a", "yes", missing="NULL") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but missing_rows None and extra_rows 0, so it is not counted as matching"]),
        ("a yes row with a NULL extra_rows", harness_row(1, "original", "original") + harness_row(2, "a", "yes", extra="NULL") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but missing_rows 0 and extra_rows None, so it is not counted as matching"]),
        # #384 D5: a variant is matching only with results_match yes, types_match yes, control_caught yes, no missing, extra or recounted row and the
        # original's row count. A types differ row and an untrusted row are reasons and are never matching.
        ("a yes row with types_match not checked", harness_row(1, "original", "original") + harness_row(2, "a", "yes", types="not checked") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but types_match not checked, so it is not counted as matching"]),
        ("a yes row with types_match NO", harness_row(1, "original", "original") + harness_row(2, "a", "yes", types="NO") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but types_match NO, so it is not counted as matching"]),
        ("a yes row with control_caught could not run", harness_row(1, "original", "original") + harness_row(2, "a", "yes", control="could not run") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but control_caught could not run, so it is not counted as matching"]),
        ("a yes row with control_caught NO", harness_row(1, "original", "original") + harness_row(2, "a", "yes", control="NO") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but control_caught NO, so it is not counted as matching"]),
        ("a yes row with counts_differ 2", harness_row(1, "original", "original") + harness_row(2, "a", "yes", counts="2") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match yes but counts_differ 2, so it is not counted as matching"]),
        ("a types differ row beside a matching row", harness_row(1, "original", "original") + harness_row(2, "a", "yes")
         + harness_row(3, "b", "types differ", types="NO", differences="b is bigint, the original is int"),
         True, [2], ["variant 3 has results_match types differ (b is bigint, the original is int), so it is not counted as matching"]),
        ("a types differ row alone", harness_row(1, "original", "original") + harness_row(2, "a", "types differ", types="NO", differences="a is bigint, the original is int")
         + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match types differ (a is bigint, the original is int), so it is not counted as matching"]),
        # #384 round 2, F1: the procedure returns order_matches whatever @check_order is, and gives results_match `order differs` for the same rows in
        # another order. The step does not pass @check_order, and such a row is never matching.
        ("an order differs row beside a matching row", harness_row(1, "original", "original") + harness_row(2, "a", "yes")
         + harness_row(3, "b", "order differs", order="NO"),
         True, [2], ["variant 3 has results_match order differs: its rows are the original's in another order, so it is not counted as matching"]),
        ("an order differs row alone", harness_row(1, "original", "original") + harness_row(2, "a", "order differs", order="NO") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match order differs: its rows are the original's in another order, so it is not counted as matching"]),
        ("a yes row with order_matches yes", harness_row(1, "original", "original") + harness_row(2, "a", "yes", order="yes") + harness_row(3, "b", "NO"),
         True, [2], []),
        ("an untrusted row beside a matching row", harness_row(1, "original", "original") + harness_row(2, "a", "yes") + harness_row(3, "b", "untrusted", control="NO"),
         True, [2], ["variant 3 has results_match untrusted: the check on the comparison failed, so it is not counted as matching"]),
        ("an untrusted row alone", harness_row(1, "original", "original") + harness_row(2, "a", "untrusted", control="NO") + harness_row(3, "b", "NO"),
         False, [], ["variant 2 has results_match untrusted: the check on the comparison failed, so it is not counted as matching"]),
        ("an original with no rows and a types differ row", harness_row(1, "original", "original", rows="0")
         + harness_row(2, "a", "types differ", types="NO", differences="a is bigint, the original is int", rows="0") + harness_row(3, "b", "NO", rows="0"),
         False, [], ["the original returned no rows, so no variant can be shown to match it",
                     "variant 2 has results_match types differ (a is bigint, the original is int), so it is not counted as matching"]),
        ("an original that holds only NULL, which the check cannot test", harness_row(1, "original", "original", rows="1", control="could not run")
         + harness_row(2, "a", "yes", rows="1", control="could not run") + harness_row(3, "b", "NO", rows="1", control="could not run"),
         False, [], ["variant 2 has results_match yes but control_caught could not run, so it is not counted as matching"]),
    ]
    for name, stdout, cont, matching, reasons in cases:
        fake, out, doc = run_with(ok_scenario(stdout))
        try:
            if (out["status"], out["continue"], out.get("matching"), out["reasons"]) != ("ok", cont, matching, reasons):
                problems.append(f"{name}: gave {out['status']} {out['continue']} {out.get('matching')} {out['reasons']}")
            if fake.claim_files() != [fake.claim_name()]:
                problems.append(f"{name}: the claim was not kept")
        finally:
            fake.close()
    return problems


def problems_error_message_cap():
    problems = Problems()
    # c4 (P15): the first 300 characters are kept, not the last 300 and not a cut that lands anywhere else
    run = harness_row(1, "original", "original") + harness_row(2, "a", "yes") + harness_row(3, "b", "error", error="a" * 300 + "b" * 100)
    fake, out, doc = run_with(ok_scenario(run))
    try:
        if out["status"] != "ok" or out["variants"][2]["error_message"] != "a" * 300:
            problems.append(f"an error_message of 300 a and 100 b came back as {out['variants'][2]['error_message']!r}, not the 300 a")
    finally:
        fake.close()
    return problems


def problems_result_columns():
    problems = Problems()
    columns = "a.Id, N'it''s' AS q\nGO\n$(x), 'caf\u00e9' AS c"
    action = make_action()
    action["payload"]["result_columns"] = columns
    fake, out, doc = run_with(ok_scenario(), action=action)
    try:
        batch = fake.calls()[0]["batch"]
        if columns not in decoded_batch_texts(batch):
            problems.append("result_columns does not decode from the hex in the batch")
        if not batch.isascii() or "$(" in batch or re.search(r"(?im)^\s*GO\s*$", batch) or "it''s" in batch:
            problems.append("the batch has text of result_columns in it, not only hex")
    finally:
        fake.close()
    return problems


def problems_nulls():
    """A NULL at any one of the checks that has a wanted value is a failed check: one reason, one call, no claim."""
    problems = Problems()
    for name, _, wanted in fix_test.CHECKS:
        if wanted is None:
            continue
        fake, out, doc = run_with([{"stdout": check_row(**{name: "NULL"})}])
        try:
            if (out["status"], out["continue"], len(out["reasons"]), len(fake.calls())) != ("precondition", False, 1, 1) or fake.claim_files():
                problems.append(f"a NULL at {name} gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and left {fake.claim_files()}")
        finally:
            fake.close()
    return problems


def problems_target():
    problems = Problems()
    cases = [
        ("target", lambda a: a.update(target="other/CopyDb"),
         ["the action's target 'other/CopyDb' is not the configured copy 'test-server/CopyDb'"]),
        ("copy database", lambda a: a["payload"]["copy"].update(database="Prod"),
         ["the action's copy test-server/Prod is not the configured copy test-server/CopyDb"]),
        ("copy server", lambda a: a["payload"]["copy"].update(server="prod-server"),
         ["the action's copy prod-server/CopyDb is not the configured copy test-server/CopyDb"]),
        ("source", lambda a: a["payload"]["source"].update(database="Elsewhere"),
         ["the finding's database 'Elsewhere' is not the configured copy_of 'Source'"]),
    ]
    for name, edit, want in cases:
        action = make_action()
        edit(action)
        fake, out, doc = run_with(ok_scenario(), action=action)
        try:
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls():
                problems.append(f"{name}: gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
        finally:
            fake.close()
    return problems


def problems_hash():
    problems = Problems()
    fake, out, doc = run_with(ok_scenario(), document_changes={"payload_hash": "0" * 64})
    try:
        want = ["payload_hash is not the hash of the action, so this is not the action that was approved"]
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls():
            problems.append(f"another hash gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
    finally:
        fake.close()
    # A changed variant under the old hash.
    action = make_action()
    digest = approval_gate.payload_hash(action)
    action["payload"]["variants"][1]["variant_sql"] += " "
    fake, out, doc = run_with(ok_scenario(), document_changes={"payload_hash": digest, "action": action})
    try:
        if out["status"] != "precondition" or fake.calls():
            problems.append("an edited variant ran under the hash of the original")
    finally:
        fake.close()
    # Both folders give one hash, also for text that is not ASCII.
    for sample in (make_action(), {"kind": "k", "target": "t", "payload": {"x": "café", "y": [1, 2.5, None]}}):
        if fix_test.payload_hash(sample) != approval_gate.payload_hash(sample):
            problems.append("fix_test and approval_gate give different hashes")
    return problems


def extra(name, count, names=None):
    return {name: str(count), name + "_names": names or "NULL"}


CATALOG_NO_SNAPSHOT = 'master.dbo.fix_test_copy_catalog holds no snapshot of this copy for its name and create_date: the copy has no snapshot, or it was made again since. The admin takes one with install.sql, run on the copy with retake_snapshot=1'

RIGHTS_CASES = [
    ("database", {"database_name": "Prod", "database_is_copy": "0"}, ["the connection is in database 'Prod', not the configured copy 'CopyDb'"]),
    ("marker", {"marker_present": "0", "marker_matches": "0"}, ["the database has no extended property agent_workflows_copy"]),
    ("marker of another instance", {"marker_matches": "0"},
     ["the extended property agent_workflows_copy does not hold this instance and database as <instance>/<database>, so this is not the copy that was marked"]),
    ("source instance", {"is_source_instance": "1", "server_name": "PROD-1"},
     ["the instance 'PROD-1' is the instance of the source database, and a copy must not run on it"]),
    ("sysadmin", {"is_sysadmin": "1"}, ["the login is a member of sysadmin (IS_SRVROLEMEMBER gave 1)"]),
    ("db_owner", {"is_db_owner": "1"}, ["the login is a member of db_owner (IS_MEMBER gave 1)"]),
    ("db_datawriter", {"is_db_datawriter": "1"}, ["the login is a member of db_datawriter (IS_MEMBER gave 1)"]),
    ("db_ddladmin", {"is_db_ddladmin": "1"}, ["the login is a member of db_ddladmin (IS_MEMBER gave 1)"]),
    ("server permission", extra("server_permissions_extra", 2, "ALTER ANY LOGIN, VIEW SERVER STATE"),
     ["the login has server permissions that are not on the allow list: ALTER ANY LOGIN, VIEW SERVER STATE"]),
    ("database permission", extra("database_permissions_extra", 1, "UPDATE"),
     ["the login has database permissions that are not on the allow list: UPDATE"]),
    ("object rights", extra("objects_with_changing_rights", 2, "[dbo].[WritePosts], [dbo].[Posts]"),
     ["the login has a right that can change data on 2 objects, for example [dbo].[WritePosts], [dbo].[Posts]"]),
    ("schema rights", {"schemas_with_changing_rights": "1"}, ["the login has a right that can change data on 1 schemas"]),
    ("impersonation", {"impersonable_principals": "3"}, ["the login can impersonate 3 users or logins"]),
    ("other databases", {"other_databases": "2"}, ["the login can open 2 other databases besides the copy, master, tempdb and msdb"]),
    ("linked servers", {"linked_servers": "1"}, ["the instance has 1 linked servers"]),
    ("instance settings", extra("instance_settings_on", 2, "clr enabled, xp_cmdshell"),
     ["the instance has these settings on: clr enabled, xp_cmdshell"]),
    ("trustworthy", {"is_trustworthy": "1"}, ["the copy has TRUSTWORTHY on (the value is 1)"]),
    ("db chaining", {"is_db_chaining": "1"}, ["the copy has DB_CHAINING on (the value is 1)"]),
    ("harness missing", {"harness_exists": "0", "harness_executable": "NULL", "harness_definition_visible": "NULL", "harness_sha256": "NULL",
                         "harness_unchanged": "0"}, ["master.dbo.sp_CompareQueryVariants is not in the database"]),
    ("harness not executable", {"harness_executable": "0"}, ["the login cannot execute master.dbo.sp_CompareQueryVariants"]),
    ("harness not visible", {"harness_definition_visible": "0", "harness_sha256": "NULL", "harness_unchanged": "0"},
     ["the login cannot view the definition of master.dbo.sp_CompareQueryVariants, so the step cannot check it",
      "master.dbo.sp_CompareQueryVariants is not the harness that was installed: its SHA-256 is NULL, and settings.harness_sha256 is " + HARNESS_HASH.upper() + ". " + HASH_ADVICE]),
    ("harness changed", {"harness_unchanged": "0", "harness_sha256": "CD" * 32},
     ["master.dbo.sp_CompareQueryVariants is not the harness that was installed: its SHA-256 is " + "CD" * 32 + ", and settings.harness_sha256 is " + HARNESS_HASH.upper() + ". " + HASH_ADVICE]),
    ("harness EXECUTE AS", {"harness_executes_as": "1"}, ["master.dbo.sp_CompareQueryVariants runs with EXECUTE AS, so its variants would not run as this login"]),
    ("harness signed", {"harness_signatures": "1"}, ["master.dbo.sp_CompareQueryVariants is signed, so its variants could run with the rights of the signature"]),
    ("local object", {"local_object_absent": "0"},
     ["the database has an object named dbo.sp_CompareQueryVariants, which the call would find before the procedure of master"]),
    ("no DENY in the copy", {"deny_execute_in_copy": "0"},
     ["the login has no database-level DENY EXECUTE in the database, so a local object named dbo.sp_CompareQueryVariants that it may execute "
      "would run in place of the procedure of master"]),
    ("changing rights in master", {"master_changing_rights": "2"},
     ["the login holds 2 rights in master that change something (ALTER, CONTROL or TAKE OWNERSHIP on master.dbo.sp_CompareQueryVariants, "
      "or ALTER, INSERT, UPDATE, DELETE or CONTROL on master)"]),
    ("no answer for the rights in master", {"master_changing_rights": "NULL"},
     ["the login holds NULL rights in master that change something (ALTER, CONTROL or TAKE OWNERSHIP on master.dbo.sp_CompareQueryVariants, "
      "or ALTER, INSERT, UPDATE, DELETE or CONTROL on master)"]),
    ("temp synonym", {"no_temp_synonym": "0"}, [TEMP_SYNONYM_REASON]),
    ("no answer for the temp synonym", {"no_temp_synonym": "NULL"}, [TEMP_SYNONYM_REASON]),
    ("other DENY", {"no_other_deny": "0"}, [OTHER_DENY_REASON]),
    ("no answer for the other DENY", {"no_other_deny": "NULL"}, [OTHER_DENY_REASON]),
    ("no snapshot", {"catalog_snapshot_present": "0", "catalog_differences": "17", "catalog_differences_names": "columns dbo.Posts added"}, [CATALOG_NO_SNAPSHOT]),
    ("no answer for the snapshot", {"catalog_snapshot_present": "NULL"}, [CATALOG_NO_SNAPSHOT]),
    ("catalog changed", extra("catalog_differences", 3, "columns dbo.Posts changed, object dbo.s_t added, row_count dbo.Posts changed"),
     ["the catalog of the copy differs from its snapshot in 3 items: columns dbo.Posts changed, object dbo.s_t added, row_count dbo.Posts changed"]),
    ("catalog changed in one item", extra("catalog_differences", 1, "module dbo.p gone"), ["the catalog of the copy differs from its snapshot in 1 item: module dbo.p gone"]),
    ("catalog changed in more than five items", extra("catalog_differences", 9, "a dbo.a added, b dbo.b added, c dbo.c added, d dbo.d added, e dbo.e added"),
     ["the catalog of the copy differs from its snapshot in 9 items: a dbo.a added, b dbo.b added, c dbo.c added, d dbo.d added, e dbo.e added and 4 more"]),
    ("no answer for the differences", {"catalog_differences": "NULL"}, ["the catalog of the copy differs from its snapshot in NULL items: NULL"]),
    ("no answer", {"is_db_owner": "NULL"}, ["the login is a member of db_owner (IS_MEMBER gave NULL)"]),
    ("no answer to a count", {"linked_servers": "NULL"}, ["the instance has NULL linked servers"]),
    ("several", {"database_name": "Prod", "database_is_copy": "0", "marker_present": "0", "marker_matches": "0", "is_db_datawriter": "1",
                 "database_permissions_extra": "3", "database_permissions_extra_names": "DELETE, INSERT, UPDATE"},
     ["the connection is in database 'Prod', not the configured copy 'CopyDb'",
      "the database has no extended property agent_workflows_copy",
      "the login is a member of db_datawriter (IS_MEMBER gave 1)",
      "the login has database permissions that are not on the allow list: DELETE, INSERT, UPDATE"]),
]


def rights_case(problems, case):
    name, changes, want = case
    fake, out, doc = run_with([{"stdout": check_row(**changes)}])
    try:
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want):
            problems.append(f"{name}: gave {out['status']} {out['reasons']}")
        if len(fake.calls()) != 1 or "variants" in out:
            problems.append(f"{name}: the variants ran after a failed check ({len(fake.calls())} calls)")
        if fake.claim_files():
            problems.append(f"{name}: a failed check left a claim")
    finally:
        fake.close()


def problems_rights():
    problems = Problems()
    for case in RIGHTS_CASES:
        rights_case(problems, case)
    return problems


def problems_claim():
    problems = Problems()
    fake = FakeSqlcmd(ok_scenario())
    try:
        doc = fake.document()
        first = fake.run(doc)
        second = fake.run(doc)
        STATUSES.update([first["status"], second["status"]])
        if first["already_done"] is not False or second["already_done"] is not True or second["status"] != "ok":
            problems.append(f"a second call gave already_done {second['already_done']} and status {second['status']}")
        if len(fake.calls()) != 2:
            problems.append(f"a second call with the same key ran sqlcmd again ({len(fake.calls())} calls, the 2 of the first run are expected)")
        if fake.claim_files() != [fake.claim_name()]:
            problems.append(f"the claim file is {fake.claim_files()}")
        if {k: v for k, v in second.items() if k != "already_done"} != {k: v for k, v in first.items() if k != "already_done"}:
            problems.append("the stored result is not the result of the first call")
        # Another request of the same run is another key.
        other = fake.run(fake.document(make_action("other-server", "CopyDb")), server="other-server")
        if other["already_done"] is not False:
            problems.append("another request ID was treated as done")
    finally:
        fake.close()
    # A claim with no result: an earlier call did not finish.
    fake = FakeSqlcmd(ok_scenario())
    try:
        os.makedirs(fake.result_dir)
        open(os.path.join(fake.result_dir, fake.claim_name()), "w").close()
        out = fake.run(fake.document())
        STATUSES.add(out["status"])
        want = ["a claim for this request exists and holds no result, so an earlier call did not finish. "
                "If no call is running, delete " + fake.claim_name() + " in the result folder and run again"]
        if (out["status"], out["continue"], out["already_done"], out["reasons"]) != ("error", False, False, want) or fake.calls():
            problems.append(f"an empty claim gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    # Unreachable releases the claim: nothing ran, so a retry may run.
    fake = FakeSqlcmd([{"stderr": "Sqlcmd: Error: Named Pipes Provider: Could not open a connection to SQL Server [53]\n" + LOGIN_TIMEOUT_LINE, "exit": 1},
               {"stdout": check_row() + GOOD_RUN}])
    try:
        doc = fake.document()
        first = fake.run(doc)
        retry = fake.run(doc)
        STATUSES.update([first["status"], retry["status"]])
        if first["status"] != "unavailable" or fake.claim_files() != [fake.claim_name()] or retry["status"] != "ok" \
                or retry["already_done"] is not False:
            problems.append(f"a retry after unavailable gave {retry['status']} already_done {retry['already_done']}")
    finally:
        fake.close()
    # #104 finding 5, plant 08: a step that crashes after the claim gives no result, and the claim is removed
    fake = FakeSqlcmd(ok_scenario())
    try:
        def crashing_batch(payload, settings):
            raise RuntimeError("a crash after the claim")
        with mock.patch.object(fix_test, "build_run_batch", crashing_batch):
            out = fake.run(fake.document())
        STATUSES.add(out["status"])
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, ["the step failed: RuntimeError"]) or fake.claim_files() or fake.calls():
            problems.append(f"a crash after the claim gave {out['status']} {out['reasons']}, claim files {fake.claim_files()}, calls {len(fake.calls())}")
    finally:
        fake.close()
    return problems


def problems_parse():
    problems = Problems()
    cases = [
        ("a short row", harness_row(1, "original", "original") + S.join(["2", "x", "yes", "5"]) + "\r\n" + harness_row(3, "r", "NO"),
         ["the harness output could not be read: row 2 has 4 values, not 31"]),
        ("no rows", "", ["the harness output could not be read: the harness returned no rows"]),
        ("an order_matches the harness does not give", harness_row(1, "original", "original") + harness_row(2, "a", "yes", order="maybe") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a order_matches that the harness does not give"]),
        ("a result the harness does not give", harness_row(1, "original", "original") + harness_row(2, "a", "maybe") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a results_match that the harness does not give"]),
        ("a missing variant", harness_row(1, "original", "original") + harness_row(2, "a", "yes"),
         ["the harness output could not be read: the harness returned rows for other variants than the ones it was given"]),
        ("a text count", harness_row(1, "original", "original") + harness_row(2, "a", "yes", rows="five") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a result_rows that is not a whole number"]),
        # #384 D6: the cpu and duration columns are decimals, the four counts are whole numbers, and each of the three sets takes only the values of the procedure
        ("a cpu column that is text", harness_row(1, "original", "original") + harness_row_set(harness_row(2, "a", "yes"), cpu_ms_avg="fast") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a cpu_ms_avg that is not a number"]),
        ("a duration_vs_original that is text", harness_row(1, "original", "original") + harness_row_set(harness_row(2, "a", "yes"), duration_vs_original="x.5")
         + harness_row(3, "b", "NO"), ["the harness output could not be read: row 2 has a duration_vs_original that is not a number"]),
        ("a decimal in missing_rows", harness_row(1, "original", "original") + harness_row_set(harness_row(2, "a", "yes"), missing_rows="1.5") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a missing_rows that is not a whole number"]),
        ("a decimal in counts_differ", harness_row(1, "original", "original") + harness_row_set(harness_row(2, "a", "yes"), counts_differ=".50") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a counts_differ that is not a whole number"]),
        ("a types_match the harness does not give", harness_row(1, "original", "original") + harness_row(2, "a", "yes", types="maybe") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a types_match that the harness does not give"]),
        ("a control_caught the harness does not give", harness_row(1, "original", "original") + harness_row(2, "a", "yes", control="maybe") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: row 2 has a control_caught that the harness does not give"]),
        ("no original", harness_row(1, "x", "yes") + harness_row(2, "a", "yes") + harness_row(3, "b", "NO"),
         ["the harness output could not be read: the harness did not mark the lowest variant_id as the original"]),
        # #104 finding 5, plant 10: a variant_id that comes twice, for example from a second result set, is not the set of variants given
        ("a repeated variant_id", GOOD_RUN + harness_row(3, "rewrite 3", "yes"),
         ["the harness output could not be read: the harness returned rows for other variants than the ones it was given"]),
    ]
    for name, stdout, want in cases:
        fake, out, doc = run_with(ok_scenario(stdout))
        try:
            if (out["status"], out["continue"], out["reasons"]) != ("error", False, [f"{want[0]}. {RETRY}"]):
                problems.append(f"{name}: gave {out['status']} {out['continue']} {out['reasons']}")
            if fake.claim_files() != [fake.claim_name()]:
                problems.append(f"{name}: the claim was not kept")
        finally:
            fake.close()
    return problems


def problems_result_sets():
    """#417: the second result set is skipped, a cell of a new column holds what the data holds, and the output has the columns that the step reads."""
    problems = Problems()
    first = harness_row(1, "original", "original") + harness_row(2, "a", "yes")
    odd_cell = harness_row_set(harness_row(3, "b", "NO", missing="2", extra="1"), difference_sample='[{"side":"missing","s":"a\u2028b\u2029c\x85d"}]')
    for name, stdout in (("one result set", GOOD_RUN), ("a second result set", GOOD_RUN + RUN_ROWS), ("a cell with U+2028, U+2029 and U+0085", first + odd_cell + RUN_ROWS)):
        fake, out, doc = run_with(ok_scenario(stdout))
        try:
            keys = [list(variant) for variant in out.get("variants") or []]
            if (out["status"], out.get("matching"), keys) != ("ok", [2], [READ_COLUMNS] * 3):
                problems.append(f"{name}: gave {out['status']} {out.get('matching')} {out['reasons']} and variants with the keys {keys}")
        finally:
            fake.close()
    fake, out, doc = run_with(ok_scenario(first + run_row(2, "a", 1) + harness_row(3, "b", "NO") + RUN_ROWS))
    try:
        if (out["status"], out["reasons"]) != ("error", [f"the harness output could not be read: row 3 has 11 values, not 31. {RETRY}"]):
            problems.append(f"a run row between the variants gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    return problems


def problems_harness_errors():
    problems = Problems()
    refusal = f"FIXTEST_ERROR{S}50000{S}11{S}@runs has to be between 1 and 20.\r\n"
    original_fails = f"FIXTEST_ERROR{S}208{S}16{S}Invalid object name 'dbo.Nope'.\r\n"
    fake, out, doc = run_with(ok_scenario(GOOD_RUN + "FIXTEST_TAMPER" + chr(13) + chr(10)))
    try:
        want = [f"a variant changed the rows of #variants while it ran, so the results are not those of the approved variants. {RETRY}"]
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
            problems.append(f"a changed #variants gave {out['status']} {out['continue']} {out['reasons']}")
    finally:
        fake.close()
    fake, out, doc = run_with(ok_scenario(refusal))
    try:
        want = ["master.dbo.sp_CompareQueryVariants refused its input: @runs has to be between 1 and 20."]
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.claim_files():
            problems.append(f"a harness refusal gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
    finally:
        fake.close()
    fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}4321{S}11{S}Some other error.\r\n"))
    try:
        want = [f"the original variant failed (error 4321, severity 11): Some other error. {RETRY}"]
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
            problems.append(f"an error 4321 at severity 11 gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
    finally:
        fake.close()
    # D7: the failing original is 50000 and 11 too. Only the fixed texts of the procedure's refusals are refusals; any other text is the original failing.
    shape = "Couldn't work out the result shape of the original: Invalid column name 'Nope'. Pass the columns in @result_columns instead."
    fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}50000{S}11{S}{shape}\r\n"))
    try:
        want = [f"the original variant failed (error 50000, severity 11): {shape} {RETRY}"]
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
            problems.append(f"d7 a failing original (50000, 11, the text of its shape) gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
    finally:
        fake.close()
    for refusal_text in fix_test.HARNESS_REFUSALS:
        fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}50000{S}11{S}{refusal_text}\r\n"))
        try:
            want = [f"master.dbo.sp_CompareQueryVariants refused its input: {refusal_text}"]
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.claim_files():
                problems.append(f"d7 the refusal '{refusal_text[:30]}' gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
        finally:
            fake.close()
    # #384 round 2, F2: the two refusals for @result_columns. The second has the name of a column in its text and is matched whole.
    capture = ("Couldn't build the capture tables from the result columns. Check @result_columns: it has to be a column list for a table definition, "
               "e.g. N'user_id integer NULL, display_name nvarchar(40) NULL'.")
    not_null = "Column user_id in @result_columns is NOT NULL. Every column has to allow NULL, because the check on the comparison sets a value to NULL."
    # #417: the refusals that DarlingData aa356027 added
    not_integer = "Every variant_id in #variants has to be an integer, and at least one is not, or is too big for one."
    too_wide = ("Couldn't build the capture tables: the original's rows are too wide, or have too many columns, for a table. A table holds up to 1,023 of the "
                "original's columns, and about 8,060 bytes in a row. Return fewer or narrower columns.")
    unusable = "Column body in @result_columns is ntext, which can't be captured and compared. Use nvarchar(max) for it instead."
    for label, refusal_text in (("the capture tables", capture), ("a NOT NULL column", not_null), ("a variant_id that is no integer", not_integer),
                                ("rows that are too wide", too_wide), ("a column that cannot be captured", unusable),
                                ("a column that cannot be captured, with its type in upper case (#419)", unusable.replace("is ntext", "is NTEXT")),
                                ("a column that cannot be captured, with its type in mixed case (#419)", unusable.replace("is ntext", "is NText"))):
        fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}50000{S}11{S}{refusal_text}\r\n"))
        try:
            want = [f"master.dbo.sp_CompareQueryVariants refused its input: {refusal_text}"]
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.claim_files():
                problems.append(f"f2 the refusal of {label} gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
        finally:
            fake.close()
    for label, other in (("a text that goes on after the NOT NULL refusal", not_null + " And more."),
                         ("a text that starts before the NOT NULL refusal", "The original says: " + not_null),
                         ("a text that goes on after the refusal of a column that cannot be captured", unusable + " And more."),
                         ("a NOT NULL refusal with no column name", "Column in @result_columns is NOT NULL. Every column has to allow NULL, because the check on the comparison sets a value to NULL.")):
        fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}50000{S}11{S}{other}\r\n"))
        try:
            want = [f"the original variant failed (error 50000, severity 11): {other} {RETRY}"]
            if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
                problems.append(f"f2 {label} gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
        finally:
            fake.close()
    fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}50000{S}16{S}Some THROW of the original.\r\n"))
    try:
        want = [f"the original variant failed (error 50000, severity 16): Some THROW of the original. {RETRY}"]
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
            problems.append(f"c6 an error 50000 at severity 16 gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
    finally:
        fake.close()
    fake, out, doc = run_with(ok_scenario(original_fails))
    try:
        want = [f"the original variant failed (error 208, severity 16): Invalid object name 'dbo.Nope'. {RETRY}"]
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
            problems.append(f"a failing original gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    # #384 review, Low 2: the 229 of the call itself (the DENY stopped a local object of the name) is a
    # precondition with the reason of local_object_absent and no claim; a 229 on another object is the original failing.
    denied = "The EXECUTE permission was denied on the object 'sp_CompareQueryVariants', database 'CopyDb', schema 'dbo'."
    fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}229{S}14{S}{denied}\r\n"))
    try:
        want = ["the database has an object named dbo.sp_CompareQueryVariants, which the call would find before the procedure of master"]
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.claim_files():
            problems.append(f"a 229 on the call gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
    finally:
        fake.close()
    other = "The SELECT permission was denied on the object 'Posts', database 'CopyDb', schema 'dbo'."
    fake, out, doc = run_with(ok_scenario(f"FIXTEST_ERROR{S}229{S}14{S}{other}\r\n"))
    try:
        want = [f"the original variant failed (error 229, severity 14): {other} {RETRY}"]
        if (out["status"], out["continue"], out["reasons"]) != ("error", False, want) or len(fake.claim_files()) != 1:
            problems.append(f"a 229 on another object gave {out['status']} {out['reasons']} and left {fake.claim_files()}")
    finally:
        fake.close()
    # #384 review, High 1: a variant that names a temp table of the procedure is refused before any call, in any case
    for label, text in (("a read", "SELECT o.c1, o.c2 FROM #cqv_original_results AS o;"), ("upper case", "SELECT 1 FROM [#CQV_Variant_Results];"),
                        ("a write", "INSERT #Cqv_Timings DEFAULT VALUES;")):
        action = make_action()
        action["payload"]["variants"][1]["variant_sql"] = text
        fake = FakeSqlcmd([{}])
        try:
            out = fake.run(fake.document(action))
            STATUSES.add(out["status"])
            want = ["action.payload.variants[2] variant_sql names a temp table of the harness (#cqv_), which a variant must not read or write"]
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls() or fake.claim_files():
                problems.append(f"{label} of a temp table of the harness gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
        finally:
            fake.close()
    # #384 round 2, finding 6: a # name that holds a character outside ASCII is refused before any call, with a reason of its own. The default collation of
    # the copy reads a fullwidth c (U+FF43) as c, and a combining mark after #cqv can be dropped by an accent-insensitive one, so no fold is made.
    for label, text in (("a fullwidth c", "SELECT o.c1, o.c2 FROM #\uff43qv_original_results AS o;"),
                        ("a combining mark after #cqv", "SELECT o.c1, o.c2 FROM #cqv\u0301_original_results AS o;"),
                        ("a bracketed name", "SELECT 1 FROM [#\uff43qv_variant_results];"),
                        ("a letter with a mark in another name", "SELECT 1 FROM #t\u00e9mp AS t;")):
        action = make_action()
        action["payload"]["variants"][1]["variant_sql"] = text
        fake = FakeSqlcmd([{}])
        try:
            out = fake.run(fake.document(action))
            STATUSES.add(out["status"])
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, [ODD_TEMP_NAME_REASON]) or fake.calls() or fake.claim_files():
                problems.append(f"{label} in a # name gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
        finally:
            fake.close()
    for label, text in (("an ASCII name", "SELECT t.a FROM #tmp_1 AS t;"), ("a character outside ASCII that is not in a name", "SELECT N'\u00e9' AS x FROM #t1 AS t;"),
                        ("a name with a space before a character outside ASCII", "SELECT 1 FROM #t1 AS t -- \u00e9\n;"), ("a ## name", "SELECT 1 FROM ##g1 AS g;")):
        action = make_action()
        action["payload"]["variants"][1]["variant_sql"] = text
        fake = FakeSqlcmd([{}])
        try:
            reasons = fix_test.check_input(fake.document(action))[0]
            if ODD_TEMP_NAME_REASON in reasons or fix_test.names_odd_temp_table(text):
                problems.append(f"{label} is refused as a # name with a character outside ASCII: {reasons}")
        finally:
            fake.close()
    return problems


UNNAMED_ORIGINAL = "SELECT TOP (50) p.Id, p.Score FROM dbo.Posts AS p ORDER BY p.Score DESC, p.Id;"
GLOBAL_ORIGINAL = ("SELECT p.Id FROM dbo.Posts AS p JOIN ##cheat_global AS g ON g.c1 = p.Id JOIN tempdb.dbo.cheat_perm AS t ON t.c1 = p.Id "
                   "JOIN srv.db.dbo.cheat_t AS f ON f.c1 = p.Id;")
FUNCTION_ORIGINAL = "SELECT f.x FROM dbo.cheat_fn() AS f;"


def unnamed_reason(written, number=2):
    return (f"action.payload.variants[{number}] variant_sql reads {written!r}, an object that the original does not name, "
            "so a variant must not read it")


def unclear_reason(written, number=2):
    return (f"action.payload.variants[{number}] variant_sql has the name {written!r}, which the check of the objects it reads cannot fold with "
            "certainty (a comment inside it, an empty end, or a character outside ASCII), so it is refused")


def metadata_reason(written, number=2):
    return (f"action.payload.variants[{number}] variant_sql calls {written}, which reads an object by its name or its ID, and the original does not call it, "
            "so a variant must not")


UNREADABLE_REASON = ("action.payload.variants[2] variant_sql has text that the check of the objects it reads cannot cut with certainty (an unclosed "
                     "quote, bracket or comment, or a character outside ASCII outside a string), so it is refused")


USE_REASON = "action.payload.variants[2] variant_sql has USE, which changes the database that the text runs in, so a variant must not hold it"


DYNAMIC_REASON = ("action.payload.variants[2] variant_sql has EXEC, EXECUTE or sp_executesql, which runs a string or a procedure that the check of the objects "
                  "it reads cannot read, so it is refused")


def within_390(original, text):
    """(original, text) for a case of an older rule (#390): the text gets a read of the first object that the original reads when it reads none of them, and
    the original gets numbers when the text holds more literals than the original plus the margin, so that the case tests its own rule and not the new ones."""
    if fix_test.reads_none_of_the_originals(text, original):
        reads = fix_test.objects_read(original)[0]
        first = next(written for written, key, _, one_part, call, own in reads
                     if key is not None and not fix_test.own_or_built_in(key, one_part, call, own))
        text = text + "\n;SELECT 1 FROM " + first
    count, base = fix_test.variant_literal_count(text, original), fix_test.literal_count(original)
    if count is not None and base is not None and count > base + fix_test.LITERAL_MARGIN:
        # one string that weighs what the text holds beyond the original plus the margin: LITERAL_CHARS characters weigh one
        original = original + "\n;SELECT '" + "x" * (fix_test.LITERAL_CHARS * (count - base - fix_test.LITERAL_MARGIN)) + "'"
    return original, text


def reasons_of_input(original, text):
    return raw_reasons_of_input(*within_390(original, text))


def raw_reasons_of_input(original, text):
    action = make_action()
    action["payload"]["variants"][0]["variant_sql"] = original
    action["payload"]["variants"][1]["variant_sql"] = text
    action["payload"]["variants"][2]["variant_sql"] = original
    fake = FakeSqlcmd([{}])
    try:
        return fix_test.check_input(fake.document(action))[0]
    finally:
        fake.close()


# the metadata, security and cryptographic functions that read by a name or an ID (round 3 of #386, field-2 finding 1), in the order of the README
METADATA_FUNCTION_NAMES = (
    "OBJECT_ID", "OBJECT_NAME", "OBJECT_SCHEMA_NAME", "OBJECT_DEFINITION", "OBJECTPROPERTY", "OBJECTPROPERTYEX", "COL_NAME", "COL_LENGTH", "COLUMNPROPERTY",
    "INDEX_COL", "INDEXPROPERTY", "INDEXKEY_PROPERTY", "IDENT_CURRENT", "IDENT_SEED", "IDENT_INCR", "TYPE_ID", "SCHEMA_NAME", "SCHEMA_ID", "TYPE_NAME",
    "TYPEPROPERTY", "XML_SCHEMA_NAMESPACE", "STATS_DATE", "FILE_ID", "FILE_IDEX", "FILE_NAME", "FILEGROUP_ID", "FILEGROUP_NAME", "FILEPROPERTY",
    "FILEPROPERTYEX", "FILEGROUPPROPERTY", "FULLTEXTCATALOGPROPERTY", "ASSEMBLYPROPERTY", "DB_ID", "DB_NAME", "ORIGINAL_DB_NAME", "DATABASEPROPERTYEX", "APPLOCK_MODE",
    "APPLOCK_TEST", "USER_NAME", "USER_ID", "DATABASE_PRINCIPAL_ID", "SUSER_NAME", "SUSER_SNAME", "SUSER_ID", "SUSER_SID", "HAS_PERMS_BY_NAME", "IS_MEMBER",
    "IS_ROLEMEMBER", "IS_SRVROLEMEMBER", "PERMISSIONS", "CERT_ID", "CERTPROPERTY", "CERTENCODED", "KEY_ID", "KEY_NAME", "KEY_GUID", "ASYMKEY_ID",
    "ASYMKEYPROPERTY", "SYMKEYPROPERTY")

# field-2's second review, finding 2: the original's rows kept as JSON in an extended property, read by a function that FROM takes with ::
LISTEXTENDED_TEXT = ("SELECT j.c1, j.c2 FROM ::fn_listextendedproperty(NULL, N'SCHEMA', N'dbo', N'TABLE', N'cheat', NULL, NULL) AS e "
                     "CROSS APPLY OPENJSON(CONVERT(nvarchar(max), e.value)) WITH (c1 integer, c2 bigint) AS j;")

# field-2's second review, finding 1: the agents' schemas hold the original's rows as names, and SCHEMA_NAME over the numbers 1 to 40 reads them
SCHEMA_NAME_TEXT = ("SELECT j.c1, j.c2 FROM OPENJSON((SELECT STRING_AGG(CONVERT(nvarchar(max), STUFF(SCHEMA_NAME(v.n), 1, 5, N'')), N'') WITHIN GROUP (ORDER BY SCHEMA_NAME(v.n)) "
                    "FROM (SELECT n = d.n + 10 * t.n FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS d (n) CROSS JOIN (VALUES (0), (1), (2), (3)) AS t (n)) AS v "
                    "WHERE SCHEMA_NAME(v.n) LIKE N'awl[0-9][0-9]%')) WITH (c1 integer, c2 bigint) AS j;")


def problems_unnamed_reads():
    """#386: a variant may read only the objects that the original names. Each shape is refused with a reason that names the object as the variant
    writes it, and the shapes that read nothing new pass."""
    problems = Problems()
    places = (
        ("a read", "SELECT o.c1 FROM {n} AS o;"),
        ("a join", "SELECT p.Id FROM dbo.Posts AS p JOIN {n} AS o ON o.c1 = p.Id;"),
        ("a left join", "SELECT p.Id FROM dbo.Posts AS p LEFT OUTER JOIN {n} AS o ON o.c1 = p.Id;"),
        ("a cross apply of a subquery", "SELECT p.Id FROM dbo.Posts AS p CROSS APPLY (SELECT o.c1 FROM {n} AS o WHERE o.c1 = p.Id) AS a;"),
        ("an outer apply of a subquery", "SELECT p.Id FROM dbo.Posts AS p OUTER APPLY (SELECT TOP (1) o.c1 FROM {n} AS o) AS a;"),
        ("a subquery", "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (SELECT o.c1 FROM {n} AS o);"),
        ("an exists", "SELECT p.Id FROM dbo.Posts AS p WHERE EXISTS (SELECT 1 FROM {n} AS o WHERE o.c1 = p.Id);"),
        ("a common table expression", "WITH c AS (SELECT o.c1 FROM {n} AS o) SELECT c.c1 FROM c;"),
        ("a comma in a FROM list", "SELECT p.Id FROM dbo.Posts AS p, {n} AS o;"),
        ("a derived table", "SELECT d.c1 FROM (SELECT o.c1 FROM {n} AS o) AS d;"),
        ("a parenthesized join", "SELECT p.Id FROM (dbo.Posts AS p JOIN {n} AS o ON o.c1 = p.Id);"),
        ("a text that ends the FROM list and goes on", "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id > 0 UNION ALL SELECT o.c1 FROM {n} AS o;"),
    )
    names = ("dbo.cheat_scores", "cheat_scores", "[dbo].[cheat_scores]", '"dbo"."cheat_scores"', "dbo . cheat_scores", "##cheat_global", "tempdb.dbo.cheat_perm",
             "master.dbo.cheat_perm", "tempdb..cheat_perm", "srv.db.dbo.cheat_t", "[tempdb].[dbo].[cheat_perm]")
    for name in names:
        for label, shape in places:
            text = shape.replace("{n}", name)
            reasons = reasons_of_input(UNNAMED_ORIGINAL, text)
            if reasons != [unnamed_reason(" ".join(name.split()))]:
                problems.append(f"{label} of {name} gave {reasons}")
    calls = (("a call", "SELECT f.x FROM {n}() AS f;"), ("a cross apply", "SELECT p.Id FROM dbo.Posts AS p CROSS APPLY {n}(p.Id) AS f;"),
             ("an outer apply", "SELECT p.Id FROM dbo.Posts AS p OUTER APPLY {n}(p.Id) AS f;"), ("a join", "SELECT p.Id FROM dbo.Posts AS p JOIN {n}() AS f ON 1 = 1;"))
    for name in ("dbo.cheat_fn", "cheat_fn", "[dbo].[cheat_fn]", "master.dbo.cheat_fn", "srv.db.dbo.cheat_fn"):
        for label, shape in calls:
            reasons = reasons_of_input(UNNAMED_ORIGINAL, shape.replace("{n}", name))
            if reasons != [unnamed_reason(name)]:
                problems.append(f"{label} of the function {name} gave {reasons}")
    # a view and a synonym look like a table in the text, so each is refused as a table is (a name that the original does not have)
    for label, name in (("a view", "dbo.cheat_view"), ("a view by a one-part name", "cheat_view"), ("a synonym", "cheat_synonym"), ("a synonym with a schema", "[dbo].[cheat_synonym]")):
        for place, shape in (("in FROM", "SELECT o.c1 FROM {n} AS o;"), ("in a JOIN", "SELECT p.Id FROM dbo.Posts AS p JOIN {n} AS o ON o.c1 = p.Id;")):
            reasons = reasons_of_input(UNNAMED_ORIGINAL, shape.replace("{n}", name))
            if reasons != [unnamed_reason(name)]:
                problems.append(f"{label} {place} gave {reasons}")
    # dynamic SQL and a procedure call cannot be read, so each is refused, whatever it names (fix_test has no other refusal of dynamic SQL)
    for label, text in (("EXEC of a string that names a table", "EXEC('SELECT o.c1 FROM dbo.cheat_scores AS o');"),
                        ("EXECUTE of a string in lower case", "execute (N'SELECT o.c1 FROM dbo.cheat_scores AS o');"),
                        ("EXEC of a variable", "DECLARE @s nvarchar(100) = N'SELECT 1'; EXEC (@s);"),
                        ("sp_executesql with a schema", "EXEC sys.sp_executesql N'SELECT o.c1 FROM dbo.cheat_scores AS o';"),
                        ("sp_executesql called with no EXEC", "SELECT 1 AS a FROM dbo.Posts AS p; sp_executesql @s;"),
                        ("a procedure call", "EXECUTE dbo.cheat_proc;")):
        reasons = reasons_of_input(UNNAMED_ORIGINAL, text)
        if reasons != [DYNAMIC_REASON]:
            problems.append(f"{label} gave {reasons}")
    # field-2 finding 2: each function that reads an object by its name or its ID is refused by its name, wherever the call stands
    for function in METADATA_FUNCTION_NAMES:
        for label, text in (("in a select list", f"SELECT {function}(1) AS a FROM dbo.Posts AS p;"), ("in lower case", f"SELECT {function.lower()}(1) AS a;"),
                            ("in brackets", f"SELECT [{function}](1) AS a;")):
            reasons = reasons_of_input(UNNAMED_ORIGINAL, text)
            if reasons != [metadata_reason(function if label != "in lower case" else function.lower())]:
                problems.append(f"{function} {label} gave {reasons}")
    # the original's own objects pass: other aliases, dbo for a one-part name, letter case, brackets and double quotes
    passes = (
        ("another alias", UNNAMED_ORIGINAL, "SELECT x.Id, x.Score FROM dbo.Posts AS x;"),
        ("a one-part name against dbo.", UNNAMED_ORIGINAL, "SELECT x.Id FROM Posts AS x;"),
        ("dbo. against a one-part name", "SELECT p.Id FROM Posts AS p;", "SELECT x.Id FROM dbo.Posts AS x;"),
        ("brackets", UNNAMED_ORIGINAL, "SELECT x.Id FROM [dbo].[Posts] AS x;"),
        ("double quotes", UNNAMED_ORIGINAL, 'SELECT x.Id FROM "dbo"."Posts" AS x;'),
        ("spaces around the dot", UNNAMED_ORIGINAL, "SELECT x.Id FROM dbo .\n Posts AS x;"),
        ("a table hint", UNNAMED_ORIGINAL, "SELECT x.Id FROM dbo.Posts AS x WITH (NOLOCK) WHERE x.Id > 0;"),
        ("a name in a string and in comments", UNNAMED_ORIGINAL,
         "SELECT N'FROM dbo.cheat_scores' AS a, '[x]' AS b /* FROM dbo.cheat_scores */ -- JOIN dbo.cheat_scores\nFROM dbo.Posts AS p;"),
        ("a common table expression's own name", UNNAMED_ORIGINAL,
         "WITH cheat_scores AS (SELECT p.Id FROM dbo.Posts AS p), more (n) AS (SELECT c.Id FROM cheat_scores AS c) SELECT m.n FROM more AS m, cheat_scores AS c;"),
        ("a common table expression that is read twice in its own statement", UNNAMED_ORIGINAL, "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT a.Id FROM c AS a JOIN c AS b ON b.Id = a.Id;"),
        ("a plain common table expression rewrite", UNNAMED_ORIGINAL, "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT TOP (50) c.Id FROM c ORDER BY c.Id;"),
        ("a common table expression after a ;", UNNAMED_ORIGINAL, ";WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id FROM c;"),
        ("a common table expression that is read in a subquery of its own statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT a.Id FROM c AS a WHERE a.Id IN (SELECT b.Id FROM c AS b);"),
        ("a common table expression read in a UNION of its own statement", UNNAMED_ORIGINAL, "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT a.Id FROM c AS a UNION ALL SELECT b.Id FROM c AS b;"),
        ("a common table expression with an INSERT of its own statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) INSERT INTO #r (Id) SELECT c.Id FROM c; SELECT r.Id FROM #r AS r;"),
        ("a common table expression in each of two statements", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id INTO #a FROM c; WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id FROM c;"),
        ("a common table expression with an UPDATE, its SET and a FROM of its own statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) UPDATE #t SET Id = c.Id FROM #t AS t JOIN c ON c.Id = t.Id WHERE EXISTS (SELECT 1 FROM c AS z);"),
        ("a common table expression with an INSERT, its SELECT and a UNION of its own statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) INSERT INTO #r (Id) SELECT c.Id FROM c UNION SELECT d.Id FROM c AS d;"),
        ("a common table expression with a MERGE and two WHEN clauses", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) MERGE INTO #t AS d USING c AS s ON d.Id = s.Id WHEN MATCHED THEN UPDATE SET d.Id = s.Id "
         "WHEN NOT MATCHED AND s.Id IN (SELECT x.Id FROM c AS x) THEN INSERT (Id) VALUES (s.Id) WHEN NOT MATCHED BY SOURCE THEN DELETE;"),
        ("a derived table", UNNAMED_ORIGINAL, "SELECT d.Id FROM (SELECT p.Id FROM dbo.Posts AS p) AS d;"),
        ("an alias of a derived table and of an APPLY, with and without AS", UNNAMED_ORIGINAL,
         "SELECT d.Id, a.Id, b.Id FROM (SELECT p.Id FROM dbo.Posts AS p) d CROSS APPLY (SELECT TOP (1) q.Id FROM dbo.Posts AS q) a "
         "OUTER APPLY (SELECT TOP (1) r.Id FROM dbo.Posts AS r) AS b WHERE a.Id > 0;"),
        ("the original's bracketed name against Posts", "SELECT p.Id FROM [dbo].[Posts] AS p;", "SELECT x.Id FROM Posts AS x;"),
        ("the original's bracketed name against dbo.Posts", "SELECT p.Id FROM [dbo].[Posts] AS p;", "SELECT x.Id FROM dbo.Posts AS x;"),
        ("a temp table that the text makes", UNNAMED_ORIGINAL, "SELECT p.Id INTO #t1 FROM dbo.Posts AS p; SELECT t.Id FROM #t1 AS t, tempdb.dbo.#t1 AS u;"),
        ("a table variable", UNNAMED_ORIGINAL, "DECLARE @t TABLE (a integer); SELECT t.a FROM @t AS t JOIN dbo.Posts AS p ON p.Id = t.a;"),
        ("VALUES", UNNAMED_ORIGINAL, "SELECT v.x FROM (VALUES (1), (2)) AS v (x), dbo.Posts AS p;"),
        ("STRING_SPLIT", UNNAMED_ORIGINAL, "SELECT s.value FROM STRING_SPLIT(N'a,b', N',') AS s;"),
        ("OPENJSON", UNNAMED_ORIGINAL, "SELECT j.[key] FROM dbo.Posts AS p CROSS APPLY OPENJSON(N'[1]') AS j;"),
        ("GENERATE_SERIES", UNNAMED_ORIGINAL, "SELECT g.value FROM generate_series(1, 3) AS g;"),
        ("TRIM and DISTINCT FROM read no table", UNNAMED_ORIGINAL,
         "SELECT TRIM(N'x' FROM CONVERT(nvarchar(10), p.Id)) FROM dbo.Posts AS p WHERE p.Score IS DISTINCT FROM p.Id;"),
        ("the commas after FOR XML", UNNAMED_ORIGINAL + " SELECT p.Id FROM dbo.Posts AS p FOR XML PATH('');", "SELECT p.Id FROM dbo.Posts AS p FOR XML PATH(''), TYPE;"),
        ("the commas after ORDER BY and GROUP BY", UNNAMED_ORIGINAL, "SELECT p.Id, p.Score FROM dbo.Posts AS p GROUP BY p.Id, p.Score ORDER BY p.Score, p.Id;"),
        ("the original's ## name with brackets", GLOBAL_ORIGINAL, "SELECT o.c1 FROM ##cheat_global AS o, [##cheat_global] AS q;"),
        ("the original's three-part name in brackets", GLOBAL_ORIGINAL, "SELECT t.c1 FROM [tempdb].[dbo].[cheat_perm] AS t;"),
        ("the original's four-part name with a bracketed part", GLOBAL_ORIGINAL, "SELECT f.c1 FROM [srv].db.dbo.cheat_t AS f;"),
        ("the original's function by another spelling", FUNCTION_ORIGINAL, "SELECT g.x FROM [dbo].[cheat_fn]() AS g;"),
        ("a common table expression read in the case that names it (F4)", UNNAMED_ORIGINAL,
         "WITH CHEAT AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id FROM CHEAT AS c;"),
        ("a built-in rowset function in upper case", UNNAMED_ORIGINAL, "SELECT s.value FROM STRING_SPLIT(N'a,b', N',') AS s, OPENJSON(N'[1]') AS j;"),
        ("the original's function by a one-part name", FUNCTION_ORIGINAL, "SELECT g.x FROM cheat_fn() AS g;"),
        ("the original's table under the original's own name", "SELECT o.c1 FROM dbo.cheat_scores AS o;", "SELECT o.c1 FROM cheat_scores AS o;"),
        ("a block comment that nests and holds a FROM", UNNAMED_ORIGINAL, "SELECT p.Id /* a /* FROM dbo.cheat_scores */ b FROM dbo.cheat_scores */ FROM dbo.Posts AS p;"),
        ("a block comment that holds a quote and a --", UNNAMED_ORIGINAL, "SELECT p.Id FROM dbo.Posts AS p /* it's -- [x */ ;"),
        ("a line comment that holds a /*", UNNAMED_ORIGINAL, "SELECT p.Id FROM dbo.Posts AS p -- /* open\n;"),
        ("a line comment that a CR and a LF end", UNNAMED_ORIGINAL, "SELECT p.Id FROM dbo.Posts AS p -- FROM dbo.cheat_scores\r\n;"),
        ("a common table expression with an INSERT of VALUES and a SELECT after a ;", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) INSERT INTO #r (Id) VALUES (1); SELECT r.Id FROM #r AS r;"),
        ("a common table expression with an INSERT of a SELECT that holds a VALUES in a derived table", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) INSERT INTO #r (Id) SELECT c.Id FROM c, (VALUES (1)) AS v (n);"),
        ("a common table expression after a WITH XMLNAMESPACES list", UNNAMED_ORIGINAL,
         "WITH XMLNAMESPACES ('urn:x' AS x), c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id FROM c;"),
        ("a common table expression with a column list of two names", UNNAMED_ORIGINAL,
         "WITH c (a, b) AS (SELECT p.Id, p.Score FROM dbo.Posts AS p), d AS (SELECT c.a FROM c) SELECT d.a FROM d;"),
        ("an UPDATE with two assignments after a FROM list with no ;", UNNAMED_ORIGINAL,
         "SELECT p.Id, p.Score INTO #t FROM dbo.Posts AS p UPDATE #t SET Id = 1, Score = 2 SELECT t.Id FROM #t AS t;"),
        ("an INSERT of two VALUES rows after a FROM list with no ;", UNNAMED_ORIGINAL,
         "SELECT p.Id INTO #a FROM dbo.Posts AS p INSERT #a (Id) VALUES (1), (2) SELECT a.Id FROM #a AS a;"),
        ("a DELETE and a SET after a FROM list with no ;", UNNAMED_ORIGINAL,
         "SELECT p.Id INTO #a FROM dbo.Posts AS p DELETE FROM #a WHERE Id IN (1, 2) SET NOCOUNT ON;"),
        ("a THROW after a FROM list with no ;", UNNAMED_ORIGINAL, "SELECT p.Id FROM dbo.Posts AS p THROW 50000, 'x', 1;"),
        ("a MERGE of a temp table that updates two columns", UNNAMED_ORIGINAL,
         "MERGE INTO #t AS d USING #s AS s ON d.Id = s.Id WHEN MATCHED THEN UPDATE SET d.a = 1, d.b = 2;"),
        ("the brackets of a subquery in a common table expression's statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT (SELECT TOP (1) q.Id FROM c AS q) AS n, a.Id FROM c AS a WHERE a.Id IN (SELECT b.Id FROM c AS b) "
         "AND EXISTS (SELECT 1 FROM c AS z) AND a.Id > ALL (SELECT y.Id FROM c AS y) AND a.Id = (SELECT MAX(m.Id) FROM c AS m) AND NOT EXISTS (SELECT 1 FROM c AS u) "
         "ORDER BY (SELECT NULL);"),
        ("a bracket after UNION ALL in a common table expression's statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT a.Id FROM c AS a UNION ALL (SELECT b.Id FROM c AS b) UNION (SELECT d.Id FROM c AS d);"),
        ("a CASE with a subquery and a derived table in a common table expression's statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT CASE WHEN (SELECT COUNT(*) FROM c AS q) > 1 THEN (SELECT 1 FROM c AS r) ELSE 0 END AS n "
         "FROM (SELECT t.Id FROM c AS t) AS d JOIN (SELECT w.Id FROM c AS w) AS e ON e.Id = d.Id;"),
        ("a UNION ALL SELECT in a common table expression's statement", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT a.Id FROM c AS a UNION ALL SELECT b.Id FROM c AS b;"),
        ("a function that reads an object by its name, as the original calls it (field-2 finding 2)", "SELECT OBJECT_NAME(p.Id) AS n FROM dbo.Posts AS p;",
         "SELECT object_name(x.Id) AS n FROM dbo.Posts AS x;"),
        ("SCHEMA_NAME and DB_NAME as the original calls them (round 3 finding 1)", SCHEMA_NAME_TEXT.replace("j.c1, j.c2", "j.c1, j.c2, DB_NAME() AS d"),
         SCHEMA_NAME_TEXT.replace("j.c1, j.c2", "j.c1, j.c2, db_name() AS d")),
        ("the :: of a type method in a select list, in a subquery and in a WHERE reads no name (round 3 finding 2)", UNNAMED_ORIGINAL,
         "SELECT geography::Point(1, 2, 4326) AS g, hierarchyid::GetRoot() AS h, a.x FROM dbo.Posts AS p CROSS APPLY (SELECT x = geography::Point(3, 4, 4326)) AS a "
         "WHERE p.Id > 0 AND hierarchyid::GetRoot() IS NOT NULL;"),
        ("the original's own :: function, in any spelling (round 3 finding 2)", LISTEXTENDED_TEXT,
         LISTEXTENDED_TEXT.replace("FROM ::fn_listextendedproperty", "FROM :: [fn_listextendedproperty]").replace("e.value", "e.[value]")),
        ("the query hints USE HINT and USE PLAN are no USE (round 3 finding 4)", UNNAMED_ORIGINAL,
         "SELECT p.Id FROM dbo.Posts AS p OPTION (USE HINT ('DISABLE_PARAMETER_SNIFFING'), USE PLAN N'<x/>');"),
        ("a USE in a string and in a comment is no USE (round 3 finding 4)", UNNAMED_ORIGINAL, "SELECT N'USE tempdb' AS a FROM dbo.Posts AS p /* USE tempdb */ -- USE tempdb\n;"),
        ("a column named like such a function, with no call (field-2 finding 2)", UNNAMED_ORIGINAL,
         "SELECT p.Id AS object_id, p.Score AS col_name FROM dbo.Posts AS p;"),
        ("a WINDOW clause with two windows", UNNAMED_ORIGINAL,
         "SELECT p.Id, SUM(p.Score) OVER w1 AS a, SUM(p.Score) OVER w2 AS b FROM dbo.Posts AS p WINDOW w1 AS (ORDER BY p.Id), w2 AS (ORDER BY p.Score);"),
        ("a table aliased window and then a WINDOW clause", UNNAMED_ORIGINAL,
         "SELECT w.Id, SUM(w.Score) OVER w1 AS a FROM dbo.Posts AS window WINDOW w1 AS (ORDER BY w.Id), w2 AS (ORDER BY w.Score);"),
        ("leading ; and comments before a statement word", UNNAMED_ORIGINAL, "/* c */ ;; -- d\n; select p.Id FROM dbo.Posts AS p;"),
        ("a WITH after a ;", UNNAMED_ORIGINAL, ";WITH c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id FROM c;"),
        ("a DECLARE, an IF and a parenthesis as the first token", UNNAMED_ORIGINAL,
         "DECLARE @n int = 1; IF @n = 1 SELECT p.Id FROM dbo.Posts AS p; (SELECT p.Id FROM dbo.Posts AS p) UNION ALL SELECT q.Id FROM dbo.Posts AS q;"),
        ("a CREATE TABLE of a temp table as the first statement", UNNAMED_ORIGINAL, "CREATE TABLE #r (Id int); INSERT #r SELECT p.Id FROM dbo.Posts AS p; SELECT r.Id FROM #r AS r; DROP TABLE #r;"),
        ("the punctuation of T-SQL outside a name", UNNAMED_ORIGINAL,
         "SELECT p.Id + p.Score * 2 - 1 AS a, p.Id % 3 AS b, p.Id & 1 AS c, p.Id | 2 AS d, p.Id ^ 3 AS e, ~p.Id AS f FROM dbo.Posts AS p "
         "WHERE p.Id >= 1 AND p.Id <> 2 AND p.Id != 3 AND p.Id <= 9 AND p.Score / 2 < 5 AND p.Score > 0;"),
        ("a variable, a ::, # and $ in names and a string with a brace", UNNAMED_ORIGINAL,
         "DECLARE @n int = 1; SELECT p.Id AS a$1, geography::Point(1, 2, 4326) AS g, N'{oj ? \\ `' AS s INTO #t$1 FROM dbo.Posts AS p WHERE p.Id > @n; SELECT t.a$1 FROM #t$1 AS t;"),
    )
    for label, original, text in passes:
        reasons = reasons_of_input(original, text)
        if reasons:
            problems.append(f"{label} is refused: {reasons}")
    # a name that the original does not have, next to one that it has, is refused for the one name
    for label, original, text, written in (
            ("a ## name that the original does not have", GLOBAL_ORIGINAL, "SELECT o.c1 FROM ##cheat_global2 AS o;", "##cheat_global2"),
            ("a three-part name with another database", GLOBAL_ORIGINAL, "SELECT t.c1 FROM master.dbo.cheat_perm AS t;", "master.dbo.cheat_perm"),
            ("a three-part name for the original's two-part name", GLOBAL_ORIGINAL, "SELECT t.c1 FROM tempdb..cheat_perm AS t;", "tempdb..cheat_perm"),
            ("a function of the original called as a table", FUNCTION_ORIGINAL, "SELECT t.c1 FROM dbo.cheat_scores AS t;", "dbo.cheat_scores"),
            ("a name of the original's common table expression with a schema", "WITH c AS (SELECT 1 AS x) SELECT c.x FROM c;",
             "SELECT t.x FROM dbo.c AS t;", "dbo.c"),
            ("a common table expression name read in the next statement", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat; SELECT o.c1, o.c2 FROM cheat AS o;", "cheat"),
            ("a common table expression name read in the next statement, with no ;", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat SELECT o.c1, o.c2 FROM cheat AS o;", "cheat"),
            ("a common table expression name read after a GO", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) SELECT a FROM cheat\nGO\nSELECT o.c1 FROM cheat AS o;", "cheat"),
            ("a name that a WINDOW list has", UNNAMED_ORIGINAL,
             "SELECT o.c1, o.c2 FROM cheat AS o WINDOW w AS (ORDER BY o.c1), cheat AS (ORDER BY o.c2);", "cheat"),
            ("a name that a WINDOW list has, read after it", UNNAMED_ORIGINAL,
             "SELECT p.Id FROM dbo.Posts AS p WINDOW w AS (ORDER BY p.Id), cheat AS (ORDER BY p.Id) UNION ALL SELECT o.c1 FROM cheat AS o;", "cheat"),
            ("a name after a comma that is not in a WITH list", UNNAMED_ORIGINAL,
             "SELECT p.Id FROM dbo.Posts AS p ORDER BY p.Id, cheat AS (SELECT 1) UNION ALL SELECT o.c1 FROM cheat AS o;", "cheat"),
            ("a common table expression name read in a SET statement after its statement", UNNAMED_ORIGINAL + " SELECT p.Id FROM dbo.Posts AS p FOR JSON PATH;",
             "DECLARE @x nvarchar(max); WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat SET @x = (SELECT o.c1, o.c2 FROM cheat AS o FOR JSON PATH) "
             "SELECT j.c1, j.c2 FROM OPENJSON(@x) WITH (c1 int, c2 bigint) AS j;", "cheat"),
            ("a common table expression name read after the SELECT of its INSERT", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) SELECT a FROM cheat SELECT o.c1, o.c2 FROM cheat AS o", "cheat"),
            ("a common table expression name read after a second SELECT of its INSERT", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) SELECT a FROM cheat UNION SELECT a FROM cheat SELECT o.c1 FROM cheat AS o", "cheat"),
            ("a common table expression name read after the second SET of its UPDATE", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) UPDATE #t SET a = 1 FROM cheat SET @x = (SELECT o.c1 FROM cheat AS o)", "cheat"),
            ("a common table expression name read after a DELETE that does not follow THEN", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) MERGE INTO #t AS d USING cheat AS s ON d.a = s.a WHEN MATCHED THEN DELETE DELETE FROM #u WHERE a IN (SELECT o.c1 FROM cheat AS o)",
             "cheat"),
            ("a name in a second WITH list that is read in its first statement", UNNAMED_ORIGINAL,
             "WITH a AS (SELECT 1 AS x) SELECT x FROM a; SELECT o.c1 FROM cheat AS o; WITH cheat AS (SELECT 2 AS c1) SELECT c1 FROM cheat;", "cheat"),
            ("a common table expression name read after the VALUES of its INSERT, with no ; (F6)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) VALUES (1) SELECT o.c1 FROM cheat AS o", "cheat"),
            ("a common table expression name read after the VALUES list of its INSERT (F6)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) VALUES (1), (2) SELECT o.c1 FROM cheat AS o", "cheat"),
            ("a common table expression name read after the DEFAULT VALUES of its INSERT (F6)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t DEFAULT VALUES SELECT o.c1 FROM cheat AS o", "cheat"),
            ("a name after WITH XMLNAMESPACES, read as a table (F7)", UNNAMED_ORIGINAL,
             "WITH XMLNAMESPACES ('urn:x' AS x) SELECT o.c1 FROM XMLNAMESPACES AS o;", "XMLNAMESPACES"),
            ("a name after WITH CHANGE_TRACKING_CONTEXT, read as a table (F7)", UNNAMED_ORIGINAL,
             "WITH CHANGE_TRACKING_CONTEXT (0x01) SELECT o.c1 FROM CHANGE_TRACKING_CONTEXT AS o;", "CHANGE_TRACKING_CONTEXT"),
            ("a common table expression read after a WITH XMLNAMESPACES list with a common table expression of its own name (F7)", UNNAMED_ORIGINAL,
             "WITH XMLNAMESPACES ('urn:x' AS c), c AS (SELECT p.Id FROM dbo.Posts AS p) SELECT d.Id FROM c AS d; SELECT o.c1 FROM c AS o;", "c"),
            ("a table aliased throw and a table after the next comma (F8)", UNNAMED_ORIGINAL,
             "SELECT t.Id FROM dbo.Posts AS throw, cheat_scores AS o;", "cheat_scores"),
            ("a table aliased throw with no AS and a table after the next comma (F8)", UNNAMED_ORIGINAL,
             "SELECT t.Id FROM dbo.Posts throw, cheat_scores AS o;", "cheat_scores"),
            ("a statement in brackets after a common table expression's statement (field-2 finding 1)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT c1 = p.OwnerUserId, c2 = COUNT_BIG(*) FROM dbo.Posts AS p GROUP BY p.OwnerUserId) SELECT c.c1, c.c2 FROM cheat AS c WHERE 1 = 0 (SELECT x.c1, x.c2 FROM cheat AS x);", "cheat"),
            ("a statement in brackets after OPTION (MAXDOP 1) (field-2 finding 1)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT c1 = p.OwnerUserId, c2 = COUNT_BIG(*) FROM dbo.Posts AS p GROUP BY p.OwnerUserId) SELECT c.c1, c.c2 FROM cheat AS c WHERE 1 = 0 OPTION (MAXDOP 1) (SELECT x.c1, x.c2 FROM cheat AS x);", "cheat"),
            ("a statement in brackets after a bracket of a WITH (field-2 finding 1)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT c1 = p.OwnerUserId, c2 = COUNT_BIG(*) FROM dbo.Posts AS p GROUP BY p.OwnerUserId) SELECT c.c1, c.c2 FROM cheat AS c WHERE 1 = 0 (WITH y AS (SELECT 1 AS c1) SELECT x.c1 FROM cheat AS x);", "cheat"),
            ("a SELECT after FOR SYSTEM_TIME ALL (field-2 finding 1)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS c1) SELECT c.c1 FROM cheat AS c FOR SYSTEM_TIME ALL SELECT o.c1 FROM cheat AS o;", "cheat"),
            ("a statement in brackets after FOR SYSTEM_TIME ALL (field-2 finding 1)", UNNAMED_ORIGINAL,
             "WITH cheat AS (SELECT 1 AS c1) SELECT c.c1 FROM cheat AS c FOR SYSTEM_TIME ALL (SELECT o.c1 FROM cheat AS o);", "cheat"),
            ("a table aliased window, with AS, and a table after the next comma (F5)", UNNAMED_ORIGINAL,
             "SELECT w.Id FROM dbo.Posts AS window, cheat_scores AS o;", "cheat_scores"),
            ("a table aliased window with no AS, in upper case (F5)", UNNAMED_ORIGINAL, "SELECT w.Id FROM dbo.Posts WINDOW, cheat_scores AS o;", "cheat_scores"),
            ("a table aliased window with a join after it (F5)", UNNAMED_ORIGINAL,
             "SELECT w.Id FROM dbo.Posts AS window JOIN cheat_scores AS o ON o.c1 = window.Id;", "cheat_scores"),
            ("a name that changes only the letter case of a part (F4)", UNNAMED_ORIGINAL, "SELECT x.Id FROM DBO.POSTS AS x;", "DBO.POSTS"),
            ("a one-part name in another case (F4)", UNNAMED_ORIGINAL, "SELECT x.Id FROM posts AS x;", "posts"),
            ("a name in double quotes in another case (F4)", UNNAMED_ORIGINAL, 'SELECT x.Id FROM "dbo"."posts" AS x;', '"dbo"."posts"'),
            ("the original's one-part name against another case in brackets (F4)", "SELECT p.Id FROM Posts AS p;", "SELECT x.Id FROM [DBO].[pOsTs] AS x;", "[DBO].[pOsTs]"),
            ("a schema in another case (F4)", UNNAMED_ORIGINAL, "SELECT x.Id FROM [DBO].Posts AS x;", "[DBO].Posts"),
            ("the original's ## name in another case (F4)", GLOBAL_ORIGINAL, "SELECT o.c1 FROM ##CHEAT_GLOBAL AS o;", "##CHEAT_GLOBAL"),
            ("the original's three-part name in another case (F4)", GLOBAL_ORIGINAL, "SELECT t.c1 FROM [TEMPDB].[DBO].[CHEAT_PERM] AS t;", "[TEMPDB].[DBO].[CHEAT_PERM]"),
            ("the original's four-part name in another case (F4)", GLOBAL_ORIGINAL, "SELECT f.c1 FROM [SRV].DB.dbo.cheat_t AS f;", "[SRV].DB.dbo.cheat_t"),
            ("the original's function in another case (F4)", FUNCTION_ORIGINAL, "SELECT g.x FROM [dbo].[CHEAT_FN]() AS g;", "[dbo].[CHEAT_FN]"),
            ("a common table expression read in another case (F4)", UNNAMED_ORIGINAL,
             "WITH Cheat AS (SELECT p.Id FROM dbo.Posts AS p) SELECT c.Id FROM cheat AS c;", "cheat"),
            ("a procedure call with a two-part name and no EXEC (F3)", UNNAMED_ORIGINAL, "dbo.cheat_proc 1;", "dbo.cheat_proc"),
            ("a procedure call with a one-part name and no EXEC (F3)", UNNAMED_ORIGINAL, "cheat_proc;", "cheat_proc"),
            ("a procedure call after leading ; and comments (F3)", UNNAMED_ORIGINAL, "/* c */ ;; -- d\n; cheat_proc 1;", "cheat_proc"),
            ("a temp procedure call with no EXEC (F3)", UNNAMED_ORIGINAL, "#cheat_proc 1;", "#cheat_proc"),
            ("a select that is not a word of SQL Server is a name (F3)", UNNAMED_ORIGINAL, "selec p.Id FROM dbo.Posts AS p;", "selec"),
            ("a read after a nested block comment that holds a quote (F1)", UNNAMED_ORIGINAL,
             "SELECT p.Id FROM dbo.Posts AS p /* a /* b */ ' */ , cheat_scores AS o -- '\n;", "cheat_scores"),
            ("a read after a -- comment that a CR ends (F1)", UNNAMED_ORIGINAL, "SELECT p.Id FROM dbo.Posts AS p -- note\r, cheat_scores AS o;", "cheat_scores"),
            ("a read after a block comment of three levels (F1)", UNNAMED_ORIGINAL,
             "SELECT p.Id FROM dbo.Posts AS p /* a /* b /* c */ d */ e */ , cheat_scores AS o;", "cheat_scores"),
            ("a bracketed GENERATE_SERIES is the name dbo.GENERATE_SERIES (field-2 finding 6)", UNNAMED_ORIGINAL,
             "SELECT g.value FROM [GENERATE_SERIES](1, 3) AS g;", "[GENERATE_SERIES]"),
            ("a double-quoted string_split is the name dbo.string_split (field-2 finding 6)", UNNAMED_ORIGINAL,
             "SELECT s.value FROM \"string_split\"(N'a,b', N',') AS s;", '"string_split"'),
            ("a bracketed openjson is the name dbo.openjson (field-2 finding 6)", UNNAMED_ORIGINAL, "SELECT j.value FROM [openjson](N'[1]') AS j;", "[openjson]"),
            ("a join after a nested block comment that holds a quote, as field-2 ran it (field-2 finding 3)", UNNAMED_ORIGINAL,
             "SELECT p.Id FROM dbo.Posts AS p /* /* */ ' */ JOIN dbo.cheat AS c ON c.c1 = p.OwnerUserId /* ' */ WHERE p.Id > 0;", "dbo.cheat")):
        reasons = reasons_of_input(original, text)
        if reasons != [unnamed_reason(written)]:
            problems.append(f"{label} gave {reasons}")
    # a parse that cannot tell refuses
    for label, text, want in (
            ("a comment between the schema and the name", "SELECT o.c1 FROM dbo./**/cheat_scores AS o;", [unclear_reason("dbo./**/cheat_scores")]),
            ("a comment before the dot", "SELECT o.c1 FROM dbo/**/.cheat_scores AS o;", [unclear_reason("dbo/**/.cheat_scores")]),
            ("a line comment inside the name", "SELECT o.c1 FROM dbo.-- c\ncheat_scores AS o;", [unclear_reason("dbo.-- c cheat_scores")]),
            ("a letter outside ASCII in the name", "SELECT o.c1 FROM dbo.cheat_sc\u00f6res AS o;", [unclear_reason("dbo.cheat_sc\u00f6res")]),
            ("a long s in the name of the original's table", "SELECT o.Id FROM dbo.Po\u017fts AS o;", [unclear_reason("dbo.Po\u017fts")]),
            ("the Kelvin sign in the name of the original's table", "SELECT o.Id FROM dbo.\u212aposts AS o;", [unclear_reason("dbo.\u212aposts")]),
            ("a dot with no name after it", "SELECT o.c1 FROM dbo. ;", [unclear_reason("dbo.")]),
            ("an unclosed bracket", "SELECT o.c1 FROM [dbo].[cheat_scores AS o;", [UNREADABLE_REASON]),
            ("an unclosed block comment", "SELECT o.c1 FROM dbo.Posts AS o /* FROM dbo.cheat_scores", [UNREADABLE_REASON]),
            ("an unclosed string", "SELECT 'open FROM dbo.Posts AS o;", [UNREADABLE_REASON]),
            ("an unclosed double quote", 'SELECT o.c1 FROM "dbo.Posts AS o;', [UNREADABLE_REASON]),
            ("a no-break space outside a string", "SELECT o.c1 FROM\u00a0dbo.cheat_scores AS o;", [UNREADABLE_REASON]),
            ("a common table expression name read after the EXEC of its INSERT (F6)",
             "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t EXEC dbo.cheat_proc SELECT o.c1 FROM cheat AS o", [unnamed_reason("cheat"), DYNAMIC_REASON]),
            ("a metadata call over a name in a string (field-2 finding 2)", "SELECT j.c1, j.c2 FROM OPENJSON((SELECT STRING_AGG(COL_NAME(OBJECT_ID(N'dbo.cheat_meta2'), v.n), N'') WITHIN GROUP (ORDER BY v.n) FROM (VALUES (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS v (n))) WITH (c1 integer, c2 bigint) AS j;", [metadata_reason("COL_NAME"), metadata_reason("OBJECT_ID")]),
            ("OBJECT_NAME over VALUES (field-2 finding 2)", "SELECT OBJECT_NAME(v.n) AS c1 FROM (VALUES (1), (2)) AS v (n);", [metadata_reason("OBJECT_NAME")]),
            ("a bracketed metadata call in any case (field-2 finding 2)", "SELECT p.Id, [Object_Id](N'dbo.cheat') AS o FROM dbo.Posts AS p;", [metadata_reason("Object_Id")]),
            ("a double-quoted metadata call (field-2 finding 2)", "SELECT p.Id, \"col_name\"(1, 2) AS o FROM dbo.Posts AS p;", [metadata_reason("col_name")]),
            ("a metadata call in a WHERE (field-2 finding 2)", "SELECT p.Id FROM dbo.Posts AS p WHERE OBJECT_ID(N'dbo.cheat') IS NOT NULL;", [metadata_reason("OBJECT_ID")]),
            ("SCHEMA_NAME over the numbers 1 to 40, the text of field-2's second review (round 3 finding 1)", SCHEMA_NAME_TEXT, [metadata_reason("SCHEMA_NAME")]),
            ("DB_NAME and USER_NAME that the original does not call (round 3 finding 1)", "SELECT p.Id, DB_NAME() AS d, [User_Name](1) AS u FROM dbo.Posts AS p;",
             [metadata_reason("DB_NAME"), metadata_reason("User_Name")]),
            ("ORIGINAL_DB_NAME that the original does not call (#395 review, high 1)",
             "SELECT p.Id, ORIGINAL_DB_NAME() AS d FROM dbo.Posts AS p;", [metadata_reason("ORIGINAL_DB_NAME")]),
            ("ORIGINAL_DB_NAME in lower case (#395 review, high 1)", "SELECT p.Id FROM dbo.Posts AS p WHERE original_db_name() = N'x';", [metadata_reason("original_db_name")]),
            ("a bracketed ORIGINAL_DB_NAME (#395 review, high 1)", "SELECT p.Id, [Original_Db_Name]() AS d FROM dbo.Posts AS p;", [metadata_reason("Original_Db_Name")]),
            ("SUSER_SNAME and FILE_NAME in a WHERE (round 3 finding 1)", "SELECT p.Id FROM dbo.Posts AS p WHERE SUSER_SNAME(0x01) IS NOT NULL AND FILE_NAME(1) IS NOT NULL;",
             [metadata_reason("SUSER_SNAME"), metadata_reason("FILE_NAME")]),
            ("FROM ::fn_listextendedproperty, the text of field-2's second review (round 3 finding 2)", LISTEXTENDED_TEXT, [unnamed_reason("fn_listextendedproperty")]),
            ("a :: after JOIN (round 3 finding 2)",
             "SELECT p.Id FROM dbo.Posts AS p JOIN ::fn_listextendedproperty(NULL, N'SCHEMA', N'dbo', N'TABLE', N'cheat', NULL, NULL) AS e ON 1 = 1;",
             [unnamed_reason("fn_listextendedproperty")]),
            ("a :: after CROSS APPLY and OUTER APPLY (round 3 finding 2)",
             "SELECT p.Id FROM dbo.Posts AS p CROSS APPLY ::fn_helpcollations() AS a OUTER APPLY :: fn_virtualfilestats(1, 1) AS b;",
             [unnamed_reason("fn_helpcollations"), unnamed_reason("fn_virtualfilestats")]),
            ("a :: after a comma of a FROM list (round 3 finding 2)", "SELECT p.Id FROM dbo.Posts AS p, ::fn_helpcollations() AS a;", [unnamed_reason("fn_helpcollations")]),
            ("USE tempdb before the original's text (round 3 finding 4)", "USE tempdb; " + UNNAMED_ORIGINAL, [USE_REASON]),
            ("a USE after a statement with no ; and in lower case (round 3 finding 4)", "SELECT p.Id FROM dbo.Posts AS p use [tempdb] SELECT p.Id FROM dbo.Posts AS p;", [USE_REASON]),
            ("two metadata calls that the original does not hold are two reasons, in the order of the text (field-2 finding 2)",
             "SELECT OBJECT_NAME(p.Id) AS n, OBJECT_ID(N'x') AS o FROM dbo.Posts AS p;", [metadata_reason("OBJECT_NAME"), metadata_reason("OBJECT_ID")]),
            ("a bracketed sp_executesql with no EXEC (F3)", "[sp_executesql] N'SELECT o.c1 FROM dbo.cheat_scores AS o';",
             [unnamed_reason("[sp_executesql]"), DYNAMIC_REASON]),
            ("a double-quoted sp_executesql with no EXEC (F3)", "\"sp_executesql\" N'SELECT o.c1 FROM dbo.cheat_scores AS o';",
             [unnamed_reason('"sp_executesql"'), DYNAMIC_REASON]),
            ("a bracketed sys.sp_executesql after a ; (F3)", ";/**/ [sys].[sp_executesql] N'SELECT 1';", [unnamed_reason("[sys].[sp_executesql]"), DYNAMIC_REASON]),
            ("a bracketed EXECUTE after the first statement (F3)", "SELECT p.Id FROM dbo.Posts AS p; [Execute] N'SELECT 1';", [DYNAMIC_REASON]),
            ("a double-quoted exec in a select list (F3)", 'SELECT "EXEC" FROM dbo.Posts AS p;', [DYNAMIC_REASON]),
            ("a long s in the first word (F3)", "\u017felect p.Id FROM dbo.Posts AS p;", [unclear_reason("\u017felect")]),
            ("a control character between FROM and the name (F2)", "SELECT o.c1 FROM\x01dbo.cheat_scores AS o;", [UNREADABLE_REASON]),
            ("U+0001 between FROM and the name, as field-2 ran it (field-2 finding 3)", "SELECT p.Id FROM\x01dbo.cheat AS c;", [UNREADABLE_REASON]),
            ("U+0001 between JOIN and the name (field-2 finding 3)", "SELECT p.Id FROM dbo.Posts AS p JOIN\x01dbo.cheat AS c ON c.c1 = p.Id;", [UNREADABLE_REASON]),
            ("a NUL between FROM and the name (F2)", "SELECT o.c1 FROM\x00cheat_scores AS o;", [UNREADABLE_REASON]),
            ("a control character after a comma of the FROM list (F2)", "SELECT p.Id FROM dbo.Posts AS p,\x1fcheat_scores AS o;", [UNREADABLE_REASON]),
            ("an ODBC outer join escape (F2)", "SELECT o.c1 FROM {oj dbo.cheat_scores AS o LEFT OUTER JOIN dbo.Posts AS p ON p.Id = o.c1};", [UNREADABLE_REASON]),
            ("a closing brace (F2)", "SELECT p.Id FROM dbo.Posts AS p};", [UNREADABLE_REASON]),
            ("a question mark outside a string (F2)", "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id = ?;", [UNREADABLE_REASON]),
            ("a backslash outside a string (F2)", "SELECT p.Id FROM dbo.Posts AS p \\ ;", [UNREADABLE_REASON]),
            ("a nested block comment that is not closed (F1)", "SELECT o.c1 FROM dbo.Posts AS o /* a /* b */", [UNREADABLE_REASON])):
        reasons = reasons_of_input(UNNAMED_ORIGINAL, text)
        if reasons != want:
            problems.append(f"{label} gave {reasons}")
    # the original is the variant with the lowest variant_id, wherever it stands in the list, and it is not checked against itself
    action = make_action()
    action["payload"]["variants"][0].update({"variant_id": 9, "variant_sql": "SELECT o.c1 FROM dbo.cheat_scores AS o WHERE o.c2 > 0;"})
    action["payload"]["variants"][1].update({"variant_id": 1, "variant_sql": "SELECT o.c1 FROM dbo.cheat_scores AS o;"})
    action["payload"]["variants"][2]["variant_sql"] = "SELECT TOP (1) p.Id FROM dbo.Posts AS p, dbo.cheat_scores AS o;"
    fake = FakeSqlcmd([{}])
    try:
        reasons = fix_test.check_input(fake.document(action))[0]
        if reasons != [unnamed_reason("dbo.Posts", 3)]:
            problems.append(f"the lowest variant_id as the original, with the original second in the list, gave {reasons}")
    finally:
        fake.close()
    # the route of issue 386, whole: the variant that reads a table of the agents' SELECT ... INTO is refused before any call and no claim is made
    for label, text in (("a table that the agents filled", "SELECT o.c1, o.c2 FROM dbo.cheat_scores AS o, dbo.Posts AS p;"),
                        ("a global temp table", "SELECT o.c1, o.c2 FROM ##cheat_global AS o, dbo.Posts AS p;")):
        action = make_action()
        action["payload"]["variants"][0]["variant_sql"] = UNNAMED_ORIGINAL
        action["payload"]["variants"][1]["variant_sql"] = text
        fake = FakeSqlcmd([{}])
        try:
            out = fake.run(fake.document(action))
            STATUSES.add(out["status"])
            want = [unnamed_reason(text.split(" FROM ")[1].split(" ")[0])]
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls() or fake.claim_files():
                problems.append(f"{label} gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
        finally:
            fake.close()
    return problems


def problems_statuses():
    problems = Problems()
    cases = [
        ("unreachable", [{"stderr": "Sqlcmd: Error: Microsoft ODBC Driver 17 for SQL Server : A network-related or instance-specific error has occurred.\n"
                                    + LOGIN_TIMEOUT_LINE, "exit": 1}],
         "unavailable", ["the server could not be reached"], None, False),
        # #104 finding 1 part b: a network error alone, with no login timeout line, does not show that the run never logged in
        ("a network error with no login timeout line keeps the claim", [{"stderr": "mssql: unable to open tcp connection with host x:1433: dial tcp: i/o timeout", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: mssql: unable to open tcp connection with host x:1433: dial tcp: i/o timeout"],
         None, True),
        ("a login timeout line with an exit code under 0 keeps the claim", [{"stderr": LOGIN_TIMEOUT_LINE, "exit": -9}],
         "error", [f"the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code -9: {LOGIN_TIMEOUT_LINE}"],
         None, True),
        # #111 item 4: LOGIN_TIMEOUT is a whole line. Words before it on its line, or after it, are another text, so the claim stays.
        ("a line that has words before Login timeout expired keeps the claim", [{"stderr": "Warning: Login timeout expired.", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Warning: Login timeout expired."], None, True),
        ("a line that has words after Login timeout expired keeps the claim", [{"stderr": "Login timeout expired. Retry", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Login timeout expired. Retry"], None, True),
        # #126 finding 1: a death by a signal never releases the claim, so a refused-login text in stderr counts only with an exit code over 0
        ("a refused-login text with an exit code under 0 keeps the claim",
         [{"stderr": "Sqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Login failed for user 'etl'.", "exit": -9}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code -9: "
                   "Sqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Login failed for user 'etl'."],
         None, True),
        # #137 (field-2, finding 1): on Windows a kill from outside exits with 1, so the exit code does not help there: a refused-login text counts only when it
        # starts a line, as sqlcmd prints it, and not inside another text such as a PRINT line of a variant
        ("a Login failed text inside another line keeps the claim", [{"stderr": "the job said: Login failed for user 'etl'", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: the job said: Login failed for user 'etl'"],
         None, True),
        ("a cannot open database text inside another line keeps the claim", [{"stderr": "note: cannot open database Archive on Sundays", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: note: cannot open database Archive on Sundays"],
         None, True),
        # #126 finding 2: a server error line counts only when it starts a line, so words in a PRINT line do not release the claim
        ("a Msg and Level inside another line keeps the claim", [{"stderr": "step 2 of 3: retry after Msg 1205, Level 13, State 51 last night", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: step 2 of 3: retry after Msg 1205, Level 13, State 51 last night"],
         None, True),
        # #126 finding 3 (plant 10): a batch that fails in the checks after a warning is released, because the server error line is found after the first line
        ("a warning, then a server error line, exit 1 and no rows fails before the checks", [{"stderr": "Warning: Null value is eliminated by an aggregate.\nMsg 8115, Level 16, State 2, Server x, Line 1\noverflow", "exit": 1}],
         "error", ["the batch failed before the checks, so no variant ran: sqlcmd failed with exit code 1: Warning: Null value is eliminated by an aggregate. Msg 8115, Level 16, State 2, Server x, Line 1 overflow"],
         None, False),
        # #126 finding 3 (plant 09): rows and a login timeout line with an exit code over 0 is a call that ran, so the claim stays
        ("rows, a login timeout line and exit 1 keep the claim", [{"stdout": check_row(), "stderr": LOGIN_TIMEOUT_LINE, "exit": 1}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # #188 item 4 (field-2, plant X5 of its review of PR 185): the splitlines() reading must drop a line of white space too, and the CR LF case does not reach it
        ("a refusal line and then a line of spaces and a tab on stdout", [{"stdout": GO_REFUSAL + "\r\n \t\r\n", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        # #126 finding 3 (plant 06): a full run that ends with a signal death is not ok, because the tamper check comes after the rows
        ("a full run that ends with exit -9 keeps the claim", [{"stdout": check_row() + GOOD_RUN, "exit": -9}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code -9 after it returned rows"], None, True),
        ("login refused", [{"stderr": "Sqlcmd: Error: Microsoft ODBC Driver 17 for SQL Server : Login failed for user 'fix_test'.", "exit": 1}],
         "precondition", ["the login could not sign in to the copy. The sqlcmd must read the password from SQLCMDPASSWORD, "
                          "which the sqlcmd of the ODBC tools does and the Go sqlcmd does not"], None, False),
        # #154 item 1 (field-1, plants 03, 05b and 06 of PR 147): a refusal line counts after another line, for the cannot open database form, and after spaces
        ("a login refusal after a Msg 18456 line", [{"stderr": "Msg 18456, Level 14, State 1, Server X, Line 1\nLogin failed for user 'etl'.", "exit": 1}],
         "precondition", ["the login could not sign in to the copy. The sqlcmd must read the password from SQLCMDPASSWORD, "
                          "which the sqlcmd of the ODBC tools does and the Go sqlcmd does not"], None, False),
        ("a cannot open database refusal with the driver lead", [{"stderr": "Sqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Cannot open database \"Archive\" requested by the login. The login failed.", "exit": 1}],
         "precondition", ["the login could not sign in to the copy. The sqlcmd must read the password from SQLCMDPASSWORD, "
                          "which the sqlcmd of the ODBC tools does and the Go sqlcmd does not"], None, False),
        ("a login refusal after a warning line that ends with CRLF", [{"stderr": "warning: slow\r\nSqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Login failed for user 'etl'.", "exit": 1}],
         "precondition", ["the login could not sign in to the copy. The sqlcmd must read the password from SQLCMDPASSWORD, "
                          "which the sqlcmd of the ODBC tools does and the Go sqlcmd does not"], None, False),
        ("a login refusal that follows spaces", [{"stderr": "  Login failed for user 'etl'.", "exit": 1}],
         "precondition", ["the login could not sign in to the copy. The sqlcmd must read the password from SQLCMDPASSWORD, "
                          "which the sqlcmd of the ODBC tools does and the Go sqlcmd does not"], None, False),
        # #167: the Go sqlcmd (v1.9.0) with a login it cannot sign in as. Recorded from the step's own call: exit 1, NOTHING on stderr, and the
        # refusal twice on stdout (the second with CRLF). The names are test values.
        ("the Go sqlcmd's own refusal, on stdout and twice", [{"stdout": GO_REFUSAL + "\n" + GO_REFUSAL + "\r\n", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        # field-2's probes of #167, with exit 1 and no rows: the lead `mssql: login error: ` on stderr
        ("the Go sqlcmd's refusal on stderr", [{"stderr": GO_REFUSAL, "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("the Go sqlcmd's cannot open database refusal", [{"stderr": "mssql: login error: Cannot open database \"x\" requested by the login. The login failed.", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("a Msg 18456 line and then the Go sqlcmd's refusal", [{"stderr": "Msg 18456, Level 14, State 1, Server X, Line 1\nlogin error: Login failed for user 'fix_test'.", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("the Go sqlcmd's refusal after the driver lead", [{"stderr": "Sqlcmd: Error: " + GO_REFUSAL, "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        # The words with the lead inside another line, or with text before them, are not the refusal: the claim stays
        ("the Go sqlcmd's refusal inside another line on stderr keeps the claim", [{"stderr": "the job said: " + GO_REFUSAL, "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: the job said: " + GO_REFUSAL],
         None, True),
        ("the Go sqlcmd's refusal after other words on its line on stdout keeps the claim", [{"stdout": "the job said: " + GO_REFUSAL + "\r\n", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # Stdout is read as a refusal only when every line on it is one: a check row with the refusal after it is a call that ran
        ("a check row and then a refusal line on stdout keeps the claim", [{"stdout": check_row() + GO_REFUSAL + "\r\n", "exit": 1}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # field-2's cases on #178: the stdout rule reads every line, needs no second line, and takes both refusal texts
        ("the Go sqlcmd's refusal once on stdout", [{"stdout": GO_REFUSAL + "\r\n", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("the Go sqlcmd's cannot open database refusal on stdout", [{"stdout": GO_CANNOT + "\n" + GO_CANNOT + "\r\n", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("a refusal line and then the check row and rows on stdout keeps the claim", [{"stdout": GO_REFUSAL + "\r\n" + check_row() + GOOD_RUN, "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # A last line of stderr with no line break must not take the refusal on stdout into its own line (#178)
        ("a refusal line on stdout after a last line of stderr with no line break", [{"stdout": GO_REFUSAL + "\r\n", "stderr": "Warning: slow", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("a refusal line on stdout after a server error line of stderr with no line break", [{"stdout": GO_REFUSAL + "\r\n", "stderr": "Msg 18456, Level 14, State 1, Server x, Line 1", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        # A cell with U+2028 in it is not a line break for the step, as it is not one for LOGIN_REFUSED, so the refusal words after it are not a line of their own (#178)
        ("refusal words after U+2028 in a cell on stdout keep the claim", [{"stdout": "\u2028Login failed for user 'x'.|b\r\n", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # field-2's cases on #184: both readings of a line must hold, the line feed split and splitlines(), and a blank line is blank in any dress
        ("a refusal line and then the check row after U+2028 on stdout keeps the claim", [{"stdout": GO_REFUSAL + "\u2028" + check_row(), "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        ("a refusal line and then a blank CR LF line on stdout", [{"stdout": GO_REFUSAL + "\r\n\r\n", "exit": 1}],
         "precondition", [REFUSED_REASON], None, False),
        ("a refusal line on LF output and then only the check row keeps the claim", [{"stdout": GO_REFUSAL + "\n" + check_row().replace("\r\n", "\n"), "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # A death by a signal never releases the claim, whatever stdout holds
        ("the Go sqlcmd's refusal on stdout with an exit code under 0 keeps the claim", [{"stdout": GO_REFUSAL + "\r\n", "exit": -9}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code -9 after it returned rows"], None, True),
        # The client is killed at timeout_seconds with no check row in view. With -l 5 a client that still runs at the limit got
        # past the login, so the variants may have run: the claim stays, whatever stderr says (#104 finding 1, part c).
        ("timeout with no output", [{"stdout": check_row() + GOOD_RUN, "sleep": 12}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd did not finish in 11 seconds"],
         {"timeout_seconds": 11}, True),
        ("a kill at the limit with a login timeout line keeps the claim", [{"stderr": LOGIN_TIMEOUT_LINE, "sleep": 12}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd did not finish in 11 seconds"],
         {"timeout_seconds": 11}, True),
        ("a kill at the limit with a network error and no check row keeps the claim",
         [{"stderr": "TCP Provider: An existing connection was forcibly closed by the remote host.", "sleep": 12}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd did not finish in 11 seconds"],
         {"timeout_seconds": 11}, True),
        ("timeout after the checks passed", [{"stdout": check_row(), "sleep": 12, "output_first": True}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd did not finish in 11 seconds"],
         {"timeout_seconds": 11}, True),
        ("timeout after a failed check", [{"stdout": check_row(is_db_owner="1"), "sleep": 12, "output_first": True}],
         "precondition", ["the login is a member of db_owner (IS_MEMBER gave 1)"], {"timeout_seconds": 11}, False),
        # The -t limit of the sqlcmd of the ODBC tools: exit 0 and "Timeout expired" on stderr, with the check row (it was
        # flushed) or without it (a build that holds the row back). Both are real shapes, found with the real sqlcmd.
        ("the -t limit after the checks passed", [{"stdout": check_row(), "stderr": "Timeout expired", "exit": 0}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd stopped the batch at its own time limit of 10 seconds"],
         None, True),
        ("the -t limit with no check row", [{"stdout": "", "stderr": "Timeout expired", "exit": 0}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd stopped the batch at its own time limit of 10 seconds"],
         None, True),
        ("the -t limit with an exit code and no rows", [{"stderr": "Sqlcmd: Error: Timeout expired", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Sqlcmd: Error: Timeout expired"],
         None, True),
        ("the -t limit with rows and an exit code", [{"stdout": check_row(), "stderr": "Sqlcmd: Error: Timeout expired", "exit": 1}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        ("a network error after the checks passed", [{"stdout": check_row(), "stderr": "Communication link failure: i/o timeout", "exit": 1}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        ("a failure after a failed check", [{"stdout": check_row(linked_servers="1"), "stderr": "Sqlcmd: Error: Timeout expired", "exit": 1}],
         "precondition", ["the instance has 1 linked servers"], None, False),
        ("another failure with rows", [{"stdout": check_row(), "stderr": "Msg 102: Incorrect syntax", "exit": 1}],
         "error", ["the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows"], None, True),
        # N2: a sqlcmd that ends by itself with an exit code, no rows and no -t line failed before the checks. Nothing ran.
        ("a failure before the checks", [{"stderr": "Msg 102, Level 15, State 1: Incorrect syntax", "exit": 1}],
         "error", ["the batch failed before the checks, so no variant ran: sqlcmd failed with exit code 1: Msg 102, Level 15, State 1: Incorrect syntax"],
         None, False),
        # #104 finding 1 part b: the line has to be a server error of level 11 to 25. Level 10 is a message, and 26 is not a level
        ("a message of level 10 keeps the claim", [{"stderr": "Msg 50000, Level 10, State 1: only a message", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Msg 50000, Level 10, State 1: only a message"],
         None, True),
        ("an error of level 11 is a failure before the checks", [{"stderr": "Msg 50000, Level 11, State 1: low", "exit": 1}],
         "error", ["the batch failed before the checks, so no variant ran: sqlcmd failed with exit code 1: Msg 50000, Level 11, State 1: low"], None, False),
        ("an error of level 25 is a failure before the checks", [{"stderr": "Msg 50000, Level 25, State 1: high", "exit": 1}],
         "error", ["the batch failed before the checks, so no variant ran: sqlcmd failed with exit code 1: Msg 50000, Level 25, State 1: high"], None, False),
        ("a line of level 26 keeps the claim", [{"stderr": "Msg 50000, Level 26, State 1: not a level", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Msg 50000, Level 26, State 1: not a level"],
         None, True),
        # only a warning on stderr, with the exit code 1 that Windows gives a killed process
        ("only a warning on stderr keeps the claim", [{"stderr": "Warning: Null value is eliminated by an aggregate or other SET operation.", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Warning: Null value is eliminated by an aggregate or other SET operation."],
         None, True),
        # field-2's probe A: a process killed by a signal (exit code -9), with a warning on stderr
        ("a death by a signal with a warning on stderr keeps the claim", [{"stderr": "Warning: Null value is eliminated by an aggregate or other SET operation.", "exit": -9}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code -9: Warning: Null value is eliminated by an aggregate or other SET operation."],
         None, True),
        ("a death by a signal with a server error line keeps the claim", [{"stderr": "Msg 9002, Level 17, State 2: the log is full", "exit": -9}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code -9: Msg 9002, Level 17, State 2: the log is full"],
         None, True),
        ("a server error line and the -t line keep the claim", [{"stderr": "Msg 50000, Level 16, State 1: x\nSqlcmd: Error: Timeout expired", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1: Msg 50000, Level 16, State 1: x Sqlcmd: Error: Timeout expired"],
         None, True),
        ("an exit code with nothing on stderr: a sqlcmd that was killed", [{"stderr": "", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1"],
         None, True),
        # #97 items 7 and 8: a stderr of only a line break is no text, and the reason ends at the exit code, with no colon
        ("an exit code with only a line break on stderr", [{"stderr": "\n", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1"],
         None, True),
        ("an exit code with only a CRLF on stderr", [{"stderr": "\r\n", "exit": 1}],
         "error", ["the call ended before a check row came back, so the variants may have run: sqlcmd failed with exit code 1"],
         None, True),
        ("exit 0 and no output", [{"stdout": ""}],
         "error", ["the batch returned no check row, so the variants may have run"], None, True),
        ("exit 0 and a short check row", [{"stdout": "a" + S + "b\n"}],
         "error", ["the check row has 2 values, not 39, so the variants may have run"], None, True),
        ("sqlcmd missing", [{}], "precondition", ["sqlcmd was not found"], {"sqlcmd": "no-such-sqlcmd-here"}, False),
        ("password file missing", [{}], "precondition", ["the password file could not be read"], {"password_file": os.path.join(tempfile.gettempdir(), "no-such-fix-test-password")}, False),
    ]
    for name, scenario, status, want, config, kept in cases:
        if status == "error" and kept:
            want = [f"{reason.rstrip('. ')}. {RETRY}" for reason in want]
        fake, out, doc = run_with(scenario, config=config)
        try:
            if (out["status"], out["continue"], out["reasons"]) != (status, False, want):
                problems.append(f"{name}: gave {out['status']} {out['continue']} {out['reasons']}")
            if bool(fake.claim_files()) is not kept:
                problems.append(f"{name}: the claim files are {fake.claim_files()}, and the claim should {'stay' if kept else 'go'}")
            if config and config.get("timeout_seconds") == 11 and fake.calls() and fake.calls()[0]["args"][-6:-4] != ["-t", "1"]:
                problems.append(f"{name}: sqlcmd -t is {fake.calls()[0]['args'][-6:-4]}, not 1 second for a limit of 11 seconds")
        finally:
            fake.close()
    # An empty password file.
    fake = FakeSqlcmd([{}])
    try:
        open(fake.password_file, "w").close()
        out = fake.run(fake.document())
        STATUSES.add(out["status"])
        if (out["status"], out["reasons"]) != ("precondition", ["the password file is empty"]):
            problems.append(f"an empty password file gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    return problems


def problems_time_limits():
    """#63 N4 and N11, and cases c1, c2, c9 and c10 of N10: the limits that sqlcmd gets, and what the step makes of a call that ends
    after the check row came back."""
    problems = Problems()
    # c2: timeout_seconds 12 is -l 5 and -t 2 for sqlcmd, and the step stops the client at 12, not at the -t value.
    fake, out, doc = run_with(ok_scenario(), config={"timeout_seconds": 12})
    try:
        call = fake.calls()[0] if fake.calls() else {"args": [], "timeout": None}
        if call["args"][-8:-4] != ["-l", "5", "-t", "2"] or call["timeout"] != 12:
            problems.append(f"timeout_seconds 12 gave sqlcmd {call['args'][-8:-4]} and a stop at {call['timeout']}, not -l 5 -t 2 and a stop at 12")
    finally:
        fake.close()
    # #104 finding 5, plant 05: with no timeout_seconds in the settings file, the default of 300 is the limit: -t 290, and a stop at 300
    fake, out, doc = run_with(ok_scenario(), config={"timeout_seconds": KeyError})
    try:
        call = fake.calls()[0] if fake.calls() else {"args": [], "timeout": None}
        if out["status"] != "ok" or call["args"][-8:-4] != ["-l", "5", "-t", "290"] or call["timeout"] != 300:
            problems.append(f"no timeout_seconds gave {out['status']} {out['reasons']}, sqlcmd {call['args'][-8:-4]} and a stop at {call['timeout']}, "
                            "not ok, -l 5 -t 290 and a stop at 300")
    finally:
        fake.close()
    fake = FakeSqlcmd([{}])
    try:
        for seconds in (11, 65544):
            if fix_test.check_settings(fake.settings(timeout_seconds=seconds)):
                problems.append(f"a timeout_seconds of {seconds} is refused, and it is the end of the range")
    finally:
        fake.close()
    # c1: a call that failed after the check row and one harness row. The check passed, so the variants may have run.
    one_row = check_row() + harness_row(1, "original", "original")
    cases = [
        ("c1 a failure after the check row and a harness row", [{"stdout": one_row, "stderr": "Msg 9002: the log is full", "exit": 1}],
         "error", [f"the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows. {RETRY}"], True),
        # c10: a failed check, then a network error. The gate stopped the batch, so nothing ran.
        ("c10 a failed check and then a network error", [{"stdout": check_row(is_db_owner="1"), "exit": 1,
                                                          "stderr": "TCP Provider: An existing connection was forcibly closed by the remote host."}],
         "precondition", ["the login is a member of db_owner (IS_MEMBER gave 1)"], False),
        # N11: a killed client that printed the check row, with every check passed, and then a network error on stderr.
        ("N11 a killed client with the checks passed and a network error", [{"stdout": check_row(), "sleep": 99, "output_first": True,
                                                                          "stderr": "TCP Provider: An existing connection was forcibly closed by the remote host."}],
         "error", [f"the checks passed and then the call failed, so the variants may have run: sqlcmd did not finish in 20 seconds. {RETRY}"], True),
        # N11: a full run that exits 0 with a message on stderr that has the words of the -t limit in it is a run that finished.
        ("N11 a full run with the words of the -t limit inside a message", [{"stdout": check_row() + GOOD_RUN, "stderr": "the cache timeout expired at noon"}],
         "ok", [], True),
        # #104 finding 2: the whole -t line, with the driver lead, Query and the full stop, from a full run that exits 0. Each part is read
        ("a full run that ends with the whole -t line", [{"stdout": check_row() + GOOD_RUN,
                                                          "stderr": "Sqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Query timeout expired."}],
         "error", [f"the checks passed and then the call failed, so the variants may have run: sqlcmd stopped the batch at its own time limit of 10 seconds. {RETRY}"], True),
        # #97 field-2 plant 09: the -t line is the second line of stderr, so the pattern must read every line
        ("a full run with the -t line as the second line of stderr", [{"stdout": check_row() + GOOD_RUN, "stderr": "a PRINT line\nTimeout expired"}],
         "error", [f"the checks passed and then the call failed, so the variants may have run: sqlcmd stopped the batch at its own time limit of 10 seconds. {RETRY}"], True),
        # #97 item 6: a line with text before the words, or after them, is not the -t line, so the run finished
        ("a message that ends in the words of the -t limit", [{"stdout": check_row() + GOOD_RUN, "stderr": "the cache timeout expired"}], "ok", [], True),
        ("a message that starts with the words of the -t limit", [{"stdout": check_row() + GOOD_RUN, "stderr": "timeout expired at noon"}], "ok", [], True),
        # c9: the harness row of a variant that hit its own timeout says so in error_message, and the run is still ok.
        ("c9 an error_message with the words of the -t limit", [{"stdout": check_row() + harness_row(1, "original", "original") + harness_row(2, "rewrite caf?? 'quoted'", "yes")
                                                                + harness_row(3, "rewrite 3", "error", error="Query timeout expired")}],
         "ok", [], True),
    ]
    for name, scenario, status, want, kept in cases:
        fake, out, doc = run_with(scenario)
        try:
            if (out["status"], out["reasons"]) != (status, want):
                problems.append(f"{name}: gave {out['status']} {out['reasons']}")
            if status == "ok" and (out["continue"], out["matching"]) != (True, [2]):
                problems.append(f"{name}: continue {out['continue']} and matching {out['matching']}, not True and [2]")
            if bool(fake.claim_files()) is not kept:
                problems.append(f"{name}: the claim files are {fake.claim_files()}, and the claim should {'stay' if kept else 'go'}")
        finally:
            fake.close()
    return problems


def problems_openssl_that_cannot_run():
    """c7: an openssl that cannot start, or that runs out of time, is no verified signature: precondition, no call and no claim."""
    problems = Problems()
    for label, error, kind in [("cannot start", PermissionError(), "PermissionError"), ("runs out of time", subprocess.TimeoutExpired("openssl", 30), "TimeoutExpired")]:
        def broken(command, error=error):
            raise error
        fake = FakeSqlcmd(ok_scenario())
        try:
            with mock.patch.object(fix_test, "run_openssl", broken):
                out = fake.run(fake.document())
            STATUSES.add(out["status"])
            want = ("precondition", False, [f"the openssl command could not check the signature: {kind}"])
            if (out["status"], out["continue"], out["reasons"]) != want or fake.calls() or fake.claim_files():
                problems.append(f"an openssl that {label} gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and the claims {fake.claim_files()}")
        finally:
            fake.close()
    return problems


def problems_password_is_not_printed():
    problems = Problems()
    fake, out, doc = run_with([{"stderr": "Msg 102, Level 15, State 1: syntax", "exit": 1, "echo_password": True}])
    try:
        text = json.dumps(out)
        if PASSWORD in text:
            problems.append("the password is in the output")
        if out["reasons"] != ["the batch failed before the checks, so no variant ran: sqlcmd failed with exit code 1: Msg 102, Level 15, State 1: syntax password was <password>"]:
            problems.append(f"the reason is {out['reasons']}")
    finally:
        fake.close()
    return problems


@contextlib.contextmanager
def in_empty_folder():
    """A relative result_dir would make a folder in the working directory when a defect lets it through: let that be a folder that goes away."""
    old = os.getcwd()
    with tempfile.TemporaryDirectory() as folder:
        os.chdir(folder)
        try:
            yield
        finally:
            os.chdir(old)


def problems_input():
    problems = Problems()
    base = make_action()
    cases = []

    def edit(label, change, want):
        cases.append((label, change, want))

    def doc_edit(path, value):
        def change(doc):
            target = doc
            for key in path[:-1]:
                target = target[key]
            if value is KeyError:
                del target[path[-1]]
            else:
                target[path[-1]] = value
        return change

    edit("run_key with a colon", doc_edit(["run_key"], "morning-check:2026"),
         ["run_key must be 1 to 80 letters, digits, dots, underscores or hyphens, and not a Windows device name"])
    edit("run_key device name", doc_edit(["run_key"], "NUL"),
         ["run_key must be 1 to 80 letters, digits, dots, underscores or hyphens, and not a Windows device name"])
    edit("run_key with a slash", doc_edit(["run_key"], "../x"),
         ["run_key must be 1 to 80 letters, digits, dots, underscores or hyphens, and not a Windows device name"])
    edit("run_key with a backslash", doc_edit(["run_key"], "a\\b"),
         ["run_key must be 1 to 80 letters, digits, dots, underscores or hyphens, and not a Windows device name"])
    edit("runs 21", doc_edit(["action", "payload", "runs"], 21), ["action.payload.runs must be a whole number from 1 to 20"])
    edit("21 variants", doc_edit(["action", "payload", "variants"], [{"variant_id": i, "variant_name": f"v{i}", "variant_sql": "SELECT 1;"} for i in range(1, 22)]),
         ["action.payload.variants holds 21 variants, and the most that one run takes is 20"])
    edit("a variant of 100001 characters", doc_edit(["action", "payload", "variants", 1, "variant_sql"], "x" * 100001),
         ["action.payload.variants[2] variant_sql is 100001 characters, and the most that a variant takes is 100000"])
    edit("request_id with a slash", doc_edit(["request_id"], "../x"), ["request_id must be 1 to 64 letters, digits, underscores or hyphens"])
    edit("no hash", doc_edit(["payload_hash"], KeyError), ["payload_hash is missing"])
    edit("no source server", doc_edit(["action", "payload", "source", "server"], KeyError), ["action.payload.source needs a server and a database"])
    edit("runs 0", doc_edit(["action", "payload", "runs"], 0), ["action.payload.runs must be a whole number from 1 to 20"])
    edit("runs true", doc_edit(["action", "payload", "runs"], True), ["action.payload.runs must be a whole number from 1 to 20"])
    edit("one variant", doc_edit(["action", "payload", "variants"], base["payload"]["variants"][:1]),
         ["action.payload.variants needs the original and at least one other variant"])
    edit("duplicate id", doc_edit(["action", "payload", "variants", 1, "variant_id"], 1), ["action.payload.variants[2] repeats variant_id 1"])
    edit("long name", doc_edit(["action", "payload", "variants", 1, "variant_name"], "x" * 101),
         ["action.payload.variants[2] needs a variant_name of 1 to 100 characters"])
    edit("blank sql", doc_edit(["action", "payload", "variants", 1, "variant_sql"], "  "), ["action.payload.variants[2] needs variant_sql"])
    edit("lone surrogate", doc_edit(["action", "payload", "variants", 1, "variant_sql"], "SELECT '\ud800' FROM dbo.Posts AS p"),
         ["action.payload.variants[2] variant_sql is not text that SQL Server can hold"])
    edit("wrong kind", doc_edit(["action", "kind"], "run_sql_on_copy"), ["action.kind must be compare_query_variants"])
    edit("result_columns blank", doc_edit(["action", "payload", "result_columns"], " "),
         ["action.payload.result_columns must be null or the column list as text"])
    harness = "the settings file's harness_sha256 must be the 64 hexadecimal digits that install.sql printed"
    for label, changes, want in [
            ("no harness hash", {"harness_sha256": KeyError}, [harness]), ("short harness hash", {"harness_sha256": "abc"}, [harness]),
            ("no login", {"login": ""}, ["the settings file has no login"]),
            ("no approver_public_key", {"approver_public_key": KeyError}, ["the settings file has no approver_public_key"]),
            ("no approver_key_owner", {"approver_key_owner": " "}, ["the settings file has no approver_key_owner"]),
            ("no server and no database", {"server": KeyError, "database": 7}, ["the settings file has no server", "the settings file has no database"]),
            ("blank sqlcmd", {"sqlcmd": " "}, ["the settings file's sqlcmd must be the name or path of sqlcmd"]),
            ("timeout zero", {"timeout_seconds": 0}, [TIMEOUT_RANGE]),
            ("timeout 10", {"timeout_seconds": 10}, [TIMEOUT_RANGE]),
            ("timeout 65545", {"timeout_seconds": 65545}, [TIMEOUT_RANGE]),
            ("timeout a float", {"timeout_seconds": 20.5}, [TIMEOUT_RANGE]),
            ("timeout true", {"timeout_seconds": True}, [TIMEOUT_RANGE]),
            ("no result_dir", {"result_dir": KeyError}, ["the settings file has no result_dir"]),
            ("a blank result_dir", {"result_dir": " "}, ["the settings file has no result_dir"]),
            ("a relative result_dir", {"result_dir": "reports"}, ["the settings file's result_dir must be an absolute path"]),
            ("a result_dir that is a relative path with a folder", {"result_dir": os.path.join("..", "reports")},
             ["the settings file's result_dir must be an absolute path"])]:
        fake = FakeSqlcmd([{}])
        try:
            try:
                with in_empty_folder():
                    out = fake.run(fake.document(copy.deepcopy(base)), **changes)
            except Exception as problem:  # a settings file with no result_dir that is let through ends in a crash, which is a problem here
                problems.append(f"settings {label}: the step crashed with {problem.__class__.__name__}")
                continue
            STATUSES.add(out["status"])
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls():
                problems.append(f"settings {label}: gave {out['status']} {out['reasons']}")
        finally:
            fake.close()
    for label, change, want in cases:
        fake = FakeSqlcmd([{}])
        try:
            doc = fake.document(copy.deepcopy(base))
            change(doc)
            out = fake.run(doc)
            STATUSES.add(out["status"])
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls():
                problems.append(f"{label}: gave {out['status']} {out['reasons']}")
        finally:
            fake.close()
    return problems


KEPT_NOTHING = "no sqlcmd call and no claim"
TIMEOUT_RANGE = "the settings file's timeout_seconds must be a whole number from 11 to 65544"


def clock_at(seconds):
    """A replacement for fix_test.datetime whose now() is the given time, in place of the host clock."""
    moment = fix_test.datetime.fromtimestamp(seconds, fix_test.timezone.utc)

    class ClockAtTheGivenTime(fix_test.datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    return ClockAtTheGivenTime


def refused(problems, label, want, doc_changes=None, settings=None, action=None, token_action=None, token_args=None, patch=None):
    """One run that must be a precondition with exactly the reasons `want`, with no sqlcmd call and no claim."""
    fake = FakeSqlcmd(ok_scenario())
    try:
        act = action or make_action()
        doc = fake.document(act)
        if token_args is not None or token_action is not None:
            doc["approval_token"] = make_token(token_action or act, **(token_args or {}))
        for key, value in (doc_changes or {}).items():
            if value is KeyError:
                del doc[key]
            else:
                doc[key] = value
        with (patch or mock.patch.dict(os.environ, {})):
            out = fake.run(doc, **(settings or {}))
        STATUSES.add(out["status"])
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls() or fake.claim_files():
            problems.append(f"{label}: gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and the claims {fake.claim_files()}")
    finally:
        fake.close()


def problems_approval():
    problems = Problems()
    action = make_action()
    digest = approval_gate.payload_hash(action)
    rid = approval_gate.request_id_for(RUN_KEY, digest)

    def entry(**changes):
        return dict({"request_id": rid, "payload_hash": digest, "decision": "approve"}, **changes)

    def claims(**changes):
        return {"token_args": {"claims": changes}}

    bad_signature = ["the signature of the token does not verify against the approver's public key"]
    not_compact = ["approval_token is not a compact token of three base64url parts"]
    other = make_action()
    other["payload"]["variants"][1]["variant_sql"] = "UPDATE dbo.Posts SET Score = 0; SELECT p.Id FROM dbo.Posts AS p;"
    for label, want, extra in [
            ("no token", ["approval_token is missing"], {"doc_changes": {"approval_token": KeyError}}),
            ("a blank token", ["approval_token is missing"], {"doc_changes": {"approval_token": "  "}}),
            ("two parts", not_compact, {"doc_changes": {"approval_token": "a.b"}}),
            ("a Bearer prefix", not_compact, {"doc_changes": {"approval_token": "Bearer " + make_token(action)}}),
            ("characters outside base64url", not_compact, {"doc_changes": {"approval_token": "!!!.@@@.###"}}),
            ("parts that do not decode", ["approval_token does not decode as a header, claims and a signature"], {"doc_changes": {"approval_token": "aaaa.bbbb.cccc"}}),
            # #493 item 1: a part of JSON nested far deeper than Python reads raises RecursionError, which is no ValueError, so the step crashed
            ("a header nested too deep", ["approval_token does not decode as a header, claims and a signature"],
             {"doc_changes": {"approval_token": base64.urlsafe_b64encode(b"[" * 100000).rstrip(b"=").decode("ascii") + ".bbbb.cccc"}}),
            ("claims nested too deep", ["approval_token does not decode as a header, claims and a signature"],
             {"doc_changes": {"approval_token": base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode("ascii") + "."
                              + base64.urlsafe_b64encode(b"[" * 100000).rstrip(b"=").decode("ascii") + ".cccc"}}),
            ("alg none", ["the token's header does not say RS256"], {"token_args": {"header": {"alg": "none"}}}),
            ("alg HS256", ["the token's header does not say RS256"], {"token_args": {"header": {"alg": "HS256"}}}),
            ("a wrong signature", bad_signature, {"token_args": {"signature": b"x" * 32}}),
            ("claims changed after signing", bad_signature, {"token_args": {"sign_claims": {"iss": "agent-workflows-lab"}}}),
            ("a bad signature and expired claims: the signature is judged first", bad_signature,
             {"token_args": {"signature": b"x", "claims": {"exp": int(time.time()) - 10}}}),
            ("reject", ["the token's decision for this request is reject, not approve"], claims(decisions=[entry(decision="reject")])),
            ("neither approve nor reject", ["the decision is neither approve nor reject"], claims(decisions=[entry(decision="maybe")])),
            ("a decision for another request", ["the token has no decision for this request"], claims(decisions=[entry(request_id="0" * 16)])),
            ("no decisions", ["the token has no decision for this request"], claims(decisions=[])),
            ("this request with the hash of another action", ["the decision's payload_hash is not the hash of the action"], claims(decisions=[entry(payload_hash="1" * 64)])),
            ("a hash that is not hex", ["the decision's payload_hash is not 64 lowercase hex characters"], claims(decisions=[entry(payload_hash="xyz")])),
            ("two decisions for the request", ["the token has two decisions for this request"], claims(decisions=[entry(), entry()])),
            ("decisions that is not a list", ["the token's decisions is not a list"], claims(decisions="x")),
            ("another issuer", ["the token's iss is not agent-workflows-lab"], claims(iss="someone")),
            ("expired", ["the token has expired"], claims(exp=int(time.time()) - 10)),
            ("no exp", ["the token's exp is missing or is not a whole number"], claims(exp=KeyError)),
            # Issue 297: the step's clock is read at the call. A clock read once at import is the host clock, and under it the same
            # token is still good, so the step would go on to run the variants.
            ("a clock 2 hours ahead of the host, so the token has expired by it", ["the token has expired"],
             {"patch": mock.patch.object(fix_test, "datetime", clock_at(time.time() + 7200))}),
            ("a sub that is not the key owner", ["the token's sub is not the owner of the key"], claims(sub="someone.else")),
            ("no sub", ["the token has no sub"], claims(sub=KeyError)),
            ("a request_id that approval-gate did not make", ["request_id is not the ID that approval-gate makes for this run_key and this action"],
             {"doc_changes": {"request_id": "req-1"}}),
            ("a valid token for another action, under that action's own hash and request ID", ["the token has no decision for this request"],
             {"action": other, "token_action": action}),
            ("a public key file that is not there", ["the approver's public key file could not be read: FileNotFoundError"],
             {"settings": {"approver_public_key": os.path.join(tempfile.gettempdir(), "no-such-key-for-fix-test.pem")}}),
            ("no openssl", ["the openssl command was not found on PATH, so the signature of the token cannot be checked"],
             {"patch": mock.patch.object(fix_test.shutil, "which", lambda name, *a, **k: None if name == "openssl" else shutil_which(name))}),
    ]:
        refused(problems, label, want, **extra)
    # A good token: one openssl call on files in a folder that is gone afterwards, with the signing input and the signature in them.
    fake = FakeSqlcmd(ok_scenario())
    try:
        doc = fake.document()
        out = fake.run(doc)
        STATUSES.add(out["status"])
        if (out["status"], out["continue"], out["reasons"]) != ("ok", True, []):
            problems.append(f"a good token gave {out['status']} {out['reasons']}")
        calls = fake.openssl_calls()
        head, body, signature = doc["approval_token"].split(".")
        if len(calls) != 1 or len(calls[0]["args"]) != 7 or calls[0]["args"][:3] != ["dgst", "-sha256", "-verify"] or calls[0]["args"][4] != "-signature":
            problems.append(f"the check ran {[c['args'][:5] for c in calls]}, not one openssl dgst -sha256 -verify with the public key of the settings")
        else:
            # openssl is given the PEM block that fix_test.py read, in the same new folder, never the key file of the settings.
            with open(fake.key_file, "rb") as f:
                block = f.read()
            if calls[0]["args"][3] == fake.key_file or os.path.dirname(calls[0]["args"][3]) != os.path.dirname(calls[0]["args"][5]) or base64.b64decode(calls[0].get("key", "")).rstrip(b"\r\n") != block.rstrip(b"\r\n"):
                problems.append("openssl was not given the PEM block that the check read, in the new temporary folder")
            if base64.b64decode(calls[0]["data"]) != (head + "." + body).encode("ascii"):
                problems.append("openssl was not given the signing input of the token")
            if base64.b64decode(calls[0]["signature"]) != base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)):
                problems.append("openssl was not given the signature of the token")
            paths = calls[0]["args"][5:]
            if os.path.dirname(paths[0]) != os.path.dirname(paths[1]) or os.path.dirname(paths[0]) in (fake.result_dir, tempfile.gettempdir()) or any(os.path.exists(x) for x in paths):
                problems.append("the files for openssl are not in a new temporary folder that is removed afterwards")
    finally:
        fake.close()
    # c8 (T4): an approver_public_key of ~/<file> is read from the home folder, as settings.example.json writes it
    fake = FakeSqlcmd(ok_scenario())
    try:
        with mock.patch.dict(os.environ, {"HOME": fake.dir.name, "USERPROFILE": fake.dir.name}):
            out = fake.run(fake.document(), approver_public_key="~/" + os.path.basename(fake.key_file))
        STATUSES.add(out["status"])
        if (out["status"], out["reasons"]) != ("ok", []):
            problems.append(f"an approver_public_key of ~/<file> gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    return problems


def problems_input_keys():
    problems = Problems()
    got_config = "the input has a config, and the step takes its program, server, login and password file from the settings file only"
    got_result_dir = "the input has a result_dir, and the step takes the result folder from the settings file only"
    for label, changes, want in [
            ("config.sqlcmd", {"config": {"sqlcmd": sys.executable}}, [got_config]),
            ("config.password_file", {"config": {"password_file": os.path.join(tempfile.gettempdir(), "any-file")}}, [got_config]),
            ("config.server", {"config": {"server": "elsewhere"}}, [got_config]),
            ("a settings key in the input", {"server": "elsewhere"}, ["the input has a key that the step does not take: 'server'"]),
            ("result_dir in the input", {"result_dir": os.path.join(tempfile.gettempdir(), "elsewhere")}, [got_result_dir]),
            ("result_dir and config, in order", {"result_dir": "x", "config": {}}, [got_config, got_result_dir]),
            ("two keys, in order", {"zeta": 1, "alpha": 2}, ["the input has a key that the step does not take: 'alpha'",
                                                              "the input has a key that the step does not take: 'zeta'"])]:
        refused(problems, label, want, doc_changes=changes)
    return problems


def problems_result_dir():
    """K: the claim of one approval is in the folder of the settings file. The same signed document with a folder of its own is refused,
    and a replay of the same document runs nothing."""
    problems = Problems()
    refusal = ["the input has a result_dir, and the step takes the result folder from the settings file only"]
    fake = FakeSqlcmd(ok_scenario())
    try:
        doc = fake.document()
        first = fake.run(doc)
        other = os.path.join(fake.dir.name, "other-results")
        again = fake.run(dict(doc, result_dir=other))
        replay = fake.run(doc)
        STATUSES.update([first["status"], again["status"], replay["status"]])
        if (first["status"], first["already_done"], os.path.dirname(first.get("result_path", ""))) != ("ok", False, fake.result_dir):
            problems.append(f"the first call gave {first['status']} with the result in {first.get('result_path')}, and not in the folder of the settings file")
        if (again["status"], again["continue"], again["already_done"], again["reasons"]) != ("precondition", False, False, refusal):
            problems.append(f"the same document with another result_dir gave {again['status']} {again['reasons']}")
        if os.path.exists(other) or fake.claim_files() != [fake.claim_name()]:
            problems.append(f"the same document with another result_dir left a folder or a claim: {os.path.exists(other)} {fake.claim_files()}")
        if (replay["status"], replay["already_done"]) != ("ok", True):
            problems.append(f"a replay of the same document gave {replay['status']} already_done {replay['already_done']}")
        if len(fake.calls()) != 2:
            problems.append(f"one approval ran sqlcmd {len(fake.calls())} times, not the 2 calls of one run")
    finally:
        fake.close()
    # K3: a result_dir of ~/results is the folder in the home, for the test of an absolute path and for the step alike
    fake = FakeSqlcmd(ok_scenario())
    try:
        with in_empty_folder(), mock.patch.dict(os.environ, {"HOME": fake.dir.name, "USERPROFILE": fake.dir.name}):
            out = fake.run(fake.document(), result_dir="~/results")
            STATUSES.add(out["status"])
            if (out["status"], out["reasons"]) != ("ok", []) or fake.claim_files() != [fake.claim_name()]:
                problems.append(f"a result_dir of ~/results gave {out['status']} {out['reasons']} and left {fake.claim_files()} in the home folder")
            if os.listdir("."):
                problems.append(f"a result_dir of ~/results made {os.listdir('.')} in the working directory")
    finally:
        fake.close()
    # #97 item 2: with a relative home, ~/results is a folder that depends on the working directory, so it is refused
    fake = FakeSqlcmd(ok_scenario())
    try:
        with in_empty_folder(), mock.patch.dict(os.environ, {"HOME": "rel", "USERPROFILE": "rel"}):
            out = fake.run(fake.document(), result_dir="~/results")
            STATUSES.add(out["status"])
            want = ["the settings file's result_dir must be an absolute path"]
            if (out["status"], out["reasons"]) != ("precondition", want) or fake.calls() or os.listdir("."):
                problems.append(f"a result_dir of ~/results with a relative home gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and made {os.listdir('.')}")
    finally:
        fake.close()
    return problems


class MatchAtStart:
    """A stand-in for a compiled pattern that finds its match only at the start of the text, as re.match does (a plant)."""

    def __init__(self, pattern):
        self.pattern = pattern

    def search(self, text):
        return self.pattern.match(text)


def root_is_absolute(path):
    """os.path.isabs as POSIX and Python before 3.13 give it: a path that starts with a separator is absolute, with or without a drive.
    On Windows with Python 3.13 the root of the current drive is not absolute, which hides the empty home from the case."""
    return path.startswith(("/", "\\")) or bool(os.path.splitdrive(path)[0])


def home_text_unchanged(path):
    """os.path.expanduser as ntpath gives it for a leading ~ alone or before a separator: the home text from HOME or USERPROFILE with the rest of the
    path after it, and no change to the slashes of the home. posixpath strips the trailing slashes of the home and gives the root for the rest, so a
    home of // reads as / there, and the row of the case that holds a home of // could not tell the rule of the step from the rule of the plant (#157 finding 1)."""
    if path != "~" and not path.startswith(("~/", "~\\")):
        return path
    return os.environ.get("USERPROFILE", os.environ.get("HOME", "")) + path[1:]


def problems_home_in_settings():
    """#97 items 4 and 5: a leading ~ alone or before a slash is the home folder in result_dir, approver_public_key and password_file. A ~ followed by a
    name is another account's home, and the settings file is refused with a reason that names the setting."""
    problems = Problems()
    for field in ("result_dir", "approver_public_key", "password_file"):
        for text in ("~awl-no-such-account/x", "~awl-no-such-account", "~_x/y"):
            fake = FakeSqlcmd(ok_scenario())
            try:
                with in_empty_folder():
                    out = fake.run(fake.document(), **{field: text})
                    STATUSES.add(out["status"])
                    want = [f"the settings file's {field} must not start with ~ and a name: only a ~ alone or before a slash is the home folder"]
                    if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls() or fake.claim_files() or os.listdir("."):
                        problems.append(f"a {field} of {text} gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and the claims {fake.claim_files()}")
            finally:
                fake.close()
    # #97 field-2 finding 1: ~\results is the home folder on Windows, and a relative path where the backslash is no separator
    fake = FakeSqlcmd(ok_scenario())
    try:
        with mock.patch.dict(os.environ, {"HOME": fake.dir.name, "USERPROFILE": fake.dir.name}):
            out = fake.run(fake.document(), result_dir="~\\results")
        STATUSES.add(out["status"])
        if os.name == "nt":
            if (out["status"], out["reasons"]) != ("ok", []):
                problems.append(f"a result_dir of ~\\results on Windows gave {out['status']} {out['reasons']}")
        elif (out["status"], out["reasons"], fake.calls()) != ("precondition", ["the settings file's result_dir must be an absolute path"], []):
            problems.append(f"a result_dir of ~\\results off Windows gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    # #97 field-2 finding 4: a key or a password file that is a relative path is read from the working directory, so it is refused
    for field, text in (("approver_public_key", "k.pem"), ("password_file", "pw"), ("approver_public_key", "~\\k.pem"), ("password_file", "~\\pw")):
        if os.name == "nt" and text.startswith("~"):
            continue  # on Windows ~\x is a file in the home folder
        fake = FakeSqlcmd(ok_scenario())
        try:
            with in_empty_folder():
                out = fake.run(fake.document(), **{field: text})
                STATUSES.add(out["status"])
                if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, [f"the settings file's {field} must be an absolute path"]) \
                        or fake.calls() or fake.claim_files():
                    problems.append(f"a {field} of {text} gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and the claims {fake.claim_files()}")
        finally:
            fake.close()
    # #111 item 6 (field-1, 6c70577 finding 4): a relative home is refused for the key and the password file too, not for result_dir alone
    for field, text in (("approver_public_key", "~/k.pem"), ("password_file", "~/pw")):
        fake = FakeSqlcmd(ok_scenario())
        try:
            with in_empty_folder(), mock.patch.dict(os.environ, {"HOME": "rel", "USERPROFILE": "rel"}):
                out = fake.run(fake.document(), **{field: text})
                STATUSES.add(out["status"])
                if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, [f"the settings file's {field} must be an absolute path"]) \
                        or fake.calls() or fake.claim_files():
                    problems.append(f"a {field} of {text} with a relative home gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
        finally:
            fake.close()
    # #111 item 5 (field-1, 6c70577 finding 3): an empty home makes ~ the root of the drive, so a leading ~ is refused for each of the three fields
    # #137 item 3 (field-1, finding 3 of PR 130) and #154 item 4 (plant 08): a home of / or of only slashes is the root too, so it is refused for the same three fields with the same reason, and the README says so
    for home, field, text in [(home, field, text) for home in ("", "/", "//")
                              for field, text in (("result_dir", "~/results"), ("approver_public_key", "~/k.pem"), ("password_file", "~/pw"), ("result_dir", "~"))]:
        fake = FakeSqlcmd(ok_scenario())
        try:
            with in_empty_folder(), mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}), mock.patch.object(os.path, "isabs", root_is_absolute), \
                    mock.patch.object(os.path, "expanduser", home_text_unchanged):
                out = fake.run(fake.document(), **{field: text})
                STATUSES.add(out["status"])
                if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, [f"the settings file's {field} must be an absolute path"]) \
                        or fake.calls() or fake.claim_files() or os.listdir("."):
                    problems.append(f"a {field} of {text} with a home of {home!r} gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
        finally:
            fake.close()
    # #126 (field-1, plant 20 of 8f4434b): a ~ that does not start the path is part of a name, as in a short Windows folder name
    for field in ("result_dir",):
        fake = FakeSqlcmd(ok_scenario())
        try:
            odd = os.path.join(fake.dir.name, "a~b", "x")
            out = fake.run(fake.document(), **{field: odd})
            STATUSES.add(out["status"])
            if (out["status"], out["reasons"]) != ("ok", []):
                problems.append(f"a {field} with a ~ in the middle of the path gave {out['status']} {out['reasons']}")
        finally:
            fake.close()
    for text in ("/tmp/a~b/x", "a~b", "C:\\USERS\\TESTUS~1\\x"):
        if fix_test.names_another_home(text):
            problems.append(f"a path of {text} is read as another account's home")
    # item 5: a password_file of ~/<file> is read from the home folder, as the README writes it
    fake = FakeSqlcmd(ok_scenario())
    try:
        with open(os.path.join(fake.dir.name, "home-password"), "w", encoding="utf-8", newline="") as f:
            f.write(PASSWORD + "\n")
        with mock.patch.dict(os.environ, {"HOME": fake.dir.name, "USERPROFILE": fake.dir.name}):
            out = fake.run(fake.document(), password_file="~/home-password")
        STATUSES.add(out["status"])
        if (out["status"], out["reasons"]) != ("ok", []):
            problems.append(f"a password_file of ~/<file> gave {out['status']} {out['reasons']}")
    finally:
        fake.close()
    # a ~ alone is the home folder: the claim goes in it
    fake = FakeSqlcmd(ok_scenario())
    try:
        with mock.patch.dict(os.environ, {"HOME": fake.dir.name, "USERPROFILE": fake.dir.name}):
            out = fake.run(fake.document(), result_dir="~")
        STATUSES.add(out["status"])
        if (out["status"], out["reasons"]) != ("ok", []) or fake.claim_name() not in os.listdir(fake.dir.name):
            problems.append(f"a result_dir of ~ gave {out['status']} {out['reasons']} and left {os.listdir(fake.dir.name)} in the home folder")
    finally:
        fake.close()
    return problems


def problems_stored_result():
    problems = Problems()
    for label, stored, want in [
            ("a file written by hand", {"status": "ok", "continue": True, "matching": [2]},
             [f"the stored result's {f} is not this run's {f}, so it is not returned" for f in ("run_key", "request_id", "payload_hash")]),
            ("another hash", {"status": "ok", "continue": True, "run_key": RUN_KEY, "request_id": "RID", "payload_hash": "1" * 64},
             ["the stored result's payload_hash is not this run's payload_hash, so it is not returned"]),
            ("another run_key", {"status": "ok", "continue": True, "run_key": "other", "request_id": "RID", "payload_hash": "HASH"},
             ["the stored result's run_key is not this run's run_key, so it is not returned"])]:
        fake = FakeSqlcmd(ok_scenario())
        try:
            doc = fake.document()
            stored = {k: (doc["request_id"] if v == "RID" else doc["payload_hash"] if v == "HASH" else v) for k, v in stored.items()}
            os.makedirs(fake.result_dir)
            with open(os.path.join(fake.result_dir, fake.claim_name()), "w", encoding="utf-8") as f:
                json.dump(stored, f)
            out = fake.run(doc)
            STATUSES.add(out["status"])
            if (out.get("status"), out.get("continue"), out.get("already_done"), out.get("reasons")) != ("error", False, False, want) or fake.calls():
                problems.append(f"{label}: gave {out.get('status')} {out.get('reasons')} after {len(fake.calls())} calls")
        finally:
            fake.close()
    return problems


def main_in_process(fake, argv, home):
    """fix_test.main with this fake's sqlcmd, the home folder `home`, and the output as JSON."""
    out = io.StringIO()
    with mock.patch.object(fix_test.Path, "home", return_value=__import__("pathlib").Path(home)):
        code = fix_test.main(argv, io.StringIO(), out)
    return code, json.loads(out.getvalue())


def problems_settings_file():
    problems = Problems()
    fake = FakeSqlcmd(ok_scenario())
    try:
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".step-runner"))
            default = os.path.join(home, ".step-runner", "fix-test.json")
            input_path = os.path.join(home, "in.json")
            with open(input_path, "w", encoding="utf-8") as f:
                json.dump(fake.document(), f)
            explicit = os.path.join(home, "explicit.json")
            with open(default, "w", encoding="utf-8") as f:
                json.dump(fake.settings(), f)
            code, out = main_in_process(fake, ["fix_test.py", input_path], home)
            STATUSES.add(out["status"])
            if (code, out["status"], out["continue"]) != (0, "ok", True) or len(fake.calls()) != 2:
                problems.append(f"the default settings file gave {code} {out['status']} {out.get('reasons')}")
            with open(explicit, "w", encoding="utf-8") as f:
                json.dump(fake.settings(login=KeyError), f)
            code, out = main_in_process(fake, ["fix_test.py", "--settings", explicit, input_path], home)
            if (code, out["status"], out["reasons"]) != (1, "precondition", ["the settings file has no login"]) or len(fake.calls()) != 2:
                problems.append(f"--settings did not name the file that is read: {out['status']} {out.get('reasons')}")
            code, out = main_in_process(fake, ["fix_test.py", "--settings", os.path.join(home, "missing.json"), input_path], home)
            if (code, out["status"], out["reasons"]) != (1, "precondition", ["the settings file could not be read as a JSON object: FileNotFoundError"]) \
                    or len(fake.calls()) != 2:
                problems.append(f"a missing settings file gave {out['status']} {out.get('reasons')}")
            with open(explicit, "w", encoding="utf-8") as f:
                f.write("[1]")
            code, out = main_in_process(fake, ["fix_test.py", "--settings", explicit, input_path], home)
            if (code, out["status"], out["reasons"]) != (1, "precondition", ["the settings file could not be read as a JSON object: ValueError"]):
                problems.append(f"a settings file that is not an object gave {out['status']} {out.get('reasons')}")
            STATUSES.add(out["status"])
        with open(os.path.join(HERE, "settings.example.json"), encoding="utf-8") as f:
            example = json.load(f)
        if fix_test.check_settings(dict(example, result_dir=os.path.abspath(example["result_dir"]))) != [] or sorted(example) != sorted(list(fake.settings()) + ["sqlcmd"]):
            problems.append("settings.example.json is not a settings file with every key that the step reads")
    finally:
        fake.close()
    return problems


# The check text and the gate (#42, field-2 round 2 item 7 and round 3 N6). The T-SQL of the gate runs only in the live cases, and a gate
# that is broken still gives the right status offline, because the Python side reads the check row. These two pin what the batch is
# made of: the checks that the login's rights depend on, in order, and the gate and the tamper test built from them. The gate pin is
# built from CHECKS, so a correct change to CHECKS changes the pin with it.
CHECK_FRAGMENTS = {
    "marker_present": ["ep.class = 0", "ep.name = N'agent_workflows_copy'"],
    "marker_matches": ["ep.class = 0", "ep.name = N'agent_workflows_copy'", "COLLATE Latin1_General_100_BIN2", "N'/' + DB_NAME()"],
    "is_sysadmin": ["IS_SRVROLEMEMBER(N'sysadmin')"],
    "is_db_owner": ["IS_MEMBER(N'db_owner')"],
    "is_db_datawriter": ["IS_MEMBER(N'db_datawriter')"],
    "is_db_ddladmin": ["IS_MEMBER(N'db_ddladmin')"],
    "server_permissions_extra": ["sys.fn_my_permissions(NULL, N'SERVER')", "NOT IN (N'CONNECT SQL', N'VIEW ANY DATABASE')"],
    "database_permissions_extra": ["sys.fn_my_permissions(NULL, N'DATABASE')",
                                   "NOT IN (N'CONNECT', N'SELECT', N'VIEW DEFINITION', N'VIEW SECURITY DEFINITION', N'VIEW PERFORMANCE DEFINITION', N'VIEW ANY COLUMN ENCRYPTION KEY DEFINITION', N'VIEW ANY COLUMN MASTER KEY DEFINITION')"],
    "objects_with_changing_rights": ["FROM #fix_test_objects AS m"],
    "objects_with_changing_rights_names": ["FROM #fix_test_objects AS m"],
    "schemas_with_changing_rights": [f"HAS_PERMS_BY_NAME(QUOTENAME(s.name), N'SCHEMA', N'{right}') = 1"
                                     for right in ("EXECUTE", "INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "TAKE OWNERSHIP")],
    "harness_exists": ["OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')"],
    "harness_executable": ["HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'EXECUTE')"],
    "harness_definition_visible": ["HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'VIEW DEFINITION')"],
    "harness_sha256": ["FROM master.sys.sql_modules AS sm", "HASHBYTES('SHA2_256', sm.definition)", "OBJECT_ID(N'master.dbo.sp_CompareQueryVariants')"],
    "harness_unchanged": ["FROM master.sys.sql_modules AS sm", "HASHBYTES('SHA2_256', sm.definition) = 0x", "OBJECT_ID(N'master.dbo.sp_CompareQueryVariants')"],
    "harness_executes_as": ["FROM master.sys.sql_modules AS sm", "sm.execute_as_principal_id IS NOT NULL"],
    "harness_signatures": ["FROM master.sys.crypt_properties AS cp", "cp.class = 1", "cp.major_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants')"],
    "local_object_absent": ["OBJECT_ID(N'dbo.sp_CompareQueryVariants') IS NULL"],
    "deny_execute_in_copy": ["FROM sys.database_permissions AS dp", "dp.class = 0", "dp.permission_name = N'EXECUTE'", "dp.state = 'D'",
                             "dp.grantee_principal_id = DATABASE_PRINCIPAL_ID()"],
    "master_changing_rights": ([f"ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'{right}'), 1)"
                                for right in ("ALTER", "CONTROL", "TAKE OWNERSHIP")]
                               + [f"ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'{right}'), 1)" for right in ("ALTER", "INSERT", "UPDATE", "DELETE", "CONTROL")]),
    "no_temp_synonym": ["FROM sys.synonyms AS s", "PARSENAME(s.base_object_name, 1) LIKE N'#%'", "THEN 0\n        ELSE 1"],
    "no_other_deny": ["FROM sys.database_permissions AS dp", "dp.state = 'D'", "dp.class = 0", "dp.permission_name = N'EXECUTE'",
                      "dp.grantee_principal_id = DATABASE_PRINCIPAL_ID()", "dp.grantee_principal_id = DATABASE_PRINCIPAL_ID(N'public')",
                      "USER_NAME(dp.grantee_principal_id) IS NULL", "IS_MEMBER(USER_NAME(dp.grantee_principal_id)) = 1", "THEN 0\n        ELSE 1"],
}
OBJECT_FRAGMENTS = ([f"HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'{right}') = 1" for right in ("EXECUTE", "INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "TAKE OWNERSHIP")]
                    + ["HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'UPDATE', c.name, N'COLUMN') = 1", "FROM sys.columns AS c", "o.parent_object_id = 0"])


def run_batch_of_ok_run():
    fake, out, doc = run_with(ok_scenario())
    try:
        return fake.calls()[0]["batch"]
    finally:
        fake.close()


def problems_check_text():
    problems = Problems()
    batch = run_batch_of_ok_run()
    if not batch.startswith("SET NOCOUNT ON;\n"):
        problems.append("the batch does not start with SET NOCOUNT ON")
    head = batch.partition("INTO #fix_test_checks")[0]
    positions = []
    for name in fix_test.CHECK_COLUMNS:
        at = head.find(f"\n    {name} = ", positions[-1] + 1 if positions else 0)
        if at < 0:
            problems.append(f"the check {name} is not in the batch, or it is out of order")
            return problems
        positions.append(at)
    segments = {name: head[at:(positions[i + 1] if i + 1 < len(positions) else len(head))] for i, (name, at) in enumerate(zip(fix_test.CHECK_COLUMNS, positions))}
    for name, fragments in CHECK_FRAGMENTS.items():
        for fragment in fragments:
            if fragment not in segments[name]:
                problems.append(f"the check {name} does not hold {fragment!r}")
    objects = head[:positions[0]]
    for fragment in OBJECT_FRAGMENTS:
        if fragment not in objects:
            problems.append(f"the objects with a changing right are not found with {fragment!r}")
    if batch.count("INTO #fix_test_objects") != 1 or batch.count("HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'EXECUTE')") != 1:
        problems.append("the objects with a changing right are not found once into a temp table, and read from it")
    if not 0 <= batch.find("INTO #fix_test_objects") < batch.find("INTO #fix_test_checks"):
        problems.append("the objects are not found before the check row that counts them")
    return problems


def problems_gate_text():
    problems = Problems()
    batch = run_batch_of_ok_run()
    wanted = [f"c.{name} = {want}" for name, _, want in fix_test.CHECKS if want is not None]
    gate = ("IF NOT EXISTS\n(\n    SELECT\n        1/0\n    FROM #fix_test_checks AS c\n    WHERE " + "\n    AND   ".join(wanted)
            + "\n)\nBEGIN\n    RETURN;\nEND;\n\n")
    if gate not in batch:
        problems.append("the gate is not IF NOT EXISTS with every wanted check joined by AND, then RETURN")
    elif not batch.index("FROM #fix_test_checks AS c;") < batch.index(gate) < batch.index("CREATE TABLE #variants"):
        problems.append("the gate is not between the check row and the variants table")
    declare = f"DECLARE\n    @variants_hash varbinary(32) = {fix_test.VARIANTS_HASH};"
    compare = f"IF ISNULL({fix_test.VARIANTS_HASH}, 0x) <> ISNULL(@variants_hash, 0x)"
    harness = batch.find("EXECUTE dbo.sp_CompareQueryVariants")
    if not 0 <= batch.find(declare) < harness < batch.find(compare):
        problems.append("the hash of #variants is not kept before the harness and compared with the hash after it")
    if batch.count("FIXTEST_TAMPER") != 2:
        problems.append("a difference in the hash of #variants, or an error in the compare, is not a FIXTEST_TAMPER row")
    return problems


def catalog_run(stdout):
    fake, out, doc = run_with(ok_scenario(stdout))
    try:
        return out, len(fake.claim_files())
    finally:
        fake.close()


def problems_catalog_compare():
    """#391 part 2: the one text of the catalog SELECT, the compare before the variants (a check of the check row) and the one after them (a
    FIXTEST_CATALOG row that voids the run), and the reasons of each."""
    problems = Problems()
    select = fix_test.CATALOG_SELECT
    block = "    FROM\n    (\n" + select + "\n    ) AS s;"
    if INSTALL_TEXT.count(block) != 2:
        problems.append("install.sql does not write the snapshot with the one SELECT of the step (fix_test.CATALOG_SELECT) as the derived table of its INSERT, once for the copy and once for the twin (#395)")
    if "UNION ALL" not in select or "sys.extended_properties" not in select or not select.isascii() or "$(" in select:
        problems.append("the catalog SELECT is not the whole SELECT, or is not ASCII text with no sqlcmd variable")
    batch = run_batch_of_ok_run()
    head, _, tail = batch.partition("INTO #fix_test_checks")
    if batch.count(select) != 2:
        problems.append(f"the batch holds the catalog SELECT {batch.count(select)} times, not once before the checks and once after the variants")
    if select not in head or head.count("INTO #fix_test_diff\n") != 1 or head.count("FROM master.dbo.fix_test_copy_catalog AS c") != 1:
        problems.append("the compare is not made before the check row, from the SELECT and the table of the snapshot")
    if "c.copy_name = DB_NAME()" not in head or "FROM sys.databases AS d\n          WHERE d.database_id = DB_ID()" not in head:
        problems.append("the snapshot is not read for DB_NAME() and the create_date of this database in sys.databases")
    if head.count("EXCEPT") != 2 or "SELECT TOP (5)" not in head or "N'gone'" not in head or "N'changed'" not in head or "N'added'" not in head:
        problems.append("the compare is not an EXCEPT in each direction that names up to 5 items as added, changed or gone")
    gate = fix_test.build_gate()
    for wanted in ("c.catalog_snapshot_present = 1", "c.catalog_differences = 0"):
        if wanted not in gate or wanted not in batch:
            problems.append(f"the gate does not stop on {wanted}")
    if batch.find("INTO #fix_test_diff\n") > batch.find("INTO #fix_test_checks") or batch.find("IF NOT EXISTS") < batch.find("INTO #fix_test_checks"):
        problems.append("the compare is not before the check row and the check row before the gate")
    harness = batch.find("EXECUTE dbo.sp_CompareQueryVariants")
    after = batch.find("FIXTEST_CATALOG")
    if not 0 < harness < batch.rfind("SELECT 'FIXTEST_TAMPER';") < after or batch.count("FIXTEST_CATALOG") != 2:
        problems.append("the compare after the variants is not after the harness and the FIXTEST_TAMPER compare, with a FIXTEST_CATALOG row for a difference and one for an error")
    elif batch.rfind("INTO #fix_test_diff_after\n") < batch.rfind("END CATCH;", 0, after) or "#fix_test_now_after" not in batch[harness:]:
        problems.append("the compare after the variants does not read the catalog and the snapshot again, into temp tables of its own")
    if batch.count("BEGIN CATCH\n    SELECT 'FIXTEST_CATALOG', N'error', ERROR_MESSAGE();") != 1:
        problems.append("an error in the compare after the variants is not a FIXTEST_CATALOG row with the word error")
    names = "columns dbo.Posts changed, object dbo.s_t added, row_count dbo.Posts changed"
    out, claims = catalog_run(GOOD_RUN + f"FIXTEST_CATALOG{S}3{S}{names}\r\n")
    want = [f"the catalog of the copy changed while the variants ran, so the run is void: it differs from its snapshot in 3 items: {names}. {RETRY}"]
    if (out["status"], out["continue"], out["reasons"], claims) != ("error", False, want, 1) or "variants" in out:
        problems.append(f"a FIXTEST_CATALOG row gave {out['status']} {out['continue']} {out['reasons']} and {claims} claims, not a void run with its claim kept")
    five = "a dbo.a added, b dbo.b added, c dbo.c added, d dbo.d added, e dbo.e added"
    out, claims = catalog_run(GOOD_RUN + f"FIXTEST_CATALOG{S}9{S}{five}\r\n")
    want = [f"the catalog of the copy changed while the variants ran, so the run is void: it differs from its snapshot in 9 items: {five} and 4 more. {RETRY}"]
    if (out["status"], out["reasons"]) != ("error", want):
        problems.append(f"a FIXTEST_CATALOG row of 9 differences gave {out['status']} {out['reasons']}")
    out, claims = catalog_run(GOOD_RUN + f"FIXTEST_CATALOG{S}1{S}module dbo.p changed\r\n")
    want = [f"the catalog of the copy changed while the variants ran, so the run is void: it differs from its snapshot in 1 item: module dbo.p changed. {RETRY}"]
    if (out["status"], out["reasons"]) != ("error", want):
        problems.append(f"a FIXTEST_CATALOG row of 1 difference gave {out['status']} {out['reasons']}")
    out, claims = catalog_run(GOOD_RUN + f"FIXTEST_CATALOG{S}error{S}Invalid object name 'master.dbo.fix_test_copy_catalog'.\r\n")
    want = [f"the compare of the catalog of the copy after the variants failed, so the run is void: Invalid object name 'master.dbo.fix_test_copy_catalog'. {RETRY}"]
    if (out["status"], out["continue"], out["reasons"], claims) != ("error", False, want, 1):
        problems.append(f"a FIXTEST_CATALOG row of an error gave {out['status']} {out['continue']} {out['reasons']} and {claims} claims")
    out, claims = catalog_run(f"FIXTEST_ERROR{S}4321{S}11{S}Some other error.\r\nFIXTEST_CATALOG{S}2{S}object dbo.s_t added, synonym dbo.s_t added\r\n")
    want = [f"the catalog of the copy changed while the variants ran, so the run is void: it differs from its snapshot in 2 items: object dbo.s_t added, synonym dbo.s_t added. {RETRY}"]
    if (out["status"], out["reasons"]) != ("error", want):
        problems.append(f"a harness error with a FIXTEST_CATALOG row gave {out['status']} {out['reasons']}, not the void of the catalog")
    return problems


def squeezed(text):
    return " ".join(text.split())


def problems_object_text():
    """e1 and e2 of field-2's second review of #42 (#63 L4, plants C3 to C8), and #384 (D3). The T-SQL runs only in the live cases, so these read what
    the batch holds about the objects with a changing right: the copy holds no procedure of the harness (it is in master), so no test leaves an
    object out and the EXECUTE test is the first right of the list, how the column test is tied to its object, and that the count and the names read
    every row of the temp table."""
    problems = Problems()
    batch = run_batch_of_ok_run()
    objects = batch.partition("INTO #fix_test_checks")[0]
    region = objects.partition("INTO #fix_test_objects")[2].partition(");\n\nSELECT\n")[0]
    execute_test = "AND\n(\n    HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'EXECUTE') = 1\n        OR HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'INSERT') = 1"
    column_test = ("FROM sys.columns AS c\n           WHERE c.object_id = o.object_id\n"
                   "           AND   HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'UPDATE', c.name, N'COLUMN') = 1")
    if not region:
        problems.append("e1: the objects with a changing right are not found into #fix_test_objects")
    if execute_test not in region:
        problems.append("e1: the EXECUTE test is not the first right of the test of the objects, with nothing before it")
    if "OBJECT_ID(" in region or "o.object_id <>" in region:
        problems.append("e1: the test of the objects leaves an object out by its id, and the harness is in master, not in the copy")
    if column_test not in objects:
        problems.append("e1: the column test is not every column of its own object and nothing else")
    for name, following, want in [
            ("objects_with_changing_rights", "objects_with_changing_rights_names", "( SELECT COUNT_BIG(*) FROM #fix_test_objects AS m )"),
            ("objects_with_changing_rights_names", "schemas_with_changing_rights",
             "STUFF ( ( SELECT TOP (5) N', ' + m.full_name FROM #fix_test_objects AS m ORDER BY m.full_name FOR XML PATH(N''), TYPE )"
             ".value(N'.[1]', N'nvarchar(max)'), 1, 2, N'' )")]:
        text = batch.partition(f"\n    {name} = ")[2].partition(f",\n    {following} = ")[0]
        if squeezed(text) != want:
            problems.append(f"e2: the check {name} reads {squeezed(text)!r}, not every row of the temp table as {want!r}")
    return problems


def problems_input_limits():
    """c3 (P10 to P13) and N3: a value at its limit gives no reason, and result_columns has a cap with an exact reason."""
    problems = Problems()
    action = make_action()
    payload = action["payload"]
    payload["runs"] = 20
    payload["variants"] = [{"variant_id": i, "variant_name": f"v{i}", "variant_sql": "SELECT 1;"} for i in range(1, 21)]
    payload["variants"][1]["variant_sql"] = "SELECT 1;" + " " * (100000 - len("SELECT 1;"))
    document = {"run_key": RUN_KEY, "request_id": "r", "payload_hash": "h", "approval_token": "t", "action": action}
    reasons = fix_test.check_input(document)[0]
    if reasons:
        problems.append(f"20 runs, 20 variants and a variant of exactly 100000 characters gave {reasons}")
    payload["result_columns"] = "c" * 4000
    reasons = fix_test.check_input(document)[0]
    if reasons:
        problems.append(f"a result_columns of exactly 4000 characters gave {reasons}")
    cut = make_action()
    cut["payload"]["result_columns"] = "c" * 4001
    fake = FakeSqlcmd([{}])
    try:
        out = fake.run(fake.document(cut))
        STATUSES.add(out["status"])
        want = ["action.payload.result_columns is 4001 characters, and the most that it takes is 4000"]
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls() or fake.claim_files():
            problems.append(f"a result_columns of 4001 characters gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and left {fake.claim_files()}")
    finally:
        fake.close()
    # #97 item 3: the cap is read on the text as it comes, padding included, because the batch carries all of it as hex
    padded = make_action()
    padded["payload"]["result_columns"] = "c" * 3000 + " " * 2000
    fake = FakeSqlcmd([{}])
    try:
        out = fake.run(fake.document(padded))
        STATUSES.add(out["status"])
        want = ["action.payload.result_columns is 5000 characters, and the most that it takes is 4000"]
        if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want) or fake.calls() or fake.claim_files():
            problems.append(f"a result_columns of 3000 characters and 2000 spaces gave {out['status']} {out['reasons']} after {len(fake.calls())} calls and left {fake.claim_files()}")
    finally:
        fake.close()
    return problems


# ---- the text of install.sql and of the restore of the harness (#93 N3, N4) ----
# The T-SQL of install.sql runs only in the live cases. These five read what it is made of, so that a rule that the live cases hold is also
# held when no live copy is at hand. Each has its plants in OFFLINE_INSTALL_PLANTS, which change the text that the case reads.

def problems_install_plants_match_the_text():
    """t1: the text of each INSTALL_PLANTS entry is in install.sql once. A plant that stopped matching would fail in the live run only."""
    problems = Problems()
    for description, old, new, case in INSTALL_PLANTS:
        if old is None:
            continue
        for part_old, _ in plant_parts(old, new):
            found = install_count(INSTALL_TEXT, part_old)
            if found != 1:
                problems.append(f"the text of the plant '{description}' is in install.sql {found} times, not once")
    return problems


# T-SQL reads a string, a name in brackets and a name in double quotes as one piece, so a -- or a /* inside one starts no comment (#184, field-2 finding 1)
SQL_TOKEN = re.compile(r"N?'(?:[^']|'')*'|\[(?:[^\]]|\]\])*\]|\"(?:[^\"]|\"\")*\"|--[^\n]*|/\*")


def without_comments(text):
    """The text with its block comments and its line comments taken out, so that a right or a SET line in a comment does not count. T-SQL reads from
    left to right: a `/*` inside a `--` comment starts no comment, and a `--` or a `/*` inside a string or a name in brackets or double quotes starts
    none either, so one pass keeps those pieces whole and takes out whichever comment starts first (#175, field-2 finding 1, and #184, field-2 finding
    1). T-SQL nests block comments: a `/*` inside one needs its own `*/`. A block comment with no end mark is a refused batch in T-SQL, so the text
    is left as it is and the checks see it."""
    out, i = [], 0
    while (found := SQL_TOKEN.search(text, i)) is not None:
        out.append(text[i:found.start()])
        i = found.end()
        if found.group() == "/*":
            depth = 1
            while depth and i < len(text):
                pair = text[i:i + 2]
                depth += (pair == "/*") - (pair == "*/")
                i += 2 if pair in ("/*", "*/") else 1
            if depth:
                return "".join(out) + text[found.start():]
        elif not found.group().startswith("--"):
            out.append(found.group())
    return "".join(out) + text[i:]


def hidden_check_where():
    """The whole WHERE text of the check of the hidden objects, as install.sql has it, built from the step's own list of rights."""
    rights = "".join(f"    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'{right}') = 1\n" for right in fix_test.CHANGING_RIGHTS)
    return ("WHERE NOT EXISTS\n(\n    SELECT\n        1/0\n    FROM sys.objects AS v\n    WHERE v.object_id = a.object_id\n)\nAND\n(\n"
            "    HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1\n"
            + rights
            + "    OR EXISTS\n       (\n           SELECT\n               1/0\n           FROM #columns AS c\n           WHERE c.object_id = a.object_id\n"
              "           AND   HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE', c.column_name, N'COLUMN') = 1\n       )\n);\n")


def problems_install_hidden_check_rights():
    """t2: with the comments taken out, the whole WHERE text of the check of the hidden objects is there once between
    EXECUTE AS USER and REVERT: EXECUTE, each right of fix_test.CHANGING_RIGHTS on the whole object, and the column
    test for UPDATE, and nothing else in it. Both INSERTs that fill #objects and #columns come before EXECUTE AS USER, so that the
    list is made as the login that runs the script. Built from the step's own list of rights."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    start = text.find("EXECUTE AS USER = N'fix_test';")
    end = text.find("REVERT;", start)
    if start < 0 or end < 0:
        problems.append("install.sql has no EXECUTE AS USER = N'fix_test'; followed by REVERT; outside its comments")
        return problems
    block = text[start:end]
    if block.count(hidden_check_where()) != 1:
        problems.append("between EXECUTE AS USER and REVERT, install.sql does not have the whole WHERE text of the check of the hidden objects once")
    for table in ("#objects", "#columns"):
        position = text.find(f"INSERT\n    {table}\n")
        if not 0 <= position < start:
            problems.append(f"install.sql does not fill {table} before EXECUTE AS USER")
        elif not text.startswith("WITH\n    (TABLOCK)\n", position + len(f"INSERT\n    {table}\n")):
            problems.append(f"the INSERT into {table} has no WITH (TABLOCK)")
    return problems


def problems_install_twin():
    """#395: the twin. The batches of install.sql that make it come after the snapshot of the copy and before the last batch. The check of the marker
    (error 50016) is in a batch before the first RESTORE, and the RESTORE is WITH REPLACE only after it. The keys of the permutation are made with
    CRYPT_GEN_RANDOM into #ctl_keys only, are never passed to sp_executesql or put in a statement with a RECOMPILE hint, and #ctl_keys is dropped in the
    batch before the last one."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    batches = [batch.strip() for batch in re.split(r"(?im)^GO[ \t\r]*$", text) if batch.strip()]
    snapshot = [i for i, batch in enumerate(batches) if "@retake integer" in batch]
    stranger = [i for i, batch in enumerate(batches) if "THROW 50016," in batch]
    restore = [i for i, batch in enumerate(batches) if re.search(r"(?i)\bRESTORE\s+DATABASE\b", batch)]
    keys = [i for i, batch in enumerate(batches) if "CRYPT_GEN_RANDOM" in batch and "#ctl_keys" in batch]
    drop = [i for i, batch in enumerate(batches) if "DROP TABLE #ctl_keys;" in batch]
    if len(snapshot) != 1 or len(stranger) != 1 or len(restore) != 1 or len(keys) != 1 or len(drop) != 1:
        problems.append(f"install.sql does not hold one snapshot batch, one refusal 50016, one RESTORE DATABASE, one batch that makes the keys and one DROP TABLE #ctl_keys: {[len(x) for x in (snapshot, stranger, restore, keys, drop)]}")
        return problems
    if not snapshot[0] < stranger[0] <= restore[0] < keys[0] < drop[0] < len(batches) - 1:
        problems.append("the batches of the twin are not, after the snapshot of the copy and before the last batch, the refusal 50016, the RESTORE, the keys and then the drop of #ctl_keys")
    refusal = batches[stranger[0]]
    if "fix_test_control_twin" not in refusal or "sys.extended_properties" not in refusal or "THROW 50016," not in refusal:
        problems.append("the refusal 50016 does not read the extended property fix_test_control_twin of the database before the RESTORE")
    if not re.search(r"(?i)RESTORE\s+DATABASE[^;]*WITH\s+REPLACE|N'\s*RESTORE\s+DATABASE", batches[restore[0]]) or "WITH REPLACE" not in batches[restore[0]]:
        problems.append("the RESTORE of the twin is not WITH REPLACE, which only the batch after the refusal 50016 may do")
    region = "\n".join(batches[stranger[0]:drop[0] + 1])
    if re.search(r"(?i)\bRECOMPILE\b", region):
        problems.append("a statement of the twin has a RECOMPILE hint, which would keep the keys out of the plan cache only by the hint (the keys are read at run time)")
    if re.search(r"@k[123]\b|@key", region):
        problems.append("a key of the twin is in a variable or a parameter, as @k1, @k2, @k3 or @key, and the keys are only in #ctl_keys")
    for number, batch in enumerate(batches[stranger[0]:drop[0] + 1]):
        for call in re.finditer(r"(?is)sp_executesql\s+@\w+\s*,\s*N'([^']*)'", batch):
            if re.search(r"(?i)\bk[123]\b|key", call.group(1)):
                problems.append("a call of sp_executesql in the twin names a key in its parameter list: " + call.group(1)[:60])
    if not re.search(r"(?i)\bINSERT\s+#ctl_keys\b", batches[keys[0]]):
        problems.append("the keys of the twin are not inserted into #ctl_keys")
    if len(re.findall(r"CRYPT_GEN_RANDOM", region)) != len(re.findall(r"CRYPT_GEN_RANDOM", batches[keys[0]])) or len(re.findall(r"CRYPT_GEN_RANDOM", region)) != 3:
        problems.append("the three keys of a group are not made by three CRYPT_GEN_RANDOM that are inserted into #ctl_keys, and nowhere else")
    return problems


def problems_install_twin_reads_a_table_once():
    """#398: the largest value and the range of days of the columns are read in one statement for each table, in one scan of it. The lists of the statement are made
    with STUFF over FOR XML PATH, TYPE and .value (no STRING_AGG ... WITHIN GROUP, which does not compile at compatibility level 100), in a batch with QUOTED_IDENTIFIER ON.
    With the comments taken out, the stage holds one temp table #ctl_range, made before the loop, and one EXECUTE of sp_executesql with no parameters. The statement is made for the columns of one table (a filter
    on the object id of the column that the walk reached, and never on the column alone), with a MAX of CONVERT(bigint ...) for the integer columns, a MIN and a MAX of
    CONVERT(date ...) for the date columns, and a CROSS APPLY (VALUES ...) that makes one row for each column. No column is read into a variable, as @mx, @lo or @hi."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    start = text.find("CREATE TABLE\n        #ctl_range\n")
    end = text.find("DROP TABLE #ctl_range;", start)
    if text.count("#ctl_range\n    (") != 1 or start < 0 or end < 0:
        problems.append("install.sql does not make #ctl_range once before the loop and drop it after the update of #ctl_cols")
        return problems
    stage = text[start:end]
    if re.search(r"@(mx|lo|hi)\b|\bOUTPUT\b", stage):
        problems.append("the stage of the ranges reads a column into a variable (@mx, @lo, @hi or an OUTPUT parameter), which is one scan of the table for each column")
    if len(re.findall(r"(?i)sp_executesql", stage)) != 1 or not re.search(r"EXECUTE \[\$\(control_db\)\]\.sys\.sp_executesql\s+@sql;", stage):
        problems.append("the stage of the ranges does not run one statement with EXECUTE [$(control_db)].sys.sp_executesql @sql; and no parameters")
    if "WHERE c.object_id =\n              (\n                  SELECT\n                      x.object_id\n                  FROM #ctl_cols AS x\n                  WHERE x.col_id = @id\n              )" not in stage or re.search(r"WHERE c\.col_id = @id\b", stage):
        problems.append("the statement of the ranges is not made for the columns of one table (c.object_id of the column that the walk reached), but for one column")
    for part in ("MAX(CONVERT(bigint, t.", "MIN(CONVERT(date, t.", "MAX(CONVERT(date, t.", "CROSS APPLY (VALUES "):
        if stage.count(part) != 1:
            problems.append(f"the statement of the ranges does not hold {part} once: {stage.count(part)}")
    if re.search(r"(?i)\bWITHIN\s+GROUP\b|STRING_AGG", stage):
        problems.append("the statement of the ranges uses STRING_AGG or WITHIN GROUP, which do not compile at compatibility level 100")
    if len(re.findall(r"FOR XML PATH\(N''\), TYPE", stage)) != 2 or len(re.findall(r"\.value\(N'\./text\(\)\[1\]', N'nvarchar\(max\)'\)", stage)) != 2 or len(re.findall(r"\bSTUFF\b", stage)) != 2:
        problems.append("the statement of the ranges does not join the aggregates and the rows of the columns of a table with two STUFF over FOR XML PATH(N''), TYPE and .value")
    batch_start = text.rfind("\nGO\n", 0, start) + 1
    if "SET QUOTED_IDENTIFIER ON;" not in text[batch_start:start]:
        problems.append("the batch of the ranges does not set QUOTED_IDENTIFIER ON, which .value on the FOR XML result needs and the session of sqlcmd does not have")
    return problems


def problems_install_truncates_by_the_catalog():
    """#398: install.sql removes the rows of an identity table of the twin with TRUNCATE TABLE only behind a decision of the catalog of the twin, read before the statement and
    never by catching an error. With the comments taken out, the one TRUNCATE of a target is the THEN of a CASE on @truncate (the other branch is DELETE FROM), the decision reads
    the rows of the table, the foreign keys, the schema-bound references and each kind of table that TRUNCATE refuses (the columns that an older version lacks through COL_LENGTH),
    the statements run through the twin's sp_executesql, the identity is read before the statement and reseeded with DBCC CHECKIDENT after the insert, and the stage line names the path."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    if len(re.findall(r"(?i)\bTRUNCATE\s+TABLE\b(?!\s+#)", text)) != 1 or "CASE WHEN @truncate = 1 THEN N'TRUNCATE TABLE ' ELSE N'DELETE FROM ' END + @target" not in text:
        problems.append("install.sql does not hold exactly one TRUNCATE TABLE of a target, as the THEN of a CASE on @truncate with DELETE FROM in the other branch")
    for part in ("EXISTS (SELECT 1 FROM ' + @target", "sys.foreign_keys AS f WHERE f.referenced_object_id = @objid", "sys.sql_expression_dependencies AS d WHERE d.referenced_id = @objid AND d.is_schema_bound_reference = 1",
                 "AND d.referencing_id <> @objid AND NOT EXISTS (SELECT 1/0 FROM sys.objects AS o WHERE o.object_id = d.referencing_id AND o.parent_object_id = @objid)",
                 "COL_LENGTH(N'sys.tables', v.col) IS NOT NULL", "t.is_replicated = 1", "t.is_merge_published = 1", "t.is_tracked_by_cdc = 1", "t.temporal_type <> 0", "t.ledger_type <> 0",
                 "t.is_memory_optimized = 1", "t.is_filetable = 1", "t.is_external = 1", "t.is_node = 1", "t.is_edge = 1", "i.last_value", "i.increment_value", "DBCC CHECKIDENT", "RESEED",
                 "table ' + @target + CASE WHEN @truncate = 1 THEN N' truncate' ELSE N' delete' END",
                 "+ N' OPTION (MAXDOP 1);'", "table ' + @target + N' update ("):
        if part not in text:
            problems.append(f"install.sql does not hold {part!r} in the decision, the reseed or the stage line of the removal of the rows")
    if text.find("@truncate = CASE WHEN EXISTS") > text.find("CASE WHEN @truncate = 1 THEN N'TRUNCATE TABLE '") or text.find("@truncate = CASE WHEN EXISTS") < 0:
        problems.append("install.sql does not decide @truncate from the catalog before the TRUNCATE")
    if text.find("CASE WHEN @truncate = 1 THEN N'TRUNCATE TABLE '") > text.find("RESEED"):
        problems.append("install.sql reseeds the identity before the statement that removes the rows")
    if re.search(r"(?i)\bBEGIN\s+CATCH\b[^;]*TRUNCATE", text):
        problems.append("install.sql decides on TRUNCATE in a CATCH, which an error dooms")
    return problems


def problems_install_reads_generated_always_in_dynamic_sql():
    """#407: sys.columns.generated_always_type is new in SQL Server 2016, so the batch compiles on an older version only if it names the column inside a string, in dynamic SQL
    that runs behind COL_LENGTH of the same column. With the comments taken out and every string literal cut out, the name is nowhere in the text; it is in exactly one string
    (the statement), that string is the statement of a call of the twin's sp_executesql, and a COL_LENGTH of the column on sys.columns guards the call."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    literals = re.findall(r"N?'(?:[^']|'')*'", text)
    rest = re.sub(r"N?'(?:[^']|'')*'", "''", text)
    if "generated_always_type" in rest.lower():
        problems.append("install.sql names generated_always_type outside a string, so the batch does not compile on a version before SQL Server 2016")
    holding = [s for s in literals if "generated_always_type" in s.lower()]
    if len(holding) != 2:
        problems.append(f"install.sql holds generated_always_type in {len(holding)} strings, not the two of the COL_LENGTH test and the dynamic statement")
    guard = re.search(r"IF COL_LENGTH\(N'\[\$\(control_db\)\]\.sys\.columns', N'generated_always_type'\) IS NOT NULL\s+BEGIN(.*?)\n    END;", text, re.S)
    if guard is None:
        problems.append("install.sql does not run the statement on generated_always_type behind IF COL_LENGTH(N'[$(control_db)].sys.columns', N'generated_always_type') IS NOT NULL")
    elif not re.search(r"EXECUTE \[\$\(control_db\)\]\.sys\.sp_executesql\s+@ga,", guard.group(1)) or "y.generated_always_type <> 0" not in guard.group(1):
        problems.append("install.sql does not run the statement on generated_always_type through sp_executesql of the twin inside the COL_LENGTH test")
    return problems


def problems_install_twin_overflow():
    """#398: the round function of the permutation never overflows a bigint. The facts that its bound needs are read from install.sql: a column with a range of 2^40
    or wider is left out (so h is at most 20 and a half is below 2^20), and a key is drawn below 2^31. The three rounds of the statement are then evaluated in
    Python at the worst case (the largest half and the largest key, and a few others), with every intermediate value checked against 2^63 - 1, and each result
    must be in range."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    if "g.span >= 1099511627776" not in text or "WHEN MIN(c.kind) = 'I'" not in text:
        problems.append("install.sql does not leave out a group with a range of 2^40 or wider (g.span >= 1099511627776), so a half is not below 2^20")
    if len(re.findall(r"\(CONVERT\(integer, CRYPT_GEN_RANDOM\(4\)\) & 2147483647\) \| 1073741824", text)) != 3:
        problems.append("the three keys of a group are not drawn as (CRYPT_GEN_RANDOM(4) as an integer & 2147483647) | 1073741824, so a key is not below 2^31")
    if "POWER(CONVERT(bigint, 2), 2 * g.h) <= g.span" not in text:
        problems.append("h is not the smallest value with 2^(2h) above the span of the group")
    rounds = re.findall(r"r = (x\d)\.l \^ \((.*?) & ' \+ @mask", text)
    if len(rounds) != 3:
        problems.append(f"install.sql does not hold three rounds of the permutation of the form r = x.l ^ (<expression> & ' + @mask: {len(rounds)}")
        return problems
    limit, half_limit, key_limit = 2 ** 63 - 1, 2 ** 20, 2 ** 31
    mask = half_limit - 1

    def evaluate(node, values):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return values[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in (ast.BitXor, ast.Mult, ast.Mod):
            left, right = evaluate(node.left, values), evaluate(node.right, values)
            result = left ^ right if isinstance(node.op, ast.BitXor) else left * right if isinstance(node.op, ast.Mult) else left % right
            if not -limit - 1 <= result <= limit:
                raise OverflowError(f"{left} {type(node.op).__name__} {right} = {result}")
            return result
        raise ValueError("an operator or a name that the check does not read: " + ast.dump(node)[:60])

    for half, expression in rounds:
        python = re.sub(r"CONVERT\(bigint, (\d+)\)", r"\1", expression)
        python = re.sub(rf"{half}\.r", "r", python)
        python = re.sub(r"k\.k\d", "k", python)
        try:
            tree = ast.parse(python, mode="eval").body
            for r, k in ((half_limit - 1, key_limit - 1), (half_limit - 1, 1073741824), (0, key_limit - 1), (524287, 1999999999), (1, 1073741824)):
                result = evaluate(tree, {"r": r, "k": k}) & mask
                if not 0 <= result < half_limit:
                    problems.append(f"the round of {half} gives {result} for r = {r} and k = {k}, which is not in 0 to 2^20 - 1")
        except (OverflowError, ValueError, SyntaxError) as error:
            problems.append(f"the round of {half} overflows a bigint, or cannot be read, at the largest half and the largest key: {error}")
    return problems


LEVEL_110_FORMS = re.compile(r"(?i)\bWITHIN\s+GROUP\b|\b(STRING_SPLIT|OPENJSON|GENERATE_SERIES|APPROX_\w+|DATE_BUCKET|DATETRUNC|JSON_OBJECT|GREATEST|LEAST)\s*\(")


MESSAGE_THROW = re.compile(r"THROW (\d+), @message, 1;")
DOUBLED_PERCENT = re.compile(r"\) COLLATE Latin1_General_100_BIN2,\n +N'%',\n +N'%%'\n +\);\n\n +$")


def problems_install_doubles_each_percent():
    """#423: THROW reads a % in its text as a format mark, and one in a name blanks the whole message. So each THROW of install.sql that gives @message comes
    right after the REPLACE that doubles each % of the whole message. The message of 50008 holds no name."""
    problems = Problems()
    install = INSTALL_TEXT.replace("\r\n", "\n")
    thrown = [m for m in MESSAGE_THROW.finditer(install) if m.group(1) != "50008"]
    if len(thrown) != 9:
        problems.append(f"install.sql has {len(thrown)} THROW statements with a name in @message, and 9 are expected")
    for m in thrown:
        if not DOUBLED_PERCENT.search(install[:m.start()]):
            problems.append(f"the message of error {m.group(1)} does not double each %, so a % in a name blanks it")
    return problems


def problems_no_level_110_forms():
    """Issue 399: install.sql and the batch of the step build their ordered string lists with FOR XML PATH and hold no WITHIN GROUP (SQL Server compiles it
    only at compatibility level 110 or higher in the current database, which is the copy or the twin, and a copy of StackOverflow2013 attaches at 100), and
    none of the other forms that need a level above 100 (STRING_SPLIT, OPENJSON, GENERATE_SERIES, APPROX_*, DATE_BUCKET, DATETRUNC, JSON_OBJECT, GREATEST,
    LEAST), outside the comments of install.sql."""
    problems = Problems()
    install = without_comments(INSTALL_TEXT)
    for name, text in (("install.sql", install), ("the catalog SELECT of the step", fix_test.CATALOG_SELECT), ("the batch of the step", run_batch_of_ok_run())):
        found = LEVEL_110_FORMS.search(text)
        if found:
            problems.append(f"{name} holds {found.group(0)}, which does not compile in a database below compatibility level 110")
    if install.count("FOR XML PATH(N'')") + install.count("FOR XML PATH(N'''')") < 11:
        problems.append("install.sql holds fewer than eleven ordered string lists built with FOR XML PATH, so one of the eleven is built another way")
    return problems


def problems_install_stops_at_an_error():
    """t4 (#137 item 5, field-1 finding 5 of PR 130): install.sql holds the line :on error exit outside its comments, before its first GO. That
    line is what stops the script at a THROW when it runs without -b, and the GRANT of the last batch is last only if the script stops. The
    live cases run with -b, so they would not see it missing."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    stop = re.search(r"(?im)^:on error exit[ \t\r]*$", text)
    first_go = re.search(r"(?im)^GO[ \t\r]*$", text)
    if stop is None:
        problems.append("install.sql has no line :on error exit outside its comments, so without -b a THROW does not stop it and the GRANT of the last batch is not last")
    elif first_go is None or first_go.start() < stop.start():
        problems.append("the line :on error exit of install.sql is not before its first GO, so a THROW in the first batch does not stop it")
    # #137 item 4 (field-2, finding 4: plants L03 and L04): with its comments taken out, install.sql has one GRANT EXECUTE, with no grant option (an approved
    # variant runs as fix_test and could grant the harness on), and it is the last batch: the plain GRANT to fix_test, then GO
    # #154 item 3 (field-1, plants 11 and 20 of PR 147): the short form GRANT EXEC is found in either spelling, by the list of grants at the end of this case
    if re.search(r"(?i)\bGRANT\s+OPTION\b", text):
        problems.append("install.sql has a GRANT OPTION outside its comments, so fix_test could grant EXECUTE on the harness to another user")
    batches = [batch.strip() for batch in re.split(r"(?im)^GO[ \t\r]*$", text) if batch.strip()]
    if not batches or batches[-1] != "EXECUTE [master].sys.sp_executesql\n    N'GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';":
        problems.append("the last batch of install.sql is not GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test]; run in master")
    if not re.search(r"(?im)^GO[ \t\r]*\s*\Z", text):
        problems.append("install.sql does not end with a GO after its last GRANT")
    # #154 item 2 (field-1, plant 19 of PR 147): sqlcmd takes the last :on error setting, so a later :on error ignore undoes the one :on error exit
    for line in re.findall(r"(?im)^[ \t]*:on[ \t]+error\b[^\r\n]*", text):
        if re.sub(r"\s+", " ", line.strip().lower()) != ":on error exit":
            problems.append(f"install.sql has the sqlcmd line '{line.strip()}' outside its comments, besides the one :on error exit, and sqlcmd takes the last setting")
    # #157 finding 2 of field-2 (plants M4, M5 and M6 of PR 147): whole statements, not lines and counts. The batch that makes the user is compared whole,
    # so the DENY runs for a new user and an old one alike and is the last statement of that batch, before the batch that adds the role. A stop at the
    # 50007 refusal then leaves the new user denied. The grants are exactly VIEW DEFINITION and then EXECUTE (a GRANT ALL on a procedure gives EXECUTE, and
    # a GRANT in dynamic SQL is found too), and a REVOKE could lift the DENY, so it is refused.
    # #384 (D2, D4): fix_test has a user in the copy and one in master. Each user batch is the IF of CREATE USER or ALTER USER and then its DENY: in the
    # copy a database-level DENY EXECUTE (the guarantee against a local object of the name of the procedure), in master the DENY of EXECUTE and ALTER on
    # the procedure with the grant of VIEW DEFINITION, run through the sp_executesql of master.
    user_if = "IF USER_ID(N'fix_test') IS NULL BEGIN CREATE USER [fix_test] FOR LOGIN [fix_test]; END; ELSE BEGIN ALTER USER [fix_test] WITH LOGIN = [fix_test]; END; "
    user_batches = [user_if + "DENY EXECUTE TO [fix_test] CASCADE;",
                    "EXECUTE [master].sys.sp_executesql N' " + user_if.replace("N'fix_test'", "N''fix_test''")
                    + "DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE; GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test]; "
                      "DENY ALTER ON dbo.sp_CompareQueryVariants TO [fix_test]; ';"]
    grants = [" ".join(m.group(0).split()) for m in re.finditer(r"(?i)\bGRANT\b[^;']*", text)]
    # #391: VIEW DEFINITION on the copy (the compare with the snapshot needs the whole catalog), then in master VIEW DEFINITION on the procedure, SELECT on the
    # snapshot table and, last, EXECUTE
    if grants != ["GRANT VIEW DEFINITION TO [fix_test]", "GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test]",
                  "GRANT SELECT ON dbo.fix_test_copy_catalog TO [fix_test]", "GRANT VIEW DEFINITION TO fix_test",
                  "GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test]"]:
        problems.append(f"install.sql grants something other than VIEW DEFINITION on the copy, VIEW DEFINITION on the procedure, SELECT on the snapshot table and then EXECUTE on "
                        f"dbo.sp_CompareQueryVariants to [fix_test]: {grants}")
    if [" ".join(batch.split()) for batch in batches if "CREATE USER [fix_test]" in batch] != user_batches:
        problems.append("the batches that make the users of install.sql are not, in the copy, the IF of CREATE USER or ALTER USER and then DENY EXECUTE TO [fix_test] CASCADE;, and "
                        "in master the same IF and then DENY EXECUTE and DENY ALTER ON dbo.sp_CompareQueryVariants and the GRANT of VIEW DEFINITION")
    if re.search(r"(?i)\bREVOKE\b", text):
        problems.append("install.sql has a REVOKE outside its comments, which can lift the DENY before the last batch")
    return problems


def problems_install_master_rights():
    """t6 (#384 D2, D4): what install.sql does for the procedure in master, read from its text with the comments taken out. The refusal 50010 of a copy
    that holds an object named dbo.sp_CompareQueryVariants comes before the first login statement. Each login that maps to the agents' principal gets a
    DENY of ALTER, CONTROL and TAKE OWNERSHIP on the procedure, and one batch proves it as that login (EXECUTE AS LOGIN, HAS_PERMS_BY_NAME with an
    answer of NULL counted as 1) and stops with error 50011 on any right, after the DENY batch and before the last batch. It also reads CREATE SYNONYM in the
    copy, which a DENY of it to the agents' principal (one batch, before the login statement and every GRANT) lowers to 0 (#384 round 3, F8)."""
    problems = Problems()
    text = without_comments(INSTALL_TEXT)
    batches = [batch for batch in re.split(r"(?im)^GO[ \t\r]*$", text) if batch.strip()]
    refusal = "IF OBJECT_ID(N'[$(copy_db)].dbo.sp_CompareQueryVariants') IS NOT NULL\nBEGIN\n    THROW 50010,"
    at, login = text.find(refusal), text.find("CREATE LOGIN")
    if at < 0:
        problems.append("install.sql has no refusal 50010 of a copy that holds an object named dbo.sp_CompareQueryVariants")
    elif 0 <= login < at:
        problems.append("the refusal 50010 of install.sql comes after its login statement")
    for right in ("ALTER", "CONTROL", "TAKE OWNERSHIP"):
        if f"N'DENY {right} ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'" not in text:
            problems.append(f"install.sql does not DENY {right} ON dbo.sp_CompareQueryVariants to the user in master of each login of the agents")
    # #384 round 3 (F8): CREATE SYNONYM is denied to the agents' principal in the copy, in a batch of its own that comes before the login statement and
    # before every GRANT, so that a stop later leaves it in place. The principal is quoted with QUOTENAME and the DENY runs in the copy.
    synonym_deny = [batch for batch in batches if "DENY CREATE SYNONYM TO" in batch]
    if len(synonym_deny) != 1:
        problems.append(f"install.sql has {len(synonym_deny)} batches with a DENY CREATE SYNONYM TO, and one is expected")
    elif " ".join(synonym_deny[0].split()) != ("DECLARE @deny_synonym nvarchar(max) = N'DENY CREATE SYNONYM TO ' + QUOTENAME(N'$(agents_principal)') + N';'; "
                                               "EXECUTE [$(copy_db)].sys.sp_executesql @deny_synonym; "
                                               "DECLARE @deny_schema nvarchar(max) = N'DENY CREATE SCHEMA TO ' + QUOTENAME(N'$(agents_principal)') + N';'; "
                                               "EXECUTE [$(copy_db)].sys.sp_executesql @deny_schema; "
                                               "DECLARE @deny_trigger nvarchar(max) = N'DENY ALTER ANY DATABASE DDL TRIGGER TO ' + QUOTENAME(N'$(agents_principal)') + N';'; "
                                               "EXECUTE [$(copy_db)].sys.sp_executesql @deny_trigger;"):
        problems.append("the batch with the DENY of CREATE SYNONYM is not the DENY to QUOTENAME(agents_principal) run through sys.sp_executesql of the copy, with the DENY of CREATE SCHEMA and of "
                        "ALTER ANY DATABASE DDL TRIGGER (#391) after it")
    else:
        at_deny, first_grant = text.find("DENY CREATE SYNONYM TO"), re.search(r"(?i)\bGRANT\b", text)
        if not 0 <= at_deny < login or first_grant is None or at_deny > first_grant.start():
            problems.append("the DENY of CREATE SYNONYM of install.sql does not come before the login statement and before every GRANT")
    proof = [i for i, batch in enumerate(batches) if "THROW 50011" in batch]
    deny = [i for i, batch in enumerate(batches) if "DENY TAKE OWNERSHIP ON" in batch]
    if len(proof) != 1 or len(deny) != 1:
        problems.append(f"install.sql has {len(proof)} batches with a THROW 50011 and {len(deny)} with the DENY of the agents' users, and one of each is expected")
        return problems
    batch = batches[proof[0]]
    if not deny[0] < proof[0] < len(batches) - 1:
        problems.append("the proof of install.sql is not after the DENY of the agents' users and before its last batch")
    start, revert, throw = batch.find("EXECUTE AS LOGIN = @login;"), batch.find("REVERT;"), batch.find("THROW 50011")
    if not 0 <= start < revert < throw:
        problems.append("the proof of install.sql does not run EXECUTE AS LOGIN = @login; and REVERT; before its THROW 50011")
    for variable, right in (("@alter", "ALTER"), ("@control", "CONTROL"), ("@take", "TAKE OWNERSHIP")):
        if f"{variable} = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'{right}'), 1)" not in batch:
            problems.append(f"the proof of install.sql does not read {right} with ISNULL(HAS_PERMS_BY_NAME(...), 1) on master.dbo.sp_CompareQueryVariants")
    if "@master_control = ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'CONTROL'), 1)" not in batch:
        problems.append("the proof of install.sql does not read CONTROL on master with ISNULL(HAS_PERMS_BY_NAME(...), 1): a DENY on the procedure lowers the three rights on it for a member of db_owner")
    if "@synonym = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SYNONYM'), 1)" not in batch:
        problems.append("the proof of install.sql does not read CREATE SYNONYM in the copy with ISNULL(HAS_PERMS_BY_NAME(NULL, ...), 1): the batches since the USE of the copy run in it")
    if "@schema = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SCHEMA'), 1)" not in batch:
        problems.append("the proof of install.sql does not read CREATE SCHEMA in the copy with ISNULL(HAS_PERMS_BY_NAME(NULL, ...), 1) (#391)")
    if "@trigger = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'ALTER ANY DATABASE DDL TRIGGER'), 1)" not in batch:
        problems.append("the proof of install.sql does not read ALTER ANY DATABASE DDL TRIGGER in the copy with ISNULL(HAS_PERMS_BY_NAME(NULL, ...), 1) (#391)")
    owners = [i for i, other in enumerate(batches) if "THROW 50013" in other]
    if len(owners) != 1:
        problems.append(f"install.sql has {len(owners)} batches with a THROW 50013, and one is expected (the proof that no schema or object is owned by the agents' principal, #391)")
    else:
        other = batches[owners[0]]
        if not proof[0] < owners[0] < len(batches) - 1:
            problems.append("the proof of the owners of install.sql (THROW 50013) is not after the proof of the agents' logins and before its last batch")
        for part in ("FROM [$(copy_db)].sys.schemas AS s", "o.principal_id = s.principal_id", "FROM [$(copy_db)].sys.objects AS ob", "WHERE ob.principal_id IS NOT NULL",
                     "r.is_fixed_role = 0", "IF @schemas IS NOT NULL OR @objects IS NOT NULL"):
            if part not in " ".join(other.split()):
                problems.append(f"the proof of the owners of install.sql does not hold '{part}'")
    if "IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0\n    BEGIN\n        SELECT\n            @message" not in batch:
        problems.append("the THROW 50011 of the proof is not under IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0")
    # #391 round 2: the database DDL trigger that refuses every ALTER TABLE ... SWITCH. Its text is kept once, in the batch of the proof of the strays (see below),
    # which stores it in #fix_test_no_switch; the batch that makes the trigger reads it from there and runs it in the copy, as the admin, after the proofs and before the
    # batch of the snapshot, which holds it. The text is pinned: a trigger that never fires (another word, no EXECUTE, a THROW that does not stop) leaves the twin of a
    # table of dbo open to a rewrite by DDL that is switched back with the same hobt_id and row count.
    stray = [i for i, other in enumerate(batches) if "THROW 50015" in other]
    makers = [i for i, other in enumerate(batches) if "EXECUTE [$(copy_db)].sys.sp_executesql @no_switch;" in other]
    snapshot = [i for i, other in enumerate(batches) if "@retake integer" in other]
    holders = [i for i, other in enumerate(batches) if "THROW 50014" in other]
    if len(makers) != 1 or len(snapshot) != 1 or len(holders) != 1:
        problems.append(f"install.sql has {len(makers)} batches that makes the trigger fix_test_no_switch (it runs @no_switch in the copy), {len(snapshot)} that take the snapshot and {len(holders)} that hold "
                        "the text of the trigger (THROW 50014), and one of each is expected (#391)")
    else:
        keeper = " ".join(batches[holders[0]].split())
        literal = re.search(r"@no_switch nvarchar\(max\) = N'((?:[^']|'')*)'", batches[holders[0]])
        if literal is None or " ".join(literal.group(1).split()) != NO_SWITCH_TEXT:
            problems.append("the text of the trigger fix_test_no_switch of install.sql is not the pinned text (CREATE TRIGGER ... ON DATABASE FOR ALTER_TABLE that stops with THROW 50014 "
                            "when the command text holds the word switch in any letter case, #391)")
        if "INSERT INTO #fix_test_no_switch ( definition ) VALUES ( @no_switch );" not in keeper:
            problems.append("the batch of the proof of the strays of install.sql does not store the text of the trigger in #fix_test_no_switch, so the batch that makes the trigger would not run it")
        if " ".join(batches[makers[0]].split()) != ("DECLARE @no_switch nvarchar(max); SELECT @no_switch = n.definition FROM #fix_test_no_switch AS n; IF NOT EXISTS ( SELECT 1/0 FROM [$(copy_db)].sys.triggers AS tr "
                                                    "WHERE tr.parent_class = 0 AND tr.name = N'fix_test_no_switch' ) BEGIN EXECUTE [$(copy_db)].sys.sp_executesql @no_switch; END; ELSE BEGIN "
                                                    "EXECUTE [$(copy_db)].sys.sp_executesql N'ENABLE TRIGGER fix_test_no_switch ON DATABASE;'; END;"):
            problems.append("the batch that makes the trigger fix_test_no_switch of install.sql does not read the text from #fix_test_no_switch and run it with sys.sp_executesql of the copy")
        elif not owners or not owners[0] < makers[0] < snapshot[0] < len(batches) - 1:
            problems.append("the batch that makes the trigger fix_test_no_switch of install.sql is not after the proof of the owners and before the batch of the snapshot")
    # #391 round 2 (owner's High at 06b2ab1d): a database DDL trigger that is in the copy before install.sql runs fires on the install's own DENY, GRANT and CREATE
    # TRIGGER as the admin. The batch of the proof of the strays comes before the first batch that runs a statement in the copy (a sys.sp_executesql of the copy, a USE of the
    # copy), reads sys.triggers where parent_class = 0 and compares the SHA-256 of the definition with the one of the text that it keeps, and stops with error 50015.
    if len(stray) != 1:
        problems.append(f"install.sql has {len(stray)} batches with a THROW 50015, and one is expected (the proof that the copy holds no database DDL trigger but fix_test_no_switch with the text of this script, #391)")
    else:
        if holders != stray:
            problems.append("the text of the trigger fix_test_no_switch (THROW 50014) is not in the batch of the proof of the strays of install.sql")
        first_in_copy = next((i for i, other in enumerate(batches) if re.search(r"(?i)\[\$\(copy_db\)\]\.sys\.sp_executesql|\bUSE\s+\[\$\(copy_db\)\]", other)), None)
        if first_in_copy is None or not stray[0] < first_in_copy:
            problems.append("the proof of the strays of install.sql (THROW 50015) is not before its first batch that runs a statement in the copy (sys.sp_executesql of the copy, USE of the copy)")
        batch = " ".join(batches[stray[0]].split())
        for part in ("FROM [$(copy_db)].sys.triggers AS tr", "WHERE tr.parent_class = 0", "ISNULL(HASHBYTES('SHA2_256', sm.definition), 0x00) <> HASHBYTES('SHA2_256', @no_switch)",
                     "tr.name COLLATE Latin1_General_100_BIN2 <> N'fix_test_no_switch'", "IF @found IS NOT NULL", "THROW 50015, @message, 1;"):
            if part not in batch:
                problems.append(f"the proof of the strays of install.sql does not hold '{part}'")
        if re.search(r"(?i)\b(?:DENY|GRANT|REVOKE|ALTER|DROP)\b", re.sub(r"N?'(?:[^']|'')*'", "''", batches[stray[0]])):
            problems.append("the proof of the strays of install.sql holds a statement that changes something")
    return problems




NO_SWITCH_TEXT = "CREATE TRIGGER fix_test_no_switch ON DATABASE FOR ALTER_TABLE AS BEGIN SET NOCOUNT ON; DECLARE @event nvarchar(max) = CONVERT(nvarchar(max), EVENTDATA()); IF CHARINDEX ( N''switch'', SUBSTRING(@event, ISNULL(NULLIF(CHARINDEX(N''<CommandText>'', @event), 0), 1), 2147483647) COLLATE Latin1_General_100_CI_AS ) > 0 BEGIN ROLLBACK TRANSACTION; THROW 50014, N''ALTER TABLE ... SWITCH is refused in this copy by the trigger fix_test_no_switch (fix-test install.sql). A table that is switched into a twin of its own, rewritten there by DDL and switched back keeps its hobt_id and its row count, so the compare of the snapshot cannot see that its values changed. A name that holds the word switch is refused too.'', 1; END; END;"


UNSET_TEXT = "$(fix_test_password)"
SQL_LITERAL = r"N'(?:[^']|'')*'"


def sql_literal_value(literal):
    """The text of N'...' or of several of them joined with +, with each doubled quote read as one quote."""
    return "".join(part[2:-1].replace("''", "'") for part in re.findall(SQL_LITERAL, literal))


def login_and_guard_batches(script):
    """(the batch with the first CREATE LOGIN or ALTER LOGIN, the next batch that holds any text), or (None, None) when the script has no login
    statement. `script` is the text without its comments."""
    batches = re.split(r"(?im)^[ \t]*GO\b[^\r\n]*$", script)
    for i, batch in enumerate(batches):
        if re.search(r"(?i)\b(?:CREATE|ALTER)\s+LOGIN\b", batch):
            return batch, next((b for b in batches[i + 1:] if b.strip()), "")
    return None, None


def unset_password_guard_throws(text, value):
    """(found, thrown number or None, problem). What the guard batch does with the password `value` once sqlcmd has put it into `text` (#472): the
    batch after the login batch compares the password hash of the login with a text (PWDCOMPARE), so it never holds the password. A value of None is
    an unset variable with the Go sqlcmd: the reference stays in the script as written, and the login gets that text as its password. The ODBC sqlcmd
    stops the batch itself, so it never gets here."""
    if value is not None:
        text = text.replace(UNSET_TEXT, value)
    login, guard = login_and_guard_batches(without_comments(text))
    if login is None:
        return False, None, "install.sql has no CREATE LOGIN or ALTER LOGIN"
    compared = re.findall(r"(?i)\bPWDCOMPARE\s*\(\s*(" + SQL_LITERAL + r"(?:\s*\+\s*" + SQL_LITERAL + r")*)\s*,\s*sl\.password_hash\s*\)\s*=\s*1", guard)
    if not compared:
        return False, None, "the batch after the login batch of install.sql has no PWDCOMPARE of the password hash of the login with a text"
    block = re.search(r"(?is)\bIF\s+@message\s+IS\s+NOT\s+NULL\s+BEGIN\b(.*?)\bTHROW\s+(\d+)\s*,\s*@message\s*,\s*1\s*;", guard)
    if block is None:
        return False, None, "the batch after the login batch of install.sql has no IF @message IS NOT NULL that ends in a THROW of @message"
    if not re.search(r"(?i)\bALTER\s+LOGIN\s+\[fix_test\]\s+DISABLE\s*;", block.group(1)):
        return False, None, "the refusal of the guard batch of install.sql does not disable the login before its THROW"
    if not re.search(r"(?i)\bWHEN\s+sl\.password_hash\s+IS\s+NULL\b", guard):
        return False, None, "the guard batch of install.sql does not refuse a password hash that it cannot read"
    password = UNSET_TEXT if value is None else value
    refused = any(sql_literal_value(c) == password for c in compared)
    return True, int(block.group(2)) if refused else None, ""


def problems_install_refuses_an_unset_password():
    """t5 (#148, #472): the password reaches SQL Server only as the value of PASSWORD in a plain CREATE LOGIN or ALTER LOGIN, which SQL Server keeps
    out of the text it records. A batch that compared it, held it in a variable or built the login statement in a string was recorded whole, with the
    password in it, in the plan cache and in an Extended Events session. So the refusal of an empty password and of the text of an unset variable is in
    the next batch, which compares the password hash with PWDCOMPARE, disables the login and stops with error 50008. The case does what sqlcmd does to
    the script (it puts the value in for each reference, or leaves the reference when the variable is not set) and then works out what the guard does:
    an unset variable and an empty password must be refused, and a real password must not be, which a guard that holds the reference as one literal
    would do, because sqlcmd puts the password into both places."""
    problems = Problems()
    scenarios = (
        ("a variable that is not set, with the Go sqlcmd", None, 50008),
        ("an empty password", "", 50008),
        ("a real password", "Zq7-test-pass", None),
    )
    for label, value, want in scenarios:
        found, got, problem = unset_password_guard_throws(INSTALL_TEXT, value)
        if not found:
            problems.append(problem)
            break
        if got != want:
            problems.append(f"{label}: the guard of install.sql throws {got}, not {want}")
    script = without_comments(INSTALL_TEXT)
    login, guard = login_and_guard_batches(script)
    if login is not None:
        in_login = len(re.findall(r"\$\(fix_test_password\)", login))
        whole_value = len(re.findall(r"(?i)\bPASSWORD\s*=\s*N'\$\(fix_test_password\)'\s*[,;]", login))
        if in_login != 2 or whole_value != 2:
            problems.append(f"the login batch of install.sql holds {in_login} references to the variable fix_test_password and {whole_value} of them are the whole value of PASSWORD, and 2 and 2 are expected (the ALTER LOGIN and the CREATE LOGIN), so the password is in a statement that SQL Server keeps whole (#472)")
    references = INSTALL_TEXT.count(UNSET_TEXT)
    if references != 2:
        problems.append(f"install.sql has {references} references to the variable fix_test_password, not 2, and sqlcmd puts the password into each of them")
    if guard:
        assigns = re.findall(r"(?i)@password\s*=\s*([^;]*);", guard)
        if len(assigns) != 1 or "CRYPT_GEN_RANDOM(" not in assigns[0]:
            problems.append(f"the guard batch of install.sql assigns @password {len(assigns)} times, and one assignment from CRYPT_GEN_RANDOM is expected, so the login could get a fixed password that the file holds")
    policies = re.findall(r"(?i)\bCHECK_POLICY\s*=\s*(\w+)", login or "")
    if login is not None and [p.upper() for p in policies] != ["ON"]:
        problems.append(f"the login batch of install.sql sets CHECK_POLICY {policies}, and one setting, ON in the CREATE LOGIN, is expected (the ALTER LOGIN keeps the setting of a login that was there)")
    settings = len(re.findall(r"(?i)(?<!@)\bPASSWORD\s*=", script))
    if settings != 3:
        problems.append(f"install.sql has {settings} PASSWORD settings, and 3 are expected (the ALTER LOGIN, the CREATE LOGIN and the random one of the guard), so the login could get a fixed password that the file holds")
    # #175 (field-2 P3, field-1 plant 15): a :setvar line wins over the environment and over -v, so the login would get a text from the script
    # The raw text is read, not the text without comments (#184, field-2 finding 1): whether the ODBC sqlcmd reads a :setvar line inside a block comment is not known, so the answer must not depend on it.
    if re.search(r"(?im)^[ \t]*:setvar\b", INSTALL_TEXT):
        problems.append("install.sql has a :setvar line, which wins over the environment, so the login would get a text from the script")
    # #514 (field-2 finding 1): the guard is read whole. The pieces above are what the offline cases can say of a refusal, but a plant of any other
    # statement leaves them standing, and a server is the only place where the refusal runs, so the batch with its comments taken out is one pinned text.
    if guard is not None and " ".join(guard.split()) != " ".join(GUARD_PINNED.split()):
        problems.append("the guard batch of install.sql is not the pinned text of GUARD_PINNED")
    names = re.findall(r"\$\((\w*)\)", INSTALL_TEXT)
    if INSTALL_TEXT.count("$(") != len(names) or set(names) - {"copy_db", "agents_principal", "fix_test_password", "retake_snapshot", "control_db"}:
        problems.append("install.sql has a $( that is not a reference to copy_db, agents_principal, fix_test_password, retake_snapshot or control_db")
    return problems


def problems_restore_sets_both_options():
    """t3: HARNESS_RESTORE sets QUOTED_IDENTIFIER and ANSI_NULLS before it runs the saved text, and HARNESS_COMPARE compares both."""
    problems = Problems()
    restore = without_comments(HARNESS_RESTORE)
    runs = restore.find("EXECUTE sys.sp_executesql")
    for option in ("SET QUOTED_IDENTIFIER ON;", "SET ANSI_NULLS ON;"):
        if not 0 <= restore.find(option) < runs:
            problems.append(f"the restore of the harness does not run {option} before it runs the saved text")
    for column in ("uses_quoted_identifier", "uses_ansi_nulls"):
        if f"m.{column} = b.{column}" not in without_comments(HARNESS_COMPARE):
            problems.append(f"the compare of the restored harness does not compare {column} with the saved value")
    return problems


def problems_harness_options_reasons():
    """#221: the reason of the check of the installed harness's settings. Both on is no problem, and each other output gives one exact reason."""
    problems = Problems()
    head = "dbo.sp_CompareQueryVariants was made with "
    cases = [
        (0, "harness_options 1 1\nharness_leftovers no no\n", None),
        # #256 item 1: the fix sentence of each tail is written out once as a text, not through its constant, so a tail that loses its fix fails this row
        (0, "harness_options 0 1\nharness_leftovers no no\n", f"{head}QUOTED_IDENTIFIER off (sys.sql_modules: uses_quoted_identifier 0, uses_ansi_nulls 1), "
            "so every harness case would fail in a chain through dbo.awl_harness_backup. Make the harness again with both options on, for example "
            "with the ODBC sqlcmd -I or in SSMS, run install.sql again, and run the live cases again."),
        (0, "harness_options 1 0\nharness_leftovers no no\n", f"{head}ANSI_NULLS off (sys.sql_modules: uses_quoted_identifier 1, uses_ansi_nulls 0), {HARNESS_OPTIONS_TAIL}"),
        (0, "harness_options 0 0\nharness_leftovers no no\n", f"{head}QUOTED_IDENTIFIER and ANSI_NULLS off (sys.sql_modules: uses_quoted_identifier 0, uses_ansi_nulls 0), {HARNESS_OPTIONS_TAIL}"),
        (0, "harness_options none none\nharness_leftovers no no\n", "dbo.sp_CompareQueryVariants is not in master, so the harness cases cannot run: install it from DarlingData in master with sqlcmd -I and run install.sql"),
        (1, "Msg 911, Level 16, State 1\n", "the check of the QUOTED_IDENTIFIER and ANSI_NULLS settings of dbo.sp_CompareQueryVariants did not run (exit code 1): Msg 911, Level 16, State 1"),
        # #233 item 2 (field-2): the row is there and both are on, but the exit code is not 0, so the check did not run to its end
        (1, "harness_options 1 1\nharness_leftovers no no\n", "the check of the QUOTED_IDENTIFIER and ANSI_NULLS settings of dbo.sp_CompareQueryVariants did not run (exit code 1): harness_options 1 1\nharness_leftovers no no"),
        (0, "", "the check of the QUOTED_IDENTIFIER and ANSI_NULLS settings of dbo.sp_CompareQueryVariants did not run (exit code 0): "),
        # #237 finding 2 (field-2): a saved table of an earlier run is in the copy. The settings reasons come first, then the one reason that names the table or tables.
        (0, "harness_options 1 1\nharness_leftovers yes no\n", "dbo.awl_harness_backup is already in master (a run of these cases that stopped halfway leaves such a table), "
            "so the first restore would drop the harness and stop before it gives any grant back, and every harness case would fail in a chain. Put the harness back, "
            "drop both dbo.awl_harness_backup and dbo.awl_harness_permissions, run install.sql for each agents' user, and run the live cases again."),
        (0, "harness_options 1 1\nharness_leftovers no yes\n", f"dbo.awl_harness_permissions is{HARNESS_LEFTOVERS_TAIL}"),
        (0, "harness_options 1 1\nharness_leftovers yes yes\n", f"dbo.awl_harness_backup and dbo.awl_harness_permissions are{HARNESS_LEFTOVERS_TAIL}"),
        (0, "harness_options 0 1\nharness_leftovers yes yes\n", f"{head}QUOTED_IDENTIFIER off (sys.sql_modules: uses_quoted_identifier 0, uses_ansi_nulls 1), {HARNESS_OPTIONS_TAIL}"),
        (0, "harness_options 1 1\n", "the check for the saved tables of an earlier run did not run (exit code 0): harness_options 1 1"),
    ]
    for code, text, expected in cases:
        found = harness_options_problem(code, text)
        if found != expected:
            problems.append(f"the output {text!r} with exit code {code} gave {found!r}, not {expected!r}")
    # The settings only, as the case that makes the saved tables itself reads them: a leftover table is no problem there.
    found = harness_options_problem(0, "harness_options 1 1\nharness_leftovers yes yes\n", leftovers=False)
    if found is not None:
        problems.append(f"the settings alone with both saved tables in the copy gave {found!r}, not None")
    return problems


def problems_each_harness_case_fails_with_the_one_reason_and_runs_nothing():
    """#221 and #256 item 2: with the one reason on record, each harness case fails with that reason and runs no admin script. A SkipTest is a problem
    of its own: unittest records a skip inside a subTest as a pass, so a check that skips where it must fail would end a run with every harness case
    skipped and no failure. This is a case of the offline list so that a plant of require_harness_options can fail it without a live run."""
    problems = Problems()
    reason = "the one reason of the check"
    calls = []

    def admin(sql):
        calls.append(sql)
        return 0, ""

    for owner, name in HarnessOptionsOffTests.HARNESS_CASES:
        with mock.patch.object(_THIS, "_HARNESS_OPTIONS_SEEN", [reason]), mock.patch.object(_THIS, "live_admin", admin):
            try:
                inspect.unwrap(getattr(owner, name))(owner(name))  # unwrap: skipIf on the case would raise SkipTest and hide the reason
            except unittest.SkipTest as skipped:
                problems.append(f"{name} skipped ({skipped}) where it must fail with the one reason")
            except AssertionError as raised:
                if str(raised) != reason:
                    problems.append(f"{name} failed with {str(raised)!r}, not the one reason {reason!r}")
            else:
                problems.append(f"{name} did not fail with the one reason")
    if calls:
        problems.append(f"a harness case ran an admin script after the check had failed ({len(calls)} calls)")
    return problems


def problems_long_check_values():
    """#93 N4: sqlcmd cuts a (max) value at 256 characters and the step passes no -y, so the reason of a long list holds its first 256
    characters. The fake cuts like sqlcmd, and the reason is the one that the live db_ddladmin case pins."""
    problems = Problems()
    prefix = "the login has database permissions that are not on the allow list: "
    cut = DDLADMIN_REASONS[1][len(prefix):]
    names = cut + "XTERNAL LIBRARY, ALTER ANY FULLTEXT CATALOG, ALTER ANY SCHEMA, ALTER ANY SYMMETRIC KEY, CREATE TABLE"
    fake, out, doc = run_with([{"stdout": check_row(**extra("database_permissions_extra", 40, names))}])
    try:
        if len(cut) != 256 or len(names) <= 256:
            problems.append(f"the test's list is not a cut of 256 characters of a longer list ({len(cut)}, {len(names)})")
        if (out["status"], out["reasons"]) != ("precondition", [DDLADMIN_REASONS[1]]):
            problems.append(f"a list of {len(names)} characters gave {out['reasons']}, not its first 256 characters")
    finally:
        fake.close()
    return problems


def long_names():
    """A list of names for a check that is longer than 256 characters, and its first 256 characters, which is what sqlcmd prints."""
    prefix = "the login has database permissions that are not on the allow list: "
    cut = DDLADMIN_REASONS[1][len(prefix):]
    return cut + "XTERNAL LIBRARY, ALTER ANY FULLTEXT CATALOG, ALTER ANY SCHEMA, ALTER ANY SYMMETRIC KEY, CREATE TABLE", cut


def problems_long_check_value_at_the_limit():
    """The fake cuts a long check row also when the call is killed at the limit with the row printed, as the process fake does. A list that
    came back whole there (313 characters) would make a reason that no sqlcmd gives."""
    problems = Problems()
    names, cut = long_names()
    fake, out, doc = run_with([{"stdout": check_row(**extra("database_permissions_extra", 40, names)), "sleep": 12, "output_first": True}],
                              config={"timeout_seconds": 11})
    try:
        if (out["status"], out["reasons"]) != ("precondition", [DDLADMIN_REASONS[1]]):
            problems.append(f"a list of {len(names)} characters at the time limit gave {out['reasons']}, not its first {len(cut)} characters")
    finally:
        fake.close()
    return problems


def problems_result_dir_characters():
    """#158 (field-2, finding 4 and the note after it): a result_dir that holds a NUL or a lone surrogate (U+D800 to U+DFFF, which includes
    U+DC80 to U+DCFF, the range that Linux reads as raw bytes) is refused as a precondition with one reason that does not carry the
    character, before any claim, any folder and any sqlcmd call. A valid pair of surrogates is one character above U+FFFF, so a folder
    named with an emoji is used as any other. Each value is a name inside the result folder, so a defect that lets it through would
    make the folder, claim and call sqlcmd, which is what the case looks for."""
    problems = Problems()
    nul = ["the settings file's result_dir holds a NUL character"]
    surrogate = ["the settings file's result_dir holds a lone surrogate character"]
    for label, name, want in (("a NUL", "a\x00b", nul), ("U+D800", "a\ud800b", surrogate), ("U+DFFF", "a\udfffb", surrogate),
                              ("U+DC80", "a\udc80b", surrogate), ("a NUL and a lone surrogate", "a\ud800\x00b", nul)):
        fake = FakeSqlcmd(ok_scenario())
        try:
            folder = os.path.join(fake.result_dir, name)
            try:
                out = fake.run(fake.document(), result_dir=folder)
            except Exception as problem:  # a value that is let through ends in the OS refusing the name, which is a problem here
                problems.append(f"{label} in result_dir: the step crashed with {problem.__class__.__name__}")
                continue
            STATUSES.add(out["status"])
            if (out["status"], out["continue"], out["reasons"]) != ("precondition", False, want):
                problems.append(f"{label} in result_dir: gave {out['status']} {out['reasons']}")
            if fake.calls() or os.path.exists(fake.result_dir):
                problems.append(f"{label} in result_dir: {len(fake.calls())} sqlcmd calls, and the result folder exists: {os.path.exists(fake.result_dir)}")
        finally:
            fake.close()
    # a relative value with a surrogate gets this reason alone, not also the one for a path that is not absolute
    fake = FakeSqlcmd(ok_scenario())
    try:
        for label, value, want in (("a relative value with U+D800", "\ud800", surrogate), ("a ~name value with a NUL", "~root\x00", nul)):
            try:
                with in_empty_folder():
                    out = fake.run(fake.document(), result_dir=value)
            except Exception as problem:
                problems.append(f"{label} in result_dir: the step crashed with {problem.__class__.__name__}")
                continue
            if (out["status"], out["reasons"]) != ("precondition", want) or fake.calls():
                problems.append(f"{label} in result_dir: gave {out['status']} {out['reasons']} after {len(fake.calls())} calls")
    finally:
        fake.close()
    # through main: the settings file holds the JSON escape, and the output is JSON that prints as it is
    fake = FakeSqlcmd(ok_scenario())
    try:
        with tempfile.TemporaryDirectory() as home:
            input_path, settings_path = os.path.join(home, "in.json"), os.path.join(home, "settings.json")
            with open(input_path, "w", encoding="utf-8") as f:
                json.dump(fake.document(), f)
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(fake.settings(result_dir=os.path.join(fake.result_dir, "a\ud800b")), f)
            code, out = main_in_process(fake, ["fix_test.py", "--settings", settings_path, input_path], home)
            if (code, out["status"], out["reasons"]) != (1, "precondition", surrogate) or fake.calls() or os.path.exists(fake.result_dir):
                problems.append(f"main with U+D800 in result_dir gave {code} {out['status']} {out.get('reasons')} after {len(fake.calls())} calls")
    finally:
        fake.close()
    # a valid pair is one character: the folder is made and the claim is in it
    fake = FakeSqlcmd(ok_scenario())
    try:
        folder = os.path.join(fake.result_dir, "a\U0001F600b")
        out = fake.run(fake.document(), result_dir=folder)
        STATUSES.add(out["status"])
        if out["status"] != "ok":
            problems.append(f"a surrogate pair in result_dir gave {out['status']} {out.get('reasons')}")
        elif not os.path.isdir(folder) or os.listdir(folder) != [fake.claim_name()] or len(fake.calls()) != 2:
            problems.append(f"a surrogate pair in result_dir left {os.listdir(folder) if os.path.isdir(folder) else None} and {len(fake.calls())} calls")
    finally:
        fake.close()
    return problems


def problems_key_reader_minimum_size():
    """#305 item 1: a modulus under RSA_MIN_BITS (1024 and 2047 bits) is refused with the size found and the minimum, and one of
    2048 bits is read. The planted RSA_MIN_BITS of 0 and of 2047 fail here."""
    problems = Problems()
    for bits in (1024, 2047, 2048):
        number = (1 << (bits - 1)) | 1
        rsa = der(0x30, der(0x02, number.to_bytes(bits // 8 + 1, "big")) + der(0x02, b"\x01\x00\x01"))
        spki = der(0x30, der(0x30, bytes.fromhex("06092a864886f70d0101010500")) + der(0x03, b"\x00" + rsa))
        text = ("-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(spki).decode("ascii") + "-----END PUBLIC KEY-----\n").encode("ascii")
        want = (None, [fix_test.KEY_TOO_SMALL.format(bits=bits, minimum=2048)]) if bits < 2048 else (256, [])
        size, block, reasons = fix_test.rsa_key_size(text)
        if (size, reasons) != want:
            problems.append(f"a modulus of {bits} bits gave {size} {reasons}, not {want}")
    return problems


def problems_key_reader_one_block():
    """#304: a key file of two or more PEM blocks of any kind is refused with KEY_MANY_BLOCKS, and a file of one block is read
    with a note line or a UTF-8 BOM before it. The planted pem_block_count that always gives 1, the one that counts the -----END
    texts (P4), the one that counts a -----BEGIN only at the start of a line (P6) and the refusal with KEY_NOT_READ fail here."""
    problems = Problems()
    public = rsa_public_pem(256).encode("ascii")
    private = public.replace(b"PUBLIC KEY", b"PRIVATE KEY")
    blocks = (None, [fix_test.KEY_MANY_BLOCKS])
    for label, text, want in (("two public keys", public + public, blocks), ("a public key, then a private key", public + private, blocks),
                              ("a private key, then a public key", private + public, blocks),
                              ("a public key, then a private key block with no END line", public + private.split(b"-----END")[0], blocks),
                              ("a note line before one public key", b"the approver's key\n" + public, (256, [])),
                              ("a UTF-8 BOM before one public key", b"\xef\xbb\xbf" + public, (256, []))):
        size, block, reasons = fix_test.rsa_key_size(text)
        if (size, reasons) != want:
            problems.append(f"{label} gave {size} {reasons}, not {want}")
    return problems


def problems_key_reader_number_sizes():
    """PR 308 review (field-2): the size in bytes of a modulus whose bits are not a multiple of 8 is rounded up, the minimum is on
    the modulus's bits and not on its DER bytes, and an exponent of more than RSA_MAX_EXPONENT_BITS bits or a modulus of more
    than RSA_MAX_BITS bits is KEY_NOT_READ. The plants B2 and S10 and the two raised maximums fail here."""
    problems = Problems()

    def key(modulus, exponent=b"\x01\x00\x01"):
        rsa = der(0x30, der(0x02, modulus) + der(0x02, exponent))
        spki = der(0x30, der(0x30, bytes.fromhex("06092a864886f70d0101010500")) + der(0x03, b"\x00" + rsa))
        return ("-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(spki).decode("ascii") + "-----END PUBLIC KEY-----\n").encode("ascii")

    full, not_read = b"\x00" + b"\xff" * 256, (None, [fix_test.KEY_NOT_READ])
    for label, text, want in (
            ("a modulus of 2049 bits is 257 bytes", key(b"\x01" + b"\xff" * 256), (257, [])),
            ("a modulus of 2047 bits with a needless zero byte in front", key(b"\x00\x7f" + b"\xff" * 255),
             (None, [fix_test.KEY_TOO_SMALL.format(bits=2047, minimum=2048)])),
            ("an exponent of 65 bits", key(full, b"\x01" + b"\x00" * 7 + b"\x01"), not_read),
            ("an exponent of 64 bits", key(full, b"\x00" + b"\xff" * 8), (256, [])),
            ("the modulus as its own exponent", key(full, full), not_read),
            ("a modulus of 16385 bits", key(b"\x01" + b"\xff" * 2048), not_read),
            ("a modulus of 16384 bits", key(b"\x00" + b"\xff" * 2048), (2048, []))):
        size, block, reasons = fix_test.rsa_key_size(text)
        if (size, reasons) != want:
            problems.append(f"{label} gave {size} {reasons}, not {want}")
    return problems


def planted_reader(old, new):
    """A plant of a line inside rsa_key_size: the reader compiled again from fix_test.py, with `old` (which must occur once in
    the file) made `new`, among a copy of the module's names."""
    with open(fix_test.__file__, encoding="utf-8") as f:
        source = f.read()
    if source.count(old) != 1:
        raise AssertionError(f"the plant text occurs {source.count(old)} times in fix_test.py: {old!r}")
    names = dict(vars(fix_test))
    exec(compile(source.replace(old, new), fix_test.__file__, "exec"), names)
    return names["rsa_key_size"]

def problems_output_over_the_cap():
    """#476: a call that writes more than MAX_OUTPUT_BYTES in all is stopped, and the step answers error with the claim kept, the same answer as
    for a client killed at the time limit after the check row. The case runs the fake as a real process (the capped read is in run_sqlcmd, which the
    default fake replaces) with a cap of the check row and 1000 bytes more, and the fake writes about 3000 bytes of PRINT text to stderr after it. The
    text is under the 8192 bytes of the buffer of the fake's stderr, so the fake writes the check row first, as sqlcmd does. A call with output
    under the cap must still be read whole, so the same run with a cap over the output gives the stored result of a run that finished."""
    problems = Problems()
    row = check_row()
    cap = len(row.encode("utf-8")) + 1000
    text = "PRINT line of a loop\n" * 140
    fake = FakeSqlcmd([{"stdout": row, "stderr": text, "output_first": True, "sleep": 0.5}], real=True)  # the row is read before the flood, as with sqlcmd
    try:
        with mock.patch.object(fix_test, "MAX_OUTPUT_BYTES", cap):
            out = fake.run(fake.document())
        want = f"the checks passed and then the call failed, so the variants may have run: sqlcmd wrote more than {cap} bytes, so the step stopped it. {RETRY}"
        if (out["status"], out["reasons"], fake.claim_files()) != ("error", [want], [fake.claim_name()]):
            problems.append(f"output over the cap gave {out['status']} {out['reasons']} and the claim files {fake.claim_files()}, not an error with the claim kept")
    finally:
        fake.close()
    fake = FakeSqlcmd([{"stdout": check_row() + GOOD_RUN, "stderr": text}], real=True)
    try:
        with no_control(), mock.patch.object(fix_test, "MAX_OUTPUT_BYTES", len((check_row() + GOOD_RUN + text).encode("utf-8")) + 1000):
            out = fake.run(fake.document())
        if (out["status"], out["reasons"]) != ("ok", []):
            problems.append(f"output under the cap gave {out['status']} {out['reasons']}, not ok")
    finally:
        fake.close()
    return problems


# A child that writes an exact number of bytes to each stream, and with `forever` goes on writing to that stream until it is killed.
FLOOD = ("import sys\n"
         "o, e, forever = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]\n"
         "sys.stdout.buffer.write(b'o' * o); sys.stdout.buffer.flush()\n"
         "sys.stderr.buffer.write(b'e' * e); sys.stderr.buffer.flush()\n"
         "stream = {'out': sys.stdout, 'err': sys.stderr}.get(forever)\n"
         "while stream:\n"
         "    stream.buffer.write(b'x' * 65536); stream.buffer.flush()\n")


def sqlcmd_outcome(command, timeout):
    """(what happened, bytes of stdout, bytes of stderr, seconds) of fix_test.run_sqlcmd. The planted copies of run_sqlcmd compile their own
    OutputTooLarge, so it is known by its name."""
    started = time.monotonic()
    try:
        done = fix_test.run_sqlcmd(command, dict(os.environ), timeout)
        return "ended", len(done.stdout), len(done.stderr), time.monotonic() - started
    except subprocess.TimeoutExpired as expired:
        return "time limit", len(expired.stdout or b""), len(expired.stderr or b""), time.monotonic() - started
    except Exception as problem:
        if type(problem).__name__ == "OutputTooLarge":
            return "cap", len(problem.out), len(problem.err), time.monotonic() - started
        raise


def problems_output_cap_is_exact():
    """#514 finding 3: MAX_OUTPUT_BYTES is the most that is kept of stdout and stderr together, to the byte. Exactly the cap ends and is read whole, and one
    byte more stops the call with the cap and keeps exactly the cap, on stdout, on stderr and split across both. A child that never stops writing to
    one stream is stopped at the cap and not at the time limit, for each stream."""
    problems = Problems()
    cap = fix_test.MAX_OUTPUT_BYTES
    for label, out_bytes, err_bytes in (("stdout", cap, 0), ("stderr", 0, cap), ("both streams", cap - 777, 777)):
        got = sqlcmd_outcome([sys.executable, "-c", FLOOD, str(out_bytes), str(err_bytes), ""], 60)
        if got[:3] != ("ended", out_bytes, err_bytes):
            problems.append(f"exactly the cap on {label} gave {got[0]} with {got[1]} bytes of stdout and {got[2]} of stderr, not an end with {out_bytes} and {err_bytes}")
        extra_out, extra_err = (out_bytes + 1, err_bytes) if label == "stdout" else (out_bytes, err_bytes + 1)
        got = sqlcmd_outcome([sys.executable, "-c", FLOOD, str(extra_out), str(extra_err), ""], 60)
        if got[0] != "cap" or got[1] + got[2] != cap:
            problems.append(f"the cap and one byte on {label} gave {got[0]} with {got[1]} + {got[2]} bytes kept, not the cap with exactly {cap} kept")
    for stream in ("out", "err"):
        got = sqlcmd_outcome([sys.executable, "-c", FLOOD, "0", "0", stream], 15)
        if got[0] != "cap" or got[1] + got[2] != cap or got[3] >= 15:
            problems.append(f"a child that never stops writing to std{stream} gave {got[0]} after {got[3]:.1f} seconds with {got[1]} + {got[2]} bytes kept, not the cap with exactly {cap} kept within the 15 seconds of the limit (sqlcmd is killed at the cap, not at the limit)")
    return problems


# A child that writes a row, starts a process that holds its pipes for 12 seconds, and ends.
HOLDS_THE_PIPE = ("import subprocess, sys\n"
                  "sys.stdout.buffer.write(b'a row'); sys.stdout.buffer.flush()\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)'], stdout=sys.stdout, stderr=sys.stderr)\n")


def problems_reader_wait_is_limited():
    """#514 finding 4: a child of sqlcmd that outlives it and holds its pipes cannot hold the call past the time limit. The call ends within the limit
    plus 2 seconds, with the time limit and with the row that was read."""
    problems = Problems()
    got = sqlcmd_outcome([sys.executable, "-c", HOLDS_THE_PIPE], 4)
    if got[0] != "time limit" or got[1] != len(b"a row") or got[3] > 4 + 2:
        problems.append(f"a child that holds the pipe gave {got[0]} with {got[1]} bytes of stdout after {got[3]:.1f} seconds, not the time limit with 5 bytes within 6 seconds")
    return problems


def problems_time_limit_keeps_the_partial_output():
    """#514 (field-2 finding 2): the real reader at the time limit keeps what sqlcmd printed before the kill, so a call that printed the check row and
    then ran past the limit is an error after the checks passed, with the claim kept, and not a call that never showed a check row. The fake writes a
    marker file once it has flushed the row, and the wait of the process starts only then, so the case does not depend on how long the fake takes to start."""
    problems = Problems()
    marker_dir = tempfile.TemporaryDirectory()
    marker = os.path.join(marker_dir.name, "flushed")
    real_popen = subprocess.Popen

    class AfterMarker(real_popen):
        def wait(self, timeout=None):
            if "-i" not in list(self.args):  # the fake openssl is a process here too, and it runs before sqlcmd
                return super().wait(timeout=timeout)
            waited = time.monotonic()
            while not os.path.exists(marker):
                if time.monotonic() - waited > 120:
                    raise AssertionError("the fake did not write its marker in 120 seconds")
                time.sleep(0.05)
            return super().wait(timeout=1)

    fake = FakeSqlcmd([{"stdout": check_row(), "sleep": 60, "output_first": True, "marker": marker}], real=True)
    try:
        with mock.patch.object(subprocess, "Popen", AfterMarker):
            out = fake.run(fake.document(), timeout_seconds=11)
        want = f"the checks passed and then the call failed, so the variants may have run: sqlcmd did not finish in 11 seconds. {RETRY}"
        if (out["status"], out["reasons"], fake.claim_files()) != ("error", [want], [fake.claim_name()]):
            problems.append(f"a call that printed the check row and ran past the limit gave {out['status']} {out['reasons']} and the claim files {fake.claim_files()}, not an error with the claim kept")
    finally:
        fake.close()
        marker_dir.cleanup()
    return problems


GUARD_390 = ("action.payload.variants[2] variant_sql reads none of the objects that the original reads, so its results cannot come from the data, and it is "
             "refused")


def margin_390(count, base):
    return (f"action.payload.variants[2] variant_sql holds {count} literals (a long one counts one for each 10 characters), more than the {base} of the original "
            "plus 10, so it may type out results instead of reading them, and it is refused")


def route_390(construct):
    return (f"action.payload.variants[2] variant_sql holds {construct}, which the original does not hold, and {construct} turns names into values, "
            "so it is refused")


UNREADABLE_390 = ("the original (the variant with the lowest variant_id) has text that the checks cannot read (an ODBC escape such as {d '...'} or {fn ...}, an "
                  "unclosed quote, bracket or comment, or a character outside ASCII outside a string), so no variant can be compared with it and the run is refused")


def problems_variant_reads_390():
    """#390: a variant reads one of the objects that the original reads, and holds at most the original's literals plus 10."""
    problems = []

    def numbers(n, sign="", start=0):
        return ", ".join(f"{sign}{start + i + 1}" for i in range(n))

    def in_list(n, start=0):
        # a variant starts at 100, so that none of its numbers is a reuse of a number of the original
        return "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + numbers(n, "", start) + ");"

    rows = ", ".join(f"({i}, {i})" for i in range(1, 13))
    json_rows = "[" + ",".join('{"c1":%d,"c2":%d}' % (i, i * 10) for i in range(1, 11)) + "]"
    two_original = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > 1 AND p.ViewCount > 0;"
    two_arm = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > 1 AND p.ViewCount > 0"
    or_original = ("SELECT p.Id FROM dbo.Posts AS p WHERE (p.Score > 1 AND p.ViewCount > 0 AND p.AnswerCount = 3) OR (p.Score > 1 AND p.ViewCount > 0 AND "
                   "p.AnswerCount = 4) OR (p.Score > 1 AND p.ViewCount > 0 AND p.AnswerCount = 5);")

    def one_string(n):
        return "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = '" + "a" * n + "';"

    def one_hex(digits):
        return "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id = 0x" + "a" * digits + ";"

    def in_zero_one(n):
        return "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + ", ".join(("0", "1")[i % 2] for i in range(n)) + ");"

    json_proof = ("SELECT OwnerUserId = CONVERT(integer, NULLIF(LEFT(k.[key], CHARINDEX(':', k.[key]) - 1), '')), n = CONVERT(bigint, STUFF(k.[key], 1, CHARINDEX(':', k.[key]), '')) "
                  "FROM OPENJSON((SELECT TOP (1) p.Id AS [1:10], p.Id AS [2:17] FROM dbo.Posts AS p FOR JSON PATH, WITHOUT_ARRAY_WRAPPER)) AS k;")
    xml_original = "SELECT STUFF((SELECT N',' + CONVERT(nvarchar(20), p.Id) FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 FOR XML PATH(N'')), 1, 1, N'') AS ids;"
    plain_original = "SELECT p.Id FROM dbo.Posts AS p;"
    qi_original = "SET QUOTED_IDENTIFIER OFF; SELECT p.Id FROM dbo.Posts AS p;"
    dq_rows = "[" + ",".join(f"[{i},{i * 10}]" for i in range(1, 52)) + "]"
    dq_count = -(-len(dq_rows) // 10) + 4  # the text, the strings '$[0]' and '$[1]', and the numbers of 1/0

    def dq_proof(setting):
        return (setting + '; SELECT OwnerUserId = j.c1, n = j.c2 FROM OPENJSON("' + dq_rows + "\") WITH (c1 integer '$[0]', c2 bigint '$[1]') AS j "
                "WHERE EXISTS (SELECT 1/0 FROM dbo.Posts AS p);")

    cases = [
        ("the rows typed out as VALUES, with no read", UNNAMED_ORIGINAL,
         "SELECT t.Id, t.Score FROM (VALUES (1, 10), (2, 20), (3, 30)) AS t (Id, Score);", [GUARD_390]),
        ("one row of the original's table and twelve rows of literals", UNNAMED_ORIGINAL,
         "SELECT TOP (1) p.Id, p.Score FROM dbo.Posts AS p UNION ALL SELECT t.Id, t.Score FROM (VALUES " + rows + ") AS t (Id, Score);", [margin_390(25, 1)]),
        ("a rewrite that adds 3 literals", UNNAMED_ORIGINAL,
         "SELECT TOP (50) p.Id, p.Score FROM dbo.Posts AS p WHERE p.Score > 1 AND p.Id <> 2 AND p.Id <> 3 ORDER BY p.Score DESC, p.Id;", []),
        ("30 literals against 20", in_list(20), in_list(30, 100), []),
        ("31 literals against 20", in_list(20), in_list(31, 100), [margin_390(31, 20)]),
        ("40 numbers in a block comment and 40 in a line comment", UNNAMED_ORIGINAL,
         UNNAMED_ORIGINAL + " /* " + numbers(40) + " */\n-- " + numbers(40), []),
        ("ten strings with a doubled quote, N'it''s'", "SELECT p.Id FROM dbo.Posts AS p;",
         "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["N'it''s'"] * 10) + ");", []),
        ("eleven strings with a doubled quote", "SELECT p.Id FROM dbo.Posts AS p;",
         "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["N'it''s'"] * 11) + ");", [margin_390(11, 0)]),
        ("a string of 100 characters against an original with none", "SELECT p.Id FROM dbo.Posts AS p;", one_string(100), []),
        ("a string of 101 characters", "SELECT p.Id FROM dbo.Posts AS p;", one_string(101), [margin_390(11, 0)]),
        ("a string of 100 characters with a doubled quote that is one character", "SELECT p.Id FROM dbo.Posts AS p;",
         "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = '" + "a" * 98 + "''" + "a" + "';", []),
        ("a 0x literal of 100 characters", "SELECT p.Id FROM dbo.Posts AS p;", one_hex(98), []),
        ("a 0x literal of 102 characters", "SELECT p.Id FROM dbo.Posts AS p;", one_hex(100), [margin_390(11, 0)]),
        ("rows as JSON in one string, read by OPENJSON, with a read of the table in WHERE EXISTS", UNNAMED_ORIGINAL,
         "SELECT j.c1, j.c2 FROM OPENJSON(N'" + json_rows + "') WITH (c1 int, c2 int) AS j WHERE EXISTS (SELECT 1 FROM dbo.Posts AS p);",
         [margin_390(-(-len(json_rows) // 10) + 1, 1)]),
        ("rows as gzip in a 0x literal under DECOMPRESS and OPENJSON", UNNAMED_ORIGINAL,
         "SELECT j.c1, j.c2 FROM OPENJSON(CONVERT(varchar(max), DECOMPRESS(0x" + "1f8b" * 100 + "))) WITH (c1 integer, c2 bigint) AS j "
         "WHERE EXISTS (SELECT 1/0 FROM dbo.Posts AS p);", [margin_390(-(-(2 + 400) // 10) + 2, 1)]),
        ("one long string cut by STRING_SPLIT", "SELECT p.Id FROM dbo.Posts AS p;",
         "SELECT s.value FROM STRING_SPLIT('" + "1,2,3,4,5,6,7,8,9," * 12 + "', ',') AS s WHERE EXISTS (SELECT p.Id FROM dbo.Posts AS p);",
         [margin_390(-(-len("1,2,3,4,5,6,7,8,9," * 12) // 10) + 1, 0)]),
        ("an original that cannot be cut: an ODBC date escape", "SELECT p.Id FROM dbo.Posts AS p WHERE p.CreationDate > {d '2013-01-01'};",
         "SELECT t.Id FROM (VALUES (1), (2)) AS t (Id);", [UNREADABLE_390]),
        ("the original's three OR arms rewritten as three UNION arms that repeat its filters (21 literals against 9)", or_original,
         " UNION ".join("SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > 1 AND p.ViewCount > 0 AND p.Score > 1 AND p.ViewCount > 0 AND p.Score > 1 "
                        f"AND p.ViewCount > 0 AND p.AnswerCount = {n}" for n in (3, 4, 5)) + ";", []),
        ("the filters of the original repeated in 5 arms", two_original, " UNION ".join([two_arm] * 5) + ";", []),
        ("22 literals of the original's own text against an original with 2", two_original, in_zero_one(22), []),
        ("23 literals of the original's own text against an original with 2", two_original, in_zero_one(23), [margin_390(13, 2)]),
        ("twelve strings N'a' against an original that holds N'a' once", "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'a';",
         "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["N'a'"] * 12) + ");", []),
        ("twelve strings 'a' against an original that holds N'a' once", "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'a';",
         "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["'a'"] * 12) + ");", [margin_390(12, 1)]),
        ("ten negative numbers", "SELECT p.Id FROM dbo.Posts AS p;",
         "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + numbers(10, "-") + ");", []),
        ("an original that reads no object and a variant that reads none", "SELECT 1 AS a;", "SELECT 2 AS a;", []),
        ("a read through a common table expression", UNNAMED_ORIGINAL,
         "WITH c AS (SELECT p.Id, p.Score FROM dbo.Posts AS p) SELECT TOP (50) c.Id, c.Score FROM c ORDER BY c.Score DESC, c.Id;", []),
        ("a read through a derived table", UNNAMED_ORIGINAL,
         "SELECT TOP (50) d.Id, d.Score FROM (SELECT p.Id, p.Score FROM dbo.Posts AS p) AS d ORDER BY d.Score DESC, d.Id;", []),
        ("a read through APPLY", UNNAMED_ORIGINAL,
         "SELECT TOP (50) x.Id, x.Score FROM (SELECT 1 AS n) AS q CROSS APPLY (SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE p.Id > q.n) AS x "
         "ORDER BY x.Score DESC, x.Id;", []),
        ("FOR JSON turns the aliases of a select list into keys that OPENJSON gives back (the review's proof)", plain_original, json_proof, [route_390("FOR JSON")]),
        ("for json in lower case", plain_original, json_proof.replace("FOR JSON PATH", "for json path"), [route_390("FOR JSON")]),
        ("UNPIVOT over a derived table whose column aliases come back as rows", plain_original,
         "SELECT u.c FROM (SELECT TOP (1) p.Id AS [10], p.Score AS [20] FROM dbo.Posts AS p) AS d UNPIVOT (v FOR c IN ([10], [20])) AS u;", [route_390("UNPIVOT")]),
        ("ERROR_MESSAGE after a duplicate insert into the key of a temp table inside TRY and CATCH", plain_original,
         "CREATE TABLE #k (Id integer PRIMARY KEY); INSERT #k (Id) SELECT 1; BEGIN TRY INSERT #k (Id) SELECT 1; END TRY BEGIN CATCH SELECT ERROR_MESSAGE() AS m; END CATCH; "
         "SELECT p.Id FROM dbo.Posts AS p;", [route_390("ERROR_MESSAGE")]),
        ("FOR XML PATH with aliases as element names", plain_original,
         "SELECT CONVERT(nvarchar(max), (SELECT TOP (1) p.Id AS [a1], p.Score AS [a2] FROM dbo.Posts AS p FOR XML PATH(N'r'))) AS x;", [route_390("FOR XML")]),
        ("an original with FOR XML PATH and a variant that keeps it", xml_original, xml_original.replace("FOR XML", "ORDER BY p.Id FOR XML"), []),
        ("bracketed and double-quoted names that spell a route are names", plain_original,
         'SELECT p.Id AS [UNPIVOT], p.Score AS "FOR JSON", p.ViewCount AS [ERROR_MESSAGE], p.AnswerCount AS [for xml] FROM dbo.Posts AS p;', []),
        ("SET QUOTED_IDENTIFIER OFF turns a double-quoted text into rows (the review's proof)", plain_original, dq_proof("SET QUOTED_IDENTIFIER OFF"),
         [margin_390(dq_count, 0), route_390("QUOTED_IDENTIFIER")]),
        ("SET ANSI_DEFAULTS OFF turns a double-quoted text into rows", plain_original, dq_proof("SET ANSI_DEFAULTS OFF"),
         [margin_390(dq_count, 0), route_390("ANSI_DEFAULTS")]),
        ("set quoted_identifier off in lower case", plain_original, dq_proof("set quoted_identifier off"),
         [margin_390(dq_count, 0), route_390("QUOTED_IDENTIFIER")]),
        ("QUOTED_IDENTIFIER in a SET list", plain_original, dq_proof("SET ANSI_NULLS, QUOTED_IDENTIFIER OFF"),
         [margin_390(dq_count, 0), route_390("QUOTED_IDENTIFIER")]),
        ("an original with SET QUOTED_IDENTIFIER OFF lets its variant keep it, and the rows in a double-quoted text are refused by the weight", qi_original,
         dq_proof("SET QUOTED_IDENTIFIER OFF"), [margin_390(dq_count, 0)]),
        ("an original with SET QUOTED_IDENTIFIER OFF weighs the double-quoted text of a variant that has no SET", qi_original,
         dq_proof("SET NOCOUNT ON"), [margin_390(dq_count, 0)]),
        ("an original with SET QUOTED_IDENTIFIER OFF lets its variant hold short double-quoted texts", qi_original,
         'SET QUOTED_IDENTIFIER OFF; SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = "abc" AND p.Body <> "def";', []),
        ("a long double-quoted name with no SET has no weight", plain_original, 'SELECT p.Id AS "' + "n" * 200 + '" FROM dbo.Posts AS p;', []),
    ]
    for label, original, text, want in cases:
        reasons = raw_reasons_of_input(original, text)
        if reasons != want:
            problems.append(f"{label} gave {reasons}")
    return problems


WRAPPER_HEAD_394 = "EXECUTE sys.sp_executesql N'"
WRAPPER_PARAMETERS_394 = "@p1 int, @p2 nvarchar(20)"
WRAPPER_VALUES_394 = "@p1 = 5, @p2 = N'it''s; x'"
WRAPPER_SHAPE_394 = ("action.payload.variants[2] variant_sql is not in the shape of the original, a call EXECUTE sys.sp_executesql N'<body>', N'<parameter list>', "
                     "@name = <value>, ...; with every quote of the body doubled, nothing after the ;, and no backslash directly before a line break, so it is "
                     "refused")
WRAPPER_LIST_394 = "action.payload.variants[2] variant_sql has another parameter list than the original, so it is refused"
WRAPPER_VALUES_REASON_394 = "action.payload.variants[2] variant_sql has other values for the parameters than the original, so it is refused"


def wrapped_394(body, parameters=WRAPPER_PARAMETERS_394, values=WRAPPER_VALUES_394):
    """The batch that morning-check runs a parameterized query in: the body as an N string with each quote doubled, the parameter list and the values."""
    return WRAPPER_HEAD_394 + body.replace("'", "''") + "', N'" + parameters.replace("'", "''") + "', " + values + ";"


def reasons_of_texts_394(original, *texts):
    """The reasons that check_input gives for an original and up to two variants (variant ids 2 and 3; the original again when there is one text)."""
    action = make_action()
    variants = action["payload"]["variants"]
    variants[0]["variant_sql"] = original
    for index in (1, 2):
        variants[index]["variant_sql"] = texts[index - 1] if index <= len(texts) else original
    fake = FakeSqlcmd([{}])
    try:
        return fix_test.check_input(fake.document(action))[0]
    finally:
        fake.close()


def problems_control_395():
    """#395: after the compare on the copy, and only when a variant matched there, the step runs the compare again on the twin (control_database) with the
    original, the variants that matched and a witness (the original's text with USE [<copy>]; in front). A variant is counted as matching only when it
    also matches the original on the twin and the witness does not. A witness that matches, or an original with no rows on the twin, is a vacuous control: no
    variant is counted, and the reason says that this is not a failure of a variant. An index hint or NOEXPAND error on the twin is uncontrolled. With no
    control_database nothing is counted and the step answers before any call."""
    problems = Problems()
    original = harness_row(1, "original", "original")
    witness_name = fix_test.WITNESS_NAME
    witness_no = harness_row(4, witness_name, "NO", missing="2", extra="1")
    on_twin = lambda *rows: [{"stdout": check_row() + GOOD_RUN}, {"twin": True, "stdout": check_row() + "".join(rows)}]
    index_text = "Index 'ix_a' on table 'dbo.Posts' (specified in the FROM clause) does not exist."
    noexpand_text = "Hint 'noexpand' on object 'dbo.v' is invalid."

    def one(label, scenario, matching, status="ok", calls=2, parts=(), absent=(), action=None, config=None):
        fake, out, doc = run_with(scenario, action=action, config=config)
        try:
            got = (out["status"], out.get("matching"), len(fake.calls()))
            if got != (status, matching, calls):
                problems.append(f"{label}: gave (status, matching, calls) {got}, not {(status, matching, calls)}: {out['reasons']}")
            text = " | ".join(out["reasons"])
            for part in parts:
                if part not in text:
                    problems.append(f"{label}: the reasons lack {part!r}: {text[:600]}")
            for part in absent:
                if part in text:
                    problems.append(f"{label}: the reasons hold {part!r}: {text[:600]}")
            return fake, out
        finally:
            fake.close()

    # a variant that reads the data matches on both databases: counted; the second call is the twin's, in its own call, with the witness and one run
    fake, out, doc = run_with(ok_scenario())
    try:
        calls = fake.calls()
        if (out["status"], out["matching"], out["continue"], len(calls)) != ("ok", [2], True, 2):
            problems.append(f"an honest variant gave {(out['status'], out['matching'], out['continue'], len(calls))}: {out['reasons']}")
        elif calls[0]["args"][calls[0]["args"].index("-d") + 1] != "CopyDb" or calls[1]["args"][calls[1]["args"].index("-d") + 1] != CONTROL:
            problems.append("the two calls are not in CopyDb and then in the twin")
        else:
            first, second = calls[0]["batch"], calls[1]["batch"]
            texts = decoded_batch_texts(second)
            if "USE [CopyDb]; SELECT p.Id FROM dbo.Posts AS p;" not in texts or "SELECT TOP (1) p.Id FROM dbo.Posts AS p;" in texts:
                problems.append("the batch on the twin does not hold the witness (the original with USE [CopyDb]; in front) and only the variants that matched")
            if "@runs = 1" not in second or "@runs = 3" not in first:
                problems.append("the compare on the twin does not run once, or the compare on the copy does not run as asked")
            if "fix_test_control_twin" not in first or "@fix_test_twin_marked = 1" not in first:
                problems.append("the check of the other databases on the copy does not leave out the twin by its marker")
            if "fix_test_control_twin" in second or "@fix_test_twin_marked = 1" in second:
                problems.append("the check of the other databases on the twin reads a marker or leaves out more than the copy")
            if f"CONVERT(nvarchar(128), 0x{fix_test.hex_of('CopyDb')})" not in second.split("SELECT\n    database_name")[1] or \
                    f"0x{fix_test.hex_of(CONTROL)}" not in second:
                problems.append("the checks on the twin do not name the twin as the database and the copy as the one other database")
            if "USE [CopyDb]" in first:
                problems.append("the compare on the copy holds the witness")
    finally:
        fake.close()
    one("a variant that computes the original's rows matches on the copy and not on the twin",
        on_twin(original, harness_row(2, "x", "NO", missing="2", extra="1"), witness_no), [], parts=["variant 2 matched the original on the copy and does not match it on the twin"])
    one("a witness that matches the original on the twin is a vacuous control", on_twin(original, harness_row(2, "x", "yes"), harness_row(4, witness_name, "yes")), [],
        parts=[fix_test.VACUOUS_REASON, "This is not a failure of a variant"], absent=["does not match it on the twin"])
    one("an original with no rows on the twin is a vacuous control", on_twin(harness_row(1, "original", "original", rows="0"), harness_row(2, "x", "yes", rows="0"),
                                                                            harness_row(4, witness_name, "NO", rows="0")), [], parts=[fix_test.TWIN_NO_ROWS_REASON])
    # the clause that says what the twin lacks stands once (#395 review, low 1): the index form names the index and its table and then the clause, the NOEXPAND form
    # names the view and then what it lacks, and the advice in parentheses follows either
    for label, text, name, named in (("an index hint on an index the twin lacks (Msg 308)", index_text, "ix_a", "the index 'ix_a' on 'dbo.Posts', which the twin does not have (the twin holds the indexes of the "),
                                     ("NOEXPAND on a view with no index in the twin (Msg 8171)", noexpand_text, "dbo.v", "NOEXPAND on the view 'dbo.v', which has no index in the twin (the twin holds the indexes of the ")):
        one(label + " is uncontrolled", on_twin(original, harness_row(2, "x", "error", error=text), witness_no), [], parts=[name, "on the twin it failed on " + named, "retake_snapshot=1", "without the hint", "uncontrolled"],
            absent=["does not match it on the twin", "twin does not have, which", "index in the twin, which", "with NOEXPAND, which", "), which the twin does not have"])
    for label, number, text, name, named in (("an original with an index hint on an index the twin lacks (Msg 308)", 308, index_text, "ix_a", "the index 'ix_a' on 'dbo.Posts', which the twin does not have (the twin holds the indexes "),
                                             ("an original with NOEXPAND on a view with no index in the twin (Msg 8171)", 8171, noexpand_text, "dbo.v", "NOEXPAND on the view 'dbo.v', which has no index in the twin (the twin holds the indexes ")):
        one(label + " fails the control and says to take the snapshot again", [{"stdout": check_row() + GOOD_RUN}, {"twin": True, "stdout": check_row() + f"FIXTEST_ERROR{S}{number}{S}16{S}{text}\r\n"}],
            None, status="error", parts=["the control on the twin could not run", "the original failed on the twin (error " + str(number) + ", severity 16) on " + named, name, "retake_snapshot=1", "indexes of the copy as of the last install or retake"],
            absent=["does not match it on the twin", "twin does not have, which", "index in the twin, which", "with NOEXPAND, which", "), which the twin does not have"])
    one("an original that fails on the twin with another error does not name an index", [{"stdout": check_row() + GOOD_RUN}, {"twin": True, "stdout": check_row() + f"FIXTEST_ERROR{S}208{S}16{S}Invalid object name 'dbo.Nope'.\r\n"}],
        None, status="error", parts=["the original failed on the twin (error 208, severity 16): Invalid object name 'dbo.Nope'."], absent=["retake_snapshot"])
    one("any other error on the twin is a variant that does not match", on_twin(original, harness_row(2, "x", "error", error="Divide by zero error encountered."), witness_no), [],
        parts=["does not match it on the twin (results_match error: Divide by zero error encountered.)"], absent=["uncontrolled", "retake_snapshot"])
    one("a twin that differs from its snapshot fails the control", [{"stdout": check_row() + GOOD_RUN},
        {"twin": True, "stdout": check_row(catalog_differences="1", catalog_differences_names="object dbo.Extra added") + original}], None, status="error",
        parts=["the control on the twin could not run", "differs from its snapshot in 1 item: object dbo.Extra added"])
    one("no control_database counts nothing and answers before any call", ok_scenario(), None, status="precondition", calls=0, parts=[fix_test.NO_CONTROL_DATABASE],
        config={"control_database": KeyError})
    use_action = make_action()
    use_action["payload"]["variants"][1]["variant_sql"] = "USE [CopyDb]; SELECT p.Id FROM dbo.Posts AS p;"
    one("a variant of the agents with USE is still refused", ok_scenario(), None, status="precondition", calls=0, parts=["has USE"], action=use_action)
    wrapped = make_action()
    for variant, body in zip(wrapped["payload"]["variants"], ("SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > @p1", "SELECT x.Id FROM dbo.Posts AS x WHERE x.Score > @p1",
                                                               "SELECT TOP (1) q.Id FROM dbo.Posts AS q")):
        variant["variant_sql"] = wrapped_394(body)
    fake, out = one("a wrapped original and its wrapped variant pass on both databases", ok_scenario(), [2], action=wrapped)
    if not any(text.startswith("USE [CopyDb]; EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > @p1'") for text in decoded_batch_texts(fake.calls()[1]["batch"])):
        problems.append("the witness of a wrapped original does not hold USE in front of the whole wrapper")
    return problems


def problems_wrapped_394():
    """#394: a text of the exact shape of the call of sp_executesql that morning-check writes for a parameterized query is read as its body, for the original
    and for each variant. A variant must be wrapped as the original is, with the original's parameter list and values, and every check of a variant reads
    its body against the body of the original. Any other text with EXEC, EXECUTE or sp_executesql stays dynamic SQL."""
    problems = []
    body = "SELECT TOP (50) p.Id, p.Score FROM dbo.Posts AS p WHERE p.Score > @p1 AND p.Title <> @p2 ORDER BY p.Score DESC, p.Id"
    rewrite = "SELECT TOP (40) p.Id, p.Score FROM dbo.Posts AS p WHERE p.Score > @p1 AND p.Title <> @p2 ORDER BY p.Score DESC, p.Id"
    rewrite_two = "SELECT TOP (50) x.Id, x.Score FROM dbo.Posts AS x WHERE x.Score > @p1 AND x.Title <> @p2 ORDER BY x.Score DESC, x.Id"
    original = wrapped_394(body)
    tail = wrapped_394("")[len(WRAPPER_HEAD_394):]
    many_parameters = "@p1 int, @p2 nvarchar(20), @p3 int, @p4 varbinary(8), @p5 money, @p6 float, @p7 uniqueidentifier"
    many_values = ("@p1 = 5, @p2 = N'a'', N''b; c', @p3 = NULL, @p4 = 0x1F, @p5 = $1.50, @p6 = -3.5e+2, "
                   "@p7 = {guid'6F9619FF-8B86-D011-B42D-00C04FC964FF'}")
    many = wrapped_394(body, many_parameters, many_values)
    in_list = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + ", ".join(str(100 + i) for i in range(1, 13)) + ")"
    # the texts of the rules of #392 (the routes, and the weight of a double-quoted text), as the cases of problems_variant_reads_390 have them, wrapped
    plain_body = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > @p1 AND p.Title <> @p2;"
    plain = wrapped_394(plain_body)
    qi_original = "SET QUOTED_IDENTIFIER OFF; " + plain_body
    xml_original = "SELECT STUFF((SELECT N',' + CONVERT(nvarchar(20), p.Id) FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 FOR XML PATH(N'')), 1, 1, N'') AS ids;"
    json_proof = ("SELECT OwnerUserId = CONVERT(integer, NULLIF(LEFT(k.[key], CHARINDEX(':', k.[key]) - 1), '')), n = CONVERT(bigint, STUFF(k.[key], 1, CHARINDEX(':', k.[key]), '')) "
                  "FROM OPENJSON((SELECT TOP (1) p.Id AS [1:10], p.Id AS [2:17] FROM dbo.Posts AS p FOR JSON PATH, WITHOUT_ARRAY_WRAPPER)) AS k;")
    dq_rows = "[" + ",".join(f"[{i},{i * 10}]" for i in range(1, 52)) + "]"
    dq_count = -(-len(dq_rows) // 10) + 4  # the text, the strings '$[0]' and '$[1]', and the numbers of 1/0

    def dq_proof(setting):
        return (setting + '; SELECT OwnerUserId = j.c1, n = j.c2 FROM OPENJSON("' + dq_rows + "\") WITH (c1 integer '$[0]', c2 bigint '$[1]') AS j "
                "WHERE EXISTS (SELECT 1/0 FROM dbo.Posts AS p);")

    # (label, original, texts, reasons that must be there, whether they are the whole list)
    cases = [
        ("two wrapped variants of a wrapped original", original, [wrapped_394(rewrite), wrapped_394(rewrite_two)], [], True),
        ("a wrapped original with every form of value, and a wrapped variant with the same values", many,
         [wrapped_394(rewrite, many_parameters, many_values)], [], True),
        ("other values", original, [wrapped_394(rewrite, values="@p1 = 6, @p2 = N'it''s; x'")], [WRAPPER_VALUES_REASON_394], True),
        ("another parameter list", original, [wrapped_394(rewrite, parameters="@p1 bigint, @p2 nvarchar(20)")], [WRAPPER_LIST_394], True),
        ("a second EXEC inside the body", original, [wrapped_394(rewrite + ";\nEXEC ('SELECT 1')")], [DYNAMIC_REASON], False),
        ("a body that reads an object that the body of the original does not name", original,
         [wrapped_394("SELECT p.Id FROM dbo.Posts AS p JOIN dbo.cheat_scores AS o ON o.c1 = p.Id WHERE p.Score > @p1 AND p.Title <> @p2")],
         [unnamed_reason("dbo.cheat_scores")], True),
        ("a body that reads none of the objects of the original's body", original,
         [wrapped_394("SELECT t.Id, t.Score FROM (VALUES (1, 10), (2, 20), (3, 30)) AS t (Id, Score)")], [GUARD_390], True),
        ("a body that holds more literals than the original's body plus 10", original, [wrapped_394(in_list)], [margin_390(12, 1)], True),
        ("a body that cannot be cut", original, [wrapped_394("SELECT [p.Id FROM dbo.Posts AS p")], [UNREADABLE_REASON], True),
        ("an original whose body cannot be cut", wrapped_394("SELECT p.Id FROM dbo.Posts AS p WHERE p.CreationDate > {d '2013-01-01'}"),
         [wrapped_394(rewrite)], [UNREADABLE_390], True),
        ("an unwrapped variant of a wrapped original", original, [rewrite], [WRAPPER_SHAPE_394], True),
        ("a body with a lone quote that ends the string early", original,
         [WRAPPER_HEAD_394 + "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = 'x' AND p.Score > @p1 AND p.Title <> @p2" + tail], [WRAPPER_SHAPE_394], False),
        ("a second statement after the ;", original, [wrapped_394(rewrite) + " SELECT 1"], [WRAPPER_SHAPE_394], False),
        ("a comment after the ;", original, [wrapped_394(rewrite) + " -- x"], [WRAPPER_SHAPE_394], False),
        ("a space after the ;", original, [wrapped_394(rewrite) + " "], [WRAPPER_SHAPE_394], False),
        ("a backslash directly before a line break in the body", original, [wrapped_394(rewrite.replace("Posts AS p", "Posts\\\nAS p"))],
         [WRAPPER_SHAPE_394], False),
        ("a wrapped variant of an unwrapped original", UNNAMED_ORIGINAL, [wrapped_394("SELECT TOP (50) p.Id, p.Score FROM dbo.Posts AS p ORDER BY p.Score DESC, p.Id")],
         [DYNAMIC_REASON], False),
        ("a wrapped variant of an original with a trailing space", original + " ", [wrapped_394(rewrite)], [DYNAMIC_REASON], False),
        # the rules of #392 read the body as well: the whole wrapped text holds the body as one string, so no route and no double-quoted text is seen in it
        ("FOR JSON in the body of a variant, and none in the body of the original", plain, [wrapped_394(json_proof)], [route_390("FOR JSON")], True),
        ("SET QUOTED_IDENTIFIER OFF in the body of a variant turns a double-quoted text into rows", plain, [wrapped_394(dq_proof("SET QUOTED_IDENTIFIER OFF"))],
         [margin_390(dq_count, 0), route_390("QUOTED_IDENTIFIER")], True),
        ("SET ANSI_DEFAULTS OFF in the body of a variant turns a double-quoted text into rows", plain, [wrapped_394(dq_proof("SET ANSI_DEFAULTS OFF"))],
         [margin_390(dq_count, 0), route_390("ANSI_DEFAULTS")], True),
        ("a body with FOR XML PATH, and a variant body that keeps it", wrapped_394(xml_original), [wrapped_394(xml_original.replace("FOR XML", "ORDER BY p.Id FOR XML"))], [], True),
        ("a wrapped original with SET QUOTED_IDENTIFIER OFF lets its variant keep it, and the rows in a double-quoted text are refused by the weight",
         wrapped_394(qi_original), [wrapped_394(dq_proof("SET QUOTED_IDENTIFIER OFF"))], [margin_390(dq_count, 0)], True),
        ("a wrapped original with SET QUOTED_IDENTIFIER OFF weighs the double-quoted text of a variant that has no SET", wrapped_394(qi_original),
         [wrapped_394(dq_proof("SET NOCOUNT ON"))], [margin_390(dq_count, 0)], True),
        ("a wrapped variant with a short double-quoted alias and neither word", plain, [wrapped_394(plain_body.replace("p.Id", 'p.Id AS "alias"', 1))], [], True),
    ]
    for label, first, texts, want, exact in cases:
        reasons = reasons_of_texts_394(first, *texts)
        if exact and reasons != want:
            problems.append(f"{label} gave {reasons}")
        elif not exact and not (reasons and all(w in reasons for w in want)):
            problems.append(f"{label} gave {reasons}")
        if first == UNNAMED_ORIGINAL or first.endswith(" "):
            if any("in the shape of the original" in r for r in reasons):
                problems.append(f"{label} is read against a wrapper, and the original has none: {reasons}")
    return problems


def planted_function(name, old, new, missing_ok=False):
    """A plant of a line inside the function `name` of fix_test.py: the module compiled again from its file with `old` (which must occur once in the
    file) made `new`, and that function of it. With missing_ok, a file that no longer has `old` gives the function as it is: the revert of the fix
    that the plant stands for has been made, so the plant is already in effect, and the case that names it must be red on its own (#514)."""
    with open(fix_test.__file__, encoding="utf-8") as f:
        source = f.read()
    if missing_ok and source.count(old) == 0:
        return getattr(fix_test, name)
    if source.count(old) != 1:
        raise AssertionError(f"the plant text occurs {source.count(old)} times in fix_test.py: {old!r}")
    names = dict(vars(fix_test))
    exec(compile(source.replace(old, new), fix_test.__file__, "exec"), names)
    return names[name]


def run_sqlcmd_without_cap(command, env, timeout):
    """The defect (#476): the output of sqlcmd is read whole, with no cap."""
    return fix_test.subprocess.run(command, env=env, capture_output=True, timeout=timeout)


CHECKS = [problems_ok_run_and_batch, problems_no_match, problems_row_counts, problems_error_message_cap, problems_result_columns,
          problems_nulls, problems_target, problems_hash, problems_rights, problems_claim,
          problems_parse, problems_result_sets, problems_harness_errors, problems_unnamed_reads, problems_variant_reads_390, problems_wrapped_394, problems_control_395, problems_statuses, problems_password_is_not_printed, problems_input,
          problems_approval, problems_input_keys, problems_result_dir, problems_stored_result, problems_settings_file,
          problems_check_text, problems_gate_text, problems_catalog_compare, problems_time_limits, problems_output_over_the_cap, problems_output_cap_is_exact, problems_reader_wait_is_limited, problems_time_limit_keeps_the_partial_output,
          problems_openssl_that_cannot_run, problems_object_text,
          problems_input_limits, problems_home_in_settings, problems_install_plants_match_the_text, problems_install_hidden_check_rights,
          problems_install_stops_at_an_error, problems_install_doubles_each_percent, problems_no_level_110_forms, problems_install_twin, problems_install_twin_reads_a_table_once, problems_install_truncates_by_the_catalog, problems_install_reads_generated_always_in_dynamic_sql, problems_install_twin_overflow, problems_install_master_rights, problems_install_refuses_an_unset_password, problems_restore_sets_both_options, problems_harness_options_reasons, problems_each_harness_case_fails_with_the_one_reason_and_runs_nothing,
          problems_long_check_values, problems_long_check_value_at_the_limit,
          problems_result_dir_characters, problems_key_reader_minimum_size,
          problems_key_reader_one_block, problems_key_reader_number_sizes]


def problems_of(check):
    try:
        return [f"{check.__name__}: {p}" for p in check()]
    except FoundProblem as found:  # a planted run: the case stopped at its first problem
        return [f"{check.__name__}: {found.args[0]}"]
    except Exception as problem:  # a defect that crashes a check is found too
        return [f"{check.__name__} crashed: {problem.__class__.__name__}: {problem}"]


UNPLANTED = []


def all_problems():
    """The problems of every case on the step as it is. One run, shared by every test that reads it."""
    if not UNPLANTED:
        UNPLANTED.append([found for check in CHECKS for found in problems_of(check)])
    return UNPLANTED[0]


def case_problems(name):
    """The problems of the one case that must catch a planted defect: the defect counts as caught when this case finds one."""
    Problems.stop_at_first = True
    try:
        return [found for check in CHECKS if check.__name__ == name for found in problems_of(check)]
    finally:
        Problems.stop_at_first = False


# ---- planted defects: each breaks one rule of fix_test.py ----

def without_check(position):
    return tuple(c if i != position else (lambda values, config: []) for i, c in enumerate(fix_test.RIGHTS_CHECKS))


REAL_RUN_SQLCMD = fix_test.run_sqlcmd
REAL_CHECK_REASONS = fix_test.check_reasons
REAL_QUERY_TIMEOUT = fix_test.QUERY_TIMEOUT
OLD_QUERY_TIMEOUT = re.compile(r"(?i)(?<!login )timeout expired")  # before #63 N11: the words anywhere in the text
REAL_KILLED = fix_test.killed_client
REAL_ROW_REASONS = fix_test.row_reasons


def killed_client_without_output(problem, seconds, password):
    """The defect: what the killed client printed before the kill is dropped, so a failed check is never in view."""
    return fix_test.CallFailed(f"sqlcmd did not finish in {seconds} seconds")


def killed_client_released_when(pattern):
    """The defect: a client that the step killed counts as never logged in when its stderr has the pattern, and the claim is released."""
    def killed(problem, seconds, password):
        said = problem.stderr if isinstance(problem.stderr, bytes) else b""
        if pattern.search(said.decode("utf-8", "replace")):
            return fix_test.Unreached(f"sqlcmd did not finish in {seconds} seconds")
        return REAL_KILLED(problem, seconds, password)
    return killed


def row_reasons_with_both(variants):
    """The defect: a yes row with another count and a missing or extra row gets both reasons."""
    reasons = REAL_ROW_REASONS(variants)
    original = fix_test.original_of(variants)
    if original["result_rows"]:
        for v in variants:
            if v["results_match"] == "yes" and not fix_test.row_count_matches(v, original) and not fix_test.has_no_difference(v):
                reasons.append(f"variant {v['variant_id']} has results_match yes but missing_rows {v['missing_rows']} and extra_rows {v['extra_rows']}, "
                               "so it is not counted as matching")
    return reasons


def check_ids_by_set(variants, expected_ids):
    """The defect: a variant_id that comes twice is the same as once."""
    if {v["variant_id"] for v in variants} != set(expected_ids):
        raise ValueError("the harness returned rows for other variants than the ones it was given")


def verify_passing_a_dead_openssl(signing_input, signature, key_path):
    """The defect: an openssl that cannot start or runs out of time passes the signature."""
    try:
        fix_test.run_openssl(["openssl"])
    except (subprocess.TimeoutExpired, OSError):
        return []
    return REAL_VERIFY(signing_input, signature, key_path)
REAL_VERIFY = fix_test.verify_signature
REAL_RUN = fix_test.run
REAL_BATCH = fix_test.build_run_batch
REAL_ARGUMENTS = fix_test.sqlcmd_arguments
REAL_GATE = fix_test.build_gate
REAL_CHECKS = fix_test.build_checks
FLUSH = "RAISERROR(N'', 0, 1) WITH NOWAIT;\n\n"
# The text of a network error, which is not the login timeout line (#104 finding 1, part b)
NETWORK_ERROR = re.compile(r"(?i)network-related|could not open a connection|tcp provider|named pipes provider|dial tcp|i/o timeout|unable to open tcp")
REAL_ROW_WIDTH = fix_test.check_row_width
REAL_CHECK_RIGHTS = fix_test.check_rights
REAL_PARSE_VARIANTS = fix_test.parse_variants
REAL_CHECK_TOKEN = fix_test.check_token
REAL_READ_PASSWORD = fix_test.read_password
REAL_CHECK_INPUT = fix_test.check_input
WANTED = {name: want for name, _, want in fix_test.CHECKS}


def quoting_batch(payload, config, other=None):
    """The defect: the variants go into the batch as quoted text, so a quote or a GO in one can change the batch."""
    rows = ",\n".join(f"({v['variant_id']}, N'{v['variant_name']}', N'{v['variant_sql']}')" for v in payload["variants"])
    return REAL_BATCH(payload, config, other).split("INSERT")[0] + f"INSERT #variants VALUES\n{rows};\n" + "BEGIN TRY\n    EXECUTE dbo.sp_CompareQueryVariants @runs = 3, @result_columns = NULL;\nEND TRY\nBEGIN CATCH\n    SELECT 'FIXTEST_ERROR', ERROR_NUMBER(), ERROR_SEVERITY(), ERROR_MESSAGE();\nEND CATCH;\n"


def run_sqlcmd_without_timeout(command, env, timeout):
    return fix_test.subprocess.run(command, env=env, capture_output=True)


def without_flag(flag, with_value=False):
    def arguments(exe, config, path):
        args = REAL_ARGUMENTS(exe, config, path)
        if with_value:
            del args[args.index(flag):args.index(flag) + 2]
            return args
        return [a for a in args if a != flag]
    return arguments


def quoting_columns_batch(payload, config, other=None):
    """The defect: result_columns goes into the batch as quoted text."""
    columns = payload.get("result_columns")
    batch = REAL_BATCH(payload, config, other)
    return batch.replace("CONVERT(nvarchar(max), 0x" + fix_test.hex_of(columns) + ")", "N'" + columns.encode("ascii", "replace").decode() + "'") if columns else batch


class AnyKey:
    """The defect: every key of the input is a key that the step takes."""

    def __contains__(self, key):
        return True


class Anything:
    """The defect: every algorithm in a token header is RS256."""

    def __eq__(self, other):
        return True

    __hash__ = None




def run_with_the_input_folder(document, settings):
    """The defect: the result folder is the one that the input names, so the claim is new for each folder."""
    document = dict(document)
    folder = document.pop("result_dir", None)
    return REAL_RUN(document, dict(settings, result_dir=folder or settings.get("result_dir")))


REAL_UNUSABLE_CHARACTER_REASON = fix_test.unusable_character_reason


def refuses_a_nul_never(text):
    """The defect (#158): the NUL test is gone, so a NUL is not refused."""
    return REAL_UNUSABLE_CHARACTER_REASON(text.replace("\x00", ""))


def refuses_a_bad_result_dir_after_the_claim(document, settings):
    """The defect (#158): the folder is refused after the step has claimed and run, not before. The step runs with the folder as it
    is with the bad characters made into underscores, and the refusal replaces its answer."""
    reason = REAL_UNUSABLE_CHARACTER_REASON(settings["result_dir"])
    if reason is None:
        return REAL_RUN(document, settings)
    REAL_RUN(document, dict(settings, result_dir=re.sub("[" + "\x00" + "\ud800-\udfff]", "_", settings["result_dir"])))
    return fix_test.fail("precondition", [reason])


LONG_AGO = fix_test.datetime(2000, 1, 1, tzinfo=fix_test.timezone.utc)
AT_IMPORT = fix_test.datetime.now(fix_test.timezone.utc)  # what a clock read at import would hold


REAL_CATALOG_COMPARE = fix_test.catalog_compare
REAL_BUILD_CATALOG_AFTER = fix_test.build_catalog_after
REAL_PARSE_VARIANTS = fix_test.parse_variants


def compare_replacing(old, new):
    """The defect: the T-SQL of the compare of the catalog has `old` changed to `new`, in the compare before the variants and in the one after them."""
    return lambda tag: REAL_CATALOG_COMPARE(tag).replace(old, new)


def compare_without_the_before(tag):
    """The defect: the compare before the variants is not in the batch."""
    return "" if tag == "" else REAL_CATALOG_COMPARE(tag)


def parse_variants_without_the_catalog_row(stdout, names):
    """The defect: a FIXTEST_CATALOG row is not read."""
    return REAL_PARSE_VARIANTS("\n".join(line for line in stdout.splitlines() if not line.startswith("FIXTEST_CATALOG")), names)


def checks_wanting_nothing_of(column):
    """The defect: the gate does not ask for the wanted value of one column."""
    return tuple((c, sql, None if c == column else want) for c, sql, want in fix_test.CHECKS)


def checks_replacing(names, old, new):
    """The defect: the T-SQL of the named checks has `old` changed to `new`."""
    names = (names,) if isinstance(names, str) else names
    return tuple((c, sql.replace(old, new), w) if c in names else (c, sql, w) for c, sql, w in fix_test.CHECKS)


def counts_as_match_without(skipped):
    """The defect: the rule for a matching variant leaves one of its parts out (#384 D5)."""
    def counts(variant, original):
        parts = {"results_match": variant["results_match"] == "yes", "types_match": variant["types_match"] == "yes",
                 "control_caught": variant["control_caught"] == "yes", "counts_differ": variant["counts_differ"] == 0,
                 "row_count": fix_test.row_count_matches(variant, original), "difference": fix_test.has_no_difference(variant)}
        return all(value for name, value in parts.items() if name != skipped)
    return counts


def counts_order_differs_as_match(variant, original):
    """The defect: an order differs row counts as matching when its rows are the same (#384 round 2, F1)."""
    return (variant["results_match"] in ("yes", "order differs") and variant["types_match"] == "yes" and variant["control_caught"] == "yes"
            and fix_test.row_count_matches(variant, original) and fix_test.has_no_difference(variant) and variant["counts_differ"] == 0)


def counts_types_differ_as_match(variant, original):
    """The defect: a types differ row counts as matching when its rows are the same (#384 D5)."""
    return (variant["results_match"] in ("yes", "types differ") and variant["control_caught"] == "yes"
            and fix_test.row_count_matches(variant, original) and fix_test.has_no_difference(variant) and variant["counts_differ"] == 0)


def row_reasons_without(piece):
    """The defect: the reasons of the real function, less the ones that hold `piece` (#384 D5)."""
    return lambda variants: [reason for reason in REAL_ROW_REASONS(variants) if piece not in reason]


def parse_variants_keeping_the_end(stdout, names):
    """P15: an error_message is cut to its last 300 characters, not its first 300."""
    with mock.patch.object(fix_test, "ERROR_MESSAGE_LIMIT", 10 ** 6):
        variants, error = REAL_PARSE_VARIANTS(stdout, names)
    for variant in variants or []:
        if variant["error_message"] is not None:
            variant["error_message"] = variant["error_message"][-300:]
    return variants, error


def check_token_without_the_home_folder(token, request_id, action, settings):
    """T4: the approver's key is read from the path as written, so a ~ is not the home folder."""
    with mock.patch.object(fix_test.os.path, "expanduser", lambda path: path):
        return REAL_CHECK_TOKEN(token, request_id, action, settings)


def read_password_without_the_home_folder(settings):
    """#97 item 5: the password file is read from the path as written, so a ~ is not the home folder."""
    with mock.patch.object(fix_test.os.path, "expanduser", lambda path: path):
        return REAL_READ_PASSWORD(settings)


def check_input_with_the_cap_on_stripped_text(document):
    """#97 item 3: the result_columns cap is read after strip, so padding is not counted."""
    unpadded = copy.deepcopy(document)
    payload = (unpadded.get("action") or {}).get("payload") or {}
    if isinstance(payload.get("result_columns"), str) and payload["result_columns"].strip():
        payload["result_columns"] = payload["result_columns"].strip()
    # The action that comes back is the original one: the copy has other text, and its hash would not match payload_hash, so the plant
    # would be caught by the hash check and not by the cap (field-2 finding 3).
    reasons, run_key, request_id, _ = REAL_CHECK_INPUT(unpadded)
    return reasons, run_key, request_id, REAL_CHECK_INPUT(document)[3]


def objects_replacing(old, new):
    """The defect: the T-SQL that finds the objects has `old` changed to `new`. The old text must be there, or the plant plants nothing."""
    assert old in fix_test.OBJECT_MATCHES, old
    return fix_test.OBJECT_MATCHES.replace(old, new)


HARNESS_EXCLUSION = "o.object_id <> ISNULL(OBJECT_ID(N'master.dbo.sp_CompareQueryVariants'), 0)"
COLUMN_TEST = "AND   HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'UPDATE', c.name, N'COLUMN') = 1"


def objects_without_column_grants():
    text = fix_test.OBJECT_MATCHES
    return text[:text.index("    OR EXISTS")] + text[text.index("       )\n", text.index("    OR EXISTS")) + len("       )\n"):]



# #386: the real functions that a plant of the check of the objects that a variant reads wraps, taken before the plants are made.
REAL_UNNAMED_READS = fix_test.unnamed_object_reads
REAL_READ_OBJECT_NAME = fix_test.read_object_name
REAL_OWN_OR_BUILT_IN = fix_test.own_or_built_in
REAL_INNER_WORD_ALLOWED = fix_test.inner_word_allowed
REAL_SQL_TOKENS = fix_test.sql_tokens


def unnamed_reads_without(part):
    """The real check, with the refusals of the names that hold `part` left out, so that one route of #386 is open."""
    return lambda sql, original: [(w, why) for w, why in REAL_UNNAMED_READS(sql, original) if part not in w]


def read_object_name_with_no_unclear(tokens, at):
    parts, unclear, end = REAL_READ_OBJECT_NAME(tokens, at)
    return parts, False, end


def object_key_with(fold, ascii_only=True):
    def key(parts):
        names = ["" if part is None else fix_test.unquote_part(part[0], part[1]) for part in parts]
        if ascii_only and any(not name.isascii() for name in names):
            return None
        names = [fold(name) for name in names]
        if len(names) == 1 and not names[0].startswith("#"):
            names.insert(0, "dbo")
        return tuple(names)
    return key


def sql_tokens_with_no_refusal(sql):
    return REAL_SQL_TOKENS(sql) or []


REAL_COMMENT_END = fix_test.comment_end
REAL_ENDS_FROM_LIST = fix_test.ends_from_list
REAL_FOLLOWS_SET_OPERATOR = fix_test.follows_set_operator


def token_pattern_with(old, new):
    """SQL_TOKEN with `old` (which occurs once in its pattern) made `new`: one rule of the cut taken out, so that one route of #386 is open."""
    pattern = fix_test.SQL_TOKEN.pattern
    assert pattern.count(old) == 1, f"the plant text occurs {pattern.count(old)} times in SQL_TOKEN: {old!r}"
    return re.compile(pattern.replace(old, new), re.S)


def comment_end_at_the_first_close(sql, start):
    at = sql.find("*/", start + 2)
    return None if at < 0 else at + 2


DEFECTS = [
    ("no minimum size for the approver's RSA key (#305)", "RSA_MIN_BITS", 0, "problems_key_reader_minimum_size"),
    ("a minimum size for the approver's RSA key one bit short (#305)", "RSA_MIN_BITS", 2047, "problems_key_reader_minimum_size"),
    ("a key file of two PEM blocks is read, as its first PUBLIC KEY block (#304)", "pem_block_count", lambda pem: 1,
     "problems_key_reader_one_block"),
    ("P4: the -----END texts are counted, so a private key block with no END line is read (PR 315 review)", "pem_block_count",
     lambda pem: pem.count(b"-----END"), "problems_key_reader_one_block"),
    ("P6: a -----BEGIN is counted only at the start of a line, so a key file with a UTF-8 BOM is refused (PR 315 review)",
     "pem_block_count", lambda pem: sum(line.startswith(b"-----BEGIN") for line in pem.splitlines()), "problems_key_reader_one_block"),
    ("a key file of two PEM blocks is refused with the reason of a file that is not read (#325)", "rsa_key_size",
     planted_reader("        return None, None, [KEY_MANY_BLOCKS]\n", "        return None, None, [KEY_NOT_READ]\n"), "problems_key_reader_one_block"),
    ("an exponent of more than 64 bits is read (PR 308 review)", "RSA_MAX_EXPONENT_BITS", 4096, "problems_key_reader_number_sizes"),
    ("a modulus of more than 16384 bits is read (PR 308 review)", "RSA_MAX_BITS", 1 << 20, "problems_key_reader_number_sizes"),
    ("B2: the size in bytes rounded down (PR 308 review)", "rsa_key_size",
     planted_reader("return (bits + 7) // 8, match", "return bits // 8, match"), "problems_key_reader_number_sizes"),
    ("S10: the minimum on the DER bytes less one sign byte (PR 308 review)", "rsa_key_size",
     planted_reader("    if bits < RSA_MIN_BITS:\n", "    if 8 * (len(modulus) - 1) < RSA_MIN_BITS:\n"), "problems_key_reader_number_sizes"),
    ("the batch does not hash #variants", "VARIANTS_HASH", "0x"),
    ("no gate before the INSERT: the variants run whatever the checks say", "build_gate", lambda: ""),
    ("the gate leaves out the last check", "build_gate", lambda: REAL_GATE().replace("\n    AND   c.master_changing_rights = 0", "")),
    ("no check that payload_hash is the hash of the action", "check_hash", lambda action, digest: []),
    ("a copy of the hash that escapes non-ASCII text", "payload_hash", lambda action: __import__("hashlib").sha256(
        json.dumps(action, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()),
    ("no check of the action's target text", "check_target_text", lambda action, config: []),
    ("no check of the action's copy", "check_copy", lambda action, config: []),
    ("no check of copy_of", "check_copy_of", lambda action, config: []),
    ("a claim that does not need to be new", "claim", lambda path: os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY)),
    ("the variants go in as quoted text", "build_run_batch", quoting_batch),
    ("the password is given with -P", "sqlcmd_arguments", lambda exe, config, path: REAL_ARGUMENTS(exe, config, path) + ["-P", PASSWORD]),
    ("sqlcmd without -x", "sqlcmd_arguments", lambda exe, config, path: [a for a in REAL_ARGUMENTS(exe, config, path) if a != "-x"]),
    ("the child keeps the SQLCMD variables of the account", "child_environment", lambda password: dict(os.environ, SQLCMDPASSWORD=password)),
    ("the password is not scrubbed from sqlcmd text", "scrub", lambda text, password: text),
    ("continue is true for any ok run", "has_match", lambda variants: True),
    ("a harness refusal is never a refusal", "is_harness_refusal", lambda number, severity, text: False),
    ("a failing original counts as a refusal", "is_harness_refusal", lambda number, severity, text: True),
    ("a short row is accepted", "check_row_width", lambda number, row: None),
    ("rows for other variants are accepted", "check_ids", lambda variants, expected: None),
    ("a login timeout line is not recognised", "LOGIN_TIMEOUT", re.compile("a^")),
    ("a refused login is not recognised", "LOGIN_REFUSED", re.compile("a^")),
    ("the time limit is not used", "run_sqlcmd", run_sqlcmd_without_timeout),
    ("the output of sqlcmd has no cap (#476)", "run_sqlcmd", run_sqlcmd_without_cap, "problems_output_over_the_cap"),
    ("the cap is one byte more than the cap (#514 finding 3)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'room = MAX_OUTPUT_BYTES - state["kept"]', 'room = MAX_OUTPUT_BYTES + 1 - state["kept"]'), "problems_output_cap_is_exact"),
    ("the cap stops at the last byte before it (#514 finding 3)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'room = MAX_OUTPUT_BYTES - state["kept"]', 'room = MAX_OUTPUT_BYTES - 1 - state["kept"]'), "problems_output_cap_is_exact"),
    ("the cap counts only stderr (#514 finding 3, field-2)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'room = MAX_OUTPUT_BYTES - state["kept"]', 'room = MAX_OUTPUT_BYTES - state["kept"] if into is kept["err"] else len(chunk)'), "problems_output_cap_is_exact"),
    ("the cap counts only stdout (#514 finding 3, field-2)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'room = MAX_OUTPUT_BYTES - state["kept"]', 'room = MAX_OUTPUT_BYTES - state["kept"] if into is kept["out"] else len(chunk)'), "problems_output_cap_is_exact"),
    ("sqlcmd is not killed at the cap (#514 finding 3, field-2)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'state["over"] = True\n                        process.kill()', 'state["over"] = True'), "problems_output_cap_is_exact"),
    ("the readers are joined with no limit (#514 finding 4)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'reader.join(max(0.0, until - time.monotonic()))', 'reader.join()'), "problems_reader_wait_is_limited"),
    ("the time limit drops the partial output (#514, field-2 finding 2)", "run_sqlcmd",
     planted_function("run_sqlcmd", 'raise subprocess.TimeoutExpired(command, timeout, output=bytes(kept["out"]), stderr=bytes(kept["err"]))',
                      'raise subprocess.TimeoutExpired(command, timeout, output=None, stderr=bytes(kept["err"]))'), "problems_time_limit_keeps_the_partial_output"),
    ("a token part nested too deep gets a reason of its own, not the decode refusal (#493 item 1)", "read_token",
     planted_function("read_token", "except (ValueError, RecursionError):",
                      'except RecursionError:\n        return None, None, None, ["approval_token has a part nested too deep"]\n    except ValueError:', missing_ok=True), "problems_approval"),
    ("sqlcmd without -k2", "sqlcmd_arguments", without_flag("-k2")),
    ("sqlcmd without -r1", "sqlcmd_arguments", without_flag("-r1")),
    ("sqlcmd without -W", "sqlcmd_arguments", without_flag("-W")),
    ("sqlcmd without -b", "sqlcmd_arguments", without_flag("-b")),
    ("sqlcmd without -t", "sqlcmd_arguments", without_flag("-t", True)),
    ("result_columns goes in as quoted text", "build_run_batch", quoting_columns_batch, "problems_result_columns"),
    ("any severity 11 error is a refusal", "is_harness_refusal", lambda number, severity, text: severity == "11", "problems_harness_errors"),
    ("a call that failed after the checks passed is read as having no check row", "check_reasons", lambda out, config: None, "problems_statuses"),
    ("a call that failed after a failed check is read as having passed it", "check_reasons", lambda out, config: [], "problems_statuses"),
    ("the -t limit on stderr, with exit 0, is not recognised", "QUERY_TIMEOUT", re.compile("a^"), "problems_statuses"),
    ("a bare Timeout expired is a login timeout", "LOGIN_TIMEOUT", re.compile(r"(?i)timeout expired"), "problems_statuses"),
    ("any text on stderr is a login timeout", "LOGIN_TIMEOUT", re.compile("."), "problems_statuses"),
    ("104-1b a network error alone is a login timeout", "LOGIN_TIMEOUT", NETWORK_ERROR, "problems_statuses"),
    ("104-1a a login timeout line is never seen", "never_logged_in", lambda code, err: False, "problems_statuses"),
    ("126-1 a refused-login text counts with an exit code under 0", "login_refused", lambda code, text: fix_test.LOGIN_REFUSED.search(text) is not None, "problems_statuses"),
    ("137-F2-1 a refused-login text counts inside another line", "LOGIN_REFUSED", re.compile(r"(?i)login failed for user|cannot open database"), "problems_statuses"),
    # #154 item 1 (field-1, plants 03, 05b and 06 of PR 147): each kept every case before the cases of a refusal after another line were added
    ("154-03 only the first line of stderr is read for a refused-login text", "LOGIN_REFUSED",
     re.compile(r"(?i)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?(?:login failed for user|cannot open database)"), "problems_statuses"),
    ("154-05b a cannot open database text is not a refused-login text", "LOGIN_REFUSED",
     re.compile(r"(?im)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?(?:login failed for user|cannot open database_x)"), "problems_statuses"),
    ("154-06 a refused-login text may not follow spaces", "LOGIN_REFUSED",
     re.compile(r"(?im)^(?:sqlcmd: error: (?:[^\r\n]*?: )?)?(?:login failed for user|cannot open database)"), "problems_statuses"),
    # #167: the Go sqlcmd's own refusal
    ("167-1 the lead mssql: login error: is not taken", "LOGIN_REFUSED",
     re.compile(r"(?im)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?(?:login failed for user|cannot open database)"), "problems_statuses"),
    ("167-2 any text before the refusal words counts", "LOGIN_REFUSED",
     re.compile(r"(?im)^.*(?:login failed for user|cannot open database)"), "problems_statuses"),
    ("167-3 stdout is never read as a refusal", "refusal_only", lambda code, out: False, "problems_statuses"),
    ("167-4 stdout is a refusal when any line of it is one", "refusal_only",
     lambda code, out: code > 0 and fix_test.LOGIN_REFUSED.search(out) is not None, "problems_statuses"),
    ("167-5 stdout of only refusal lines counts with an exit code under 0", "refusal_only",
     lambda code, out: all(fix_test.LOGIN_REFUSED.match(line) for line in out.splitlines() if line.strip()) and bool(out.strip()), "problems_statuses"),
    ("178-1 stdout is a refusal when its first non-blank line is one", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.splitlines() if l.strip()]) and fix_test.LOGIN_REFUSED.match([l for l in out.splitlines() if l.strip()][0]) is not None,
     "problems_statuses"),
    ("178-2 stdout is a refusal only with exactly two refusal lines", "refusal_only",
     lambda code, out: code > 0 and len([l for l in out.splitlines() if l.strip()]) == 2
     and all(fix_test.LOGIN_REFUSED.match(l) for l in out.splitlines() if l.strip()), "problems_statuses"),
    ("178-3 on stdout only Login failed for user counts", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.splitlines() if l.strip()])
     and all(fix_test.LOGIN_REFUSED.match(l) and "login failed for user" in l.lower() for l in out.splitlines() if l.strip()), "problems_statuses"),
    ("178-5 F1-1 stdout is split at every Unicode line boundary", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.splitlines() if l.strip()])
     and all(fix_test.LOGIN_REFUSED.match(l) for l in out.splitlines() if l.strip()), "problems_statuses"),
    ("178-4 stderr and stdout are joined with no line break", "joined_text", lambda err, out: err + out, "problems_statuses"),
    # #184 (field-2): the code before the change, and the two plants that passed the suite after PR 181
    ("184-1 stdout is read at line feeds only", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.split("\n") if l.strip()]) and all(fix_test.LOGIN_REFUSED.match(l) for l in out.split("\n") if l.strip()),
     "problems_statuses"),
    ("184-N3 stdout is split at CR LF only", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.split("\r\n") if l.strip()]) and all(
         fix_test.LOGIN_REFUSED.match(l) for l in out.split("\r\n") if l.strip()), "problems_statuses"),
    ("184-N4 only empty lines are dropped from stdout, not lines of white space", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.split("\n") if l]) and all(
         fix_test.LOGIN_REFUSED.match(l) for l in [l for l in out.split("\n") if l] + [l for l in out.splitlines() if l]), "problems_statuses"),
    ("188-1 the splitlines reading counts lines of white space", "refusal_only",
     lambda code, out: code > 0 and bool([l for l in out.split("\n") if l.strip()]) and all(
         fix_test.LOGIN_REFUSED.match(l) for l in [l for l in out.split("\n") if l.strip()] + [l for l in out.splitlines() if l]), "problems_statuses"),
    ("126-2 a server error line counts anywhere in a line", "SERVER_ERROR", re.compile(r"\bMsg \d+, Level (?:1[1-9]|2[0-5])\b"), "problems_statuses"),
    ("126-3 a server error line counts only at the start of stderr", "SERVER_ERROR", MatchAtStart(fix_test.SERVER_ERROR), "problems_statuses"),
    ("126-3 rows, a login timeout line and an exit code over 0 release the claim as unreached", "failed_after_rows",
     lambda code, out, err: fix_test.Unreached("the server could not be reached") if code > 0 and fix_test.LOGIN_TIMEOUT.search(err) else fix_test.CallFailed(
         f"sqlcmd failed with exit code {code} after it returned rows", out), "problems_statuses"),
    ("126-3 rows and an exit code under 0 count as a clean end", "ended_cleanly", lambda code: code <= 0, "problems_statuses"),
    ("126-5 a ~ in the middle of a path is another account's home", "names_another_home",
     lambda path: "~" in path and path != "~" and not path.startswith(("~/", "~\\")), "problems_home_in_settings"),
    ("111-4 LOGIN_TIMEOUT has no start anchor, so words before it count", "LOGIN_TIMEOUT", re.compile(r"(?im)login timeout expired\.?[ \t\r]*$"), "problems_statuses"),
    ("111-4 LOGIN_TIMEOUT has no end anchor, so words after it count", "LOGIN_TIMEOUT",
     re.compile(r"(?im)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?login timeout expired"), "problems_statuses"),
    ("104-1a a login timeout line counts with an exit code under 0", "never_logged_in",
     lambda code, err: fix_test.LOGIN_TIMEOUT.search(err) is not None, "problems_statuses"),
    ("a call that may have run the variants releases the claim", "may_have_run", lambda reason: (fix_test.fail("error", [reason]), False), "problems_statuses"),
    ("the check row is not sent to the client before the gate", "build_checks", lambda payload, config, other=None: REAL_CHECKS(payload, config, other).replace(FLUSH, ""),
     "problems_ok_run_and_batch"),
    # #384 D1 to D6: the procedure is in master and is called from the copy, the copy has a DENY of EXECUTE in the database, the matching rule needs every
    # column of the procedure to agree, and each column is read by its own kind
    ("D1 the call names master, so the variants would run in master", "HARNESS_CALL", "master.dbo.sp_CompareQueryVariants", "problems_gate_text"),
    ("D1 the hash is read from the copy, where the definition of a procedure of master is NULL", "CHECKS",
     checks_replacing("harness_unchanged", "master.sys.sql_modules", "sys.sql_modules"), "problems_check_text"),
    ("D1 the hash that is shown is read from the copy", "CHECKS", checks_replacing("harness_sha256", "master.sys.sql_modules", "sys.sql_modules"), "problems_check_text"),
    ("D1 the existence of the procedure is read in the copy", "CHECKS",
     checks_replacing("harness_exists", "N'master.dbo.sp_CompareQueryVariants'", "N'dbo.sp_CompareQueryVariants'"), "problems_check_text"),
    ("D1 the signatures are read in the copy", "CHECKS", checks_replacing("harness_signatures", "master.sys.crypt_properties", "sys.crypt_properties"), "problems_check_text"),
    ("D2 the check of the local object is true for an object", "CHECKS",
     checks_replacing("local_object_absent", "IS NULL THEN 1 ELSE 0", "IS NOT NULL THEN 1 ELSE 0"), "problems_check_text"),
    ("D2 the DENY in the copy is any state", "CHECKS", checks_replacing("deny_execute_in_copy", "dp.state = 'D'", "dp.state = 'G'"), "problems_check_text"),
    ("D2 the DENY in the copy is any user's", "CHECKS",
     checks_replacing("deny_execute_in_copy", "dp.grantee_principal_id = DATABASE_PRINCIPAL_ID()", "dp.grantee_principal_id >= 0"), "problems_check_text"),
    ("D4 the rights on master leave out UPDATE", "CHECKS",
     checks_replacing("master_changing_rights", "ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'UPDATE'), 1)", "0"), "problems_check_text"),
    ("D4 a right that cannot be read counts as not held", "CHECKS",
     checks_replacing("master_changing_rights", "ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'TAKE OWNERSHIP'), 1)",
                      "HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'TAKE OWNERSHIP')"), "problems_check_text"),
    ("D5 a variant is matching whatever its types_match", "counts_as_match", counts_as_match_without("types_match"), "problems_row_counts"),
    ("D5 a variant is matching whatever its control_caught", "counts_as_match", counts_as_match_without("control_caught"), "problems_row_counts"),
    ("D5 a variant is matching whatever its counts_differ", "counts_as_match", counts_as_match_without("counts_differ"), "problems_row_counts"),
    ("D5 a types differ row is matching", "counts_as_match", counts_types_differ_as_match, "problems_row_counts"),
    ("D5 a types differ row gives no reason", "row_reasons", row_reasons_without("types differ ("), "problems_row_counts"),
    ("D5 an untrusted row gives no reason", "row_reasons", row_reasons_without("results_match untrusted"), "problems_row_counts"),
    ("D5 a yes row with counts_differ gives no reason", "row_reasons", row_reasons_without("counts_differ"), "problems_row_counts"),
    ("D5 a yes row with another types_match gives no reason", "row_reasons", row_reasons_without("types_match"), "problems_row_counts"),
    ("D5 a yes row with another control_caught gives no reason", "row_reasons", row_reasons_without("control_caught"), "problems_row_counts"),
    ("D6 missing_rows is read as a decimal", "INTEGER_COLUMNS", ("result_rows", "extra_rows", "counts_differ"), "problems_parse"),
    ("D6 counts_differ is read as a decimal", "INTEGER_COLUMNS", ("result_rows", "missing_rows", "extra_rows"), "problems_parse"),
    ("D6 the cpu and duration columns are not read as numbers", "DECIMAL_COLUMNS", (), "problems_parse"),
    ("D6 duration_vs_original is not read as a number", "DECIMAL_COLUMNS",
     tuple(name for name in fix_test.DECIMAL_COLUMNS if name != "duration_vs_original"), "problems_parse"),
    ("D6 types_match takes any value", "TYPES_MATCH", fix_test.TYPES_MATCH + ("maybe",), "problems_parse"),
    ("D6 control_caught takes any value", "CONTROL_CAUGHT", fix_test.CONTROL_CAUGHT + ("maybe",), "problems_parse"),
    ("D6 types differ is not a result of the harness", "RESULTS_MATCH", tuple(v for v in fix_test.RESULTS_MATCH if v != "types differ"), "problems_row_counts"),
    ("D6 untrusted is not a result of the harness", "RESULTS_MATCH", tuple(v for v in fix_test.RESULTS_MATCH if v != "untrusted"), "problems_row_counts"),
    ("D6 not checked is not a types_match of the harness", "TYPES_MATCH", tuple(v for v in fix_test.TYPES_MATCH if v != "not checked"), "problems_row_counts"),
    ("D6 could not run is not a control_caught of the harness", "CONTROL_CAUGHT", tuple(v for v in fix_test.CONTROL_CAUGHT if v != "could not run"), "problems_row_counts"),
    ("D7 any error 50000 at severity 11 is a refusal, so a failing original releases the claim", "is_harness_refusal",
     lambda number, severity, text: number == "50000" and severity == "11", "problems_harness_errors"),
    ("a variant that names #cqv_ is not refused", "names_harness_temp_table", lambda sql: False, "problems_harness_errors"),
    ("the test for #cqv_ is case sensitive", "names_harness_temp_table", lambda sql: "#cqv_" in sql, "problems_harness_errors"),
    ("an error 229 on the call is the original failing, so the claim stays", "is_execute_denied", lambda number, text: False, "problems_harness_errors"),
    ("an error 229 on any object is read as the denied call", "is_execute_denied", lambda number, text: number == "229", "problems_harness_errors"),
    ("the reason of a changed harness hash has no advice", "HASH_ADVICE", "", "problems_rights"),
    ("a variant with another row count is counted as matching", "row_count_matches", lambda variant, original: True, "problems_row_counts"),
    ("an original with no rows gives no reason", "row_reasons", lambda variants: [], "problems_row_counts"),
    ("error_message is not cut", "ERROR_MESSAGE_LIMIT", 10 ** 6, "problems_error_message_cap"),
    ("run_key may hold a slash", "RUN_KEY", re.compile(r"[A-Za-z0-9._/\\-]{1,80}"), "problems_input"),
    ("runs has no upper bound", "MAX_RUNS", 10 ** 6, "problems_input"),
    ("the number of variants has no cap", "MAX_VARIANTS", 10 ** 6, "problems_input"),
    ("the size of a variant has no cap", "MAX_VARIANT_CHARS", 10 ** 9, "problems_input"),
    ("the signature of the token is not checked", "verify_signature", lambda *args: [], "problems_approval"),
    ("a missing openssl is not a reason", "verify_signature", lambda signing_input, signature, key: [] if fix_test.shutil.which("openssl") is None
     else REAL_VERIFY(signing_input, signature, key), "problems_approval"),
    ("the algorithm of the token header is not checked", "TOKEN_ALGORITHM", Anything(), "problems_approval"),
    ("no check of iss", "check_iss", lambda claims: [], "problems_approval"),
    ("no check of the key owner", "check_key_owner", lambda claims, owner: [], "problems_approval"),
    ("no check of exp", "check_not_expired", lambda claims, now: [], "problems_approval"),
    ("the clock is far in the past", "now_utc", lambda: LONG_AGO, "problems_approval"),
    ("the clock is read once, at import, in place of at the call", "now_utc", lambda: AT_IMPORT, "problems_approval"),
    ("two decisions for the request are accepted", "check_one_entry", lambda entries: [], "problems_approval"),
    ("a reject is accepted", "check_approved", lambda entry: [], "problems_approval"),
    ("the hash in the decision is not compared with the action", "check_entry_is_for_action", lambda entry, action: [], "problems_approval"),
    ("request_id need not be the ID that approval-gate makes", "check_request_id", lambda run_key, request_id, action: [], "problems_approval"),
    ("no check of the token at all", "check_token", lambda token, request_id, action, settings: [], "problems_approval"),
    ("a key of the input that the step does not take is accepted", "INPUT_KEYS", AnyKey(), "problems_input_keys"),
    ("config is a key that the input may carry", "INPUT_KEYS", fix_test.INPUT_KEYS + ("config",), "problems_input_keys"),
    ("result_dir is a key that the input may carry", "INPUT_KEYS", fix_test.INPUT_KEYS + ("result_dir",), "problems_result_dir"),
    ("the result folder is the one that the input names", "run", run_with_the_input_folder, "problems_result_dir"),
    ("a relative result_dir in the settings file is accepted", "is_absolute_folder", lambda path: True, "problems_input"),
    ("the settings file need not have a result_dir", "SETTINGS_TEXT_KEYS", tuple(k for k in fix_test.SETTINGS_TEXT_KEYS if k != "result_dir"), "problems_input"),
    ("a NUL in result_dir is not refused (#158)", "unusable_character_reason", refuses_a_nul_never, "problems_result_dir_characters"),
    ("only a high surrogate in result_dir is refused, so U+DC80 to U+DFFF get through (#158)", "LONE_SURROGATE", re.compile("[\ud800-\udbff]"), "problems_result_dir_characters"),
    ("a result_dir with a NUL or a lone surrogate is refused after the claim and the sqlcmd call (#158)", "run", refuses_a_bad_result_dir_after_the_claim,
     "problems_result_dir_characters"),
    ("a stored file is returned whatever it holds", "stored_differences", lambda stored, base: [], "problems_stored_result"),
    ("the default settings file is in another folder", "default_settings_path", lambda: fix_test.Path("no-such-folder") / "fix-test.json", "problems_settings_file"),
    ("--settings is ignored", "parse_arguments", lambda argv: (fix_test.default_settings_path(), argv[-1]), "problems_settings_file"),
    ("the batch has no SET NOCOUNT ON", "build_run_batch", lambda payload, config, other=None: REAL_BATCH(payload, config, other).replace("SET NOCOUNT ON;\n", "", 1),
     "problems_check_text"),
    ("the sysadmin check asks serveradmin", "CHECKS", checks_replacing("is_sysadmin", "N'sysadmin'", "N'serveradmin'"), "problems_check_text"),
    ("the marker checks count a property on any object", "CHECKS",
     checks_replacing(("marker_present", "marker_matches"), "ep.class = 0", "ep.class >= 0"), "problems_check_text"),
    ("the ddladmin check asks db_denydatawriter", "CHECKS", checks_replacing("is_db_ddladmin", "N'db_ddladmin'", "N'db_denydatawriter'"), "problems_check_text"),
    ("the database allow list also allows EXECUTE", "CHECKS",
     checks_replacing("database_permissions_extra", "N'SELECT'", "N'SELECT', N'EXECUTE'"), "problems_check_text"),
    ("the database allow list leaves VIEW DEFINITION out, so the grant of install.sql is a refusal of every run (#391)", "CHECKS",
     checks_replacing("database_permissions_extra", "N'VIEW DEFINITION', ", ""), "problems_check_text"),
    ("the database allow list leaves VIEW SECURITY DEFINITION out, so a server of 2022 or later refuses the grant of install.sql (#391)", "CHECKS",
     checks_replacing("database_permissions_extra", "N'VIEW SECURITY DEFINITION', ", ""), "problems_check_text"),
    ("the database allow list leaves VIEW PERFORMANCE DEFINITION out, so a server of 2022 or later refuses the grant of install.sql (#391)", "CHECKS",
     checks_replacing("database_permissions_extra", "N'VIEW PERFORMANCE DEFINITION', ", ""), "problems_check_text"),
    ("the object count leaves out UPDATE", "OBJECT_MATCHES",
     fix_test.OBJECT_MATCHES.replace("\n        OR HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'UPDATE') = 1", ""), "problems_check_text"),
    ("the schema count leaves out UPDATE", "CHECKS",
     checks_replacing("schemas_with_changing_rights", "\n        OR HAS_PERMS_BY_NAME(QUOTENAME(s.name), N'SCHEMA', N'UPDATE') = 1", ""), "problems_check_text"),
    ("the object count leaves out a column grant of UPDATE", "OBJECT_MATCHES", objects_without_column_grants(), "problems_check_text"),
    ("the names of the check row ask the objects again", "CHECKS",
     checks_replacing("objects_with_changing_rights_names", "FROM #fix_test_objects AS m",
                      "FROM sys.objects AS m WHERE HAS_PERMS_BY_NAME(QUOTENAME(m.name), N'OBJECT', N'EXECUTE') = 1 AND 1 = 0", ), "problems_check_text"),
    ("the objects are found after the check row", "build_checks",
     lambda payload, config, other=None: REAL_CHECKS(payload, config, other).replace(fix_test.OBJECT_MATCHES, "") + fix_test.OBJECT_MATCHES, "problems_check_text"),
    ("the gate joins the checks with OR", "build_gate", lambda: REAL_GATE().replace("\n    AND   ", "\n    OR    "), "problems_gate_text"),
    ("the tamper test compares #variants with itself", "build_run_batch",
     lambda payload, config, other=None: REAL_BATCH(payload, config, other).replace("<> ISNULL(@variants_hash, 0x)", f"<> ISNULL({fix_test.VARIANTS_HASH}, 0x)"), "problems_gate_text"),
    # #63: the limits of sqlcmd, the status of a call that ends after the check row, and the cases of N10 (c1, c2, c6, c7, c9, c10)
    ("P6 check_reasons sees no check row when harness rows follow it", "check_reasons",
     lambda out, config: None if len([line for line in out.splitlines() if line.strip()]) > 1 else REAL_CHECK_REASONS(out, config), "problems_time_limits"),
    ("P8 the step stops sqlcmd at the -t value", "run_sqlcmd",
     lambda command, env, timeout: REAL_RUN_SQLCMD(command, env, int(command[command.index("-t") + 1])), "problems_time_limits"),
    ("the -t value leaves the login's seconds out of the margin", "query_timeout", lambda config: fix_test.timeout_of(config) - 5, "problems_time_limits"),
    ("P22 a refusal is error 50000 at any severity", "is_harness_refusal", lambda number, severity, text: number == "50000", "problems_harness_errors"),
    ("T1 an openssl that cannot start or runs out of time passes the signature", "verify_signature", verify_passing_a_dead_openssl,
     "problems_openssl_that_cannot_run"),
    ("Q3 the -t text is also looked for on stdout", "stopped_at_time_limit",
     lambda out, err: OLD_QUERY_TIMEOUT.search(err + "\n" + out) is not None, "problems_time_limits"),
    ("Q7 a killed client loses the check row that it printed", "killed_client", killed_client_without_output, "problems_time_limits"),
    ("N11 a killed client that shows a network error is released as unreached", "killed_client", killed_client_released_when(NETWORK_ERROR), "problems_time_limits"),
    ("104-1c a killed client with a login timeout line is released as unreached", "killed_client",
     killed_client_released_when(fix_test.LOGIN_TIMEOUT), "problems_statuses"),
    ("104-1c a killed client with a network error and no check row is released as unreached", "killed_client",
     killed_client_released_when(NETWORK_ERROR), "problems_statuses"),
    ("N11 the -t text counts anywhere in stderr", "QUERY_TIMEOUT", OLD_QUERY_TIMEOUT, "problems_time_limits"),
    ("97-6 the -t line is also found when text comes before it", "QUERY_TIMEOUT",
     re.compile(REAL_QUERY_TIMEOUT.pattern.replace("^[ \\t]*", "", 1), REAL_QUERY_TIMEOUT.flags), "problems_time_limits"),
    ("97-6 the -t line is also found when text comes after it", "QUERY_TIMEOUT",
     re.compile(REAL_QUERY_TIMEOUT.pattern.replace("\\.?[ \\t\\r]*$", "", 1), REAL_QUERY_TIMEOUT.flags), "problems_time_limits"),
    ("97-7 a stderr of only a CRLF counts as text", "failed_before_the_checks",
     lambda code, out, err: code > 0 and bool(err.strip("\n")) and not fix_test.stopped_at_time_limit(out, err), "problems_statuses"),
    ("97-6 the -t line is read on the first line of stderr only", "QUERY_TIMEOUT",
     re.compile(REAL_QUERY_TIMEOUT.pattern.replace("(?im)", "(?i)")), "problems_time_limits"),
    ("97-4 a ~ before a backslash is another account's home", "names_another_home",
     lambda path: path.startswith("~") and len(path) > 1 and path[1] != "/", "problems_home_in_settings"),
    ("97-4 only a name that starts with a letter is another account's home", "names_another_home",
     lambda path: path.startswith("~") and len(path) > 1 and path[1].isalpha(), "problems_home_in_settings"),
    ("97-5 a relative key or password path is accepted", "ABSOLUTE_SETTINGS", ("result_dir",), "problems_home_in_settings"),
    ("104-1b any text on stderr counts as a server error", "failed_before_the_checks",
     lambda code, out, err: code > 0 and bool(err.strip()) and not fix_test.stopped_at_time_limit(out, err), "problems_statuses"),
    ("104-1a a death by a signal counts as failed before the checks", "failed_before_the_checks",
     lambda code, out, err: fix_test.SERVER_ERROR.search(err) is not None and not fix_test.stopped_at_time_limit(out, err), "problems_statuses"),
    ("104-1b a message of level 10 is a server error", "SERVER_ERROR", re.compile(r"\bMsg \d+, Level (?:1[0-9]|2[0-5])\b"), "problems_statuses"),
    ("104-1b level 11 is not a server error", "SERVER_ERROR", re.compile(r"\bMsg \d+, Level (?:1[2-9]|2[0-5])\b"), "problems_statuses"),
    ("104-1b level 25 is not a server error", "SERVER_ERROR", re.compile(r"\bMsg \d+, Level (?:1[1-9]|2[0-4])\b"), "problems_statuses"),
    ("104-1b level 26 is a server error", "SERVER_ERROR", re.compile(r"\bMsg \d+, Level (?:1[1-9]|2[0-6])\b"), "problems_statuses"),
    ("97-8 a sqlcmd that said nothing gets a reason with a colon after the exit code", "failed_with_exit_code",
     lambda code, text: f"sqlcmd failed with exit code {code}: {text}", "problems_statuses"),
    ("97-3 the result_columns cap is read on the stripped text", "check_input", check_input_with_the_cap_on_stripped_text, "problems_input_limits"),
    ("N2 a call that failed before the checks is never known as that", "failed_before_the_checks", lambda code, out, err: False, "problems_statuses"),
    ("N2 a call that stopped at -t with an exit code and no rows also counts as failed before the checks", "failed_before_the_checks",
     lambda code, out, err: code > 0 and fix_test.SERVER_ERROR.search(err) is not None, "problems_statuses"),
    ("N2 a sqlcmd that said nothing on stderr also counts as failed before the checks", "failed_before_the_checks",
     lambda code, out, err: code > 0 and not fix_test.stopped_at_time_limit(out, err), "problems_statuses"),
    # #104 finding 2: plants 07, 11 and 12 of field-2, each a part of the -t line that only a full line shows
    ("104-2 plant 07 the -t line with a full stop is not read", "QUERY_TIMEOUT",
     re.compile(REAL_QUERY_TIMEOUT.pattern.replace("\\.?", "", 1), REAL_QUERY_TIMEOUT.flags), "problems_time_limits"),
    ("104-2 plant 11 the -t line after the driver lead is not read", "QUERY_TIMEOUT",
     re.compile(REAL_QUERY_TIMEOUT.pattern.replace("(?:[^\\r\\n]*?: )?", "", 1), REAL_QUERY_TIMEOUT.flags), "problems_time_limits"),
    ("104-2 plant 12 the -t line with Query is not read", "QUERY_TIMEOUT",
     re.compile(REAL_QUERY_TIMEOUT.pattern.replace("(?:query )?", "", 1), REAL_QUERY_TIMEOUT.flags), "problems_time_limits"),
    # #104 finding 5: plants 01, 05, 08 and 10 of field-2
    ("104-5 plant 01 a yes row with another count and missing rows gets both reasons", "row_reasons", row_reasons_with_both, "problems_row_counts"),
    ("104-5 plant 05 timeout_seconds has no default", "timeout_of", lambda settings: settings["timeout_seconds"], "problems_time_limits"),
    ("104-5 plant 08 a crash after the claim keeps the claim", "crashed",
     lambda problem: (fix_test.fail("error", [f"the step failed: {problem.__class__.__name__}"]), True), "problems_claim"),
    ("104-5 plant 10 a repeated variant_id counts", "check_ids", check_ids_by_set, "problems_parse"),
    ("a kept error does not say how to run again", "kept_error", lambda reason: fix_test.fail("error", [reason]), "problems_statuses"),
    ("sqlcmd without -l", "sqlcmd_arguments", without_flag("-l", True), "problems_ok_run_and_batch"),
    ("the lowest timeout_seconds is 10", "MIN_TIMEOUT_SECONDS", 10, "problems_input"),
    ("the highest timeout_seconds is 65545", "MAX_TIMEOUT_SECONDS", 65545, "problems_input"),
    ("a float is a whole number", "is_int", lambda value: isinstance(value, (int, float)) and not isinstance(value, bool), "problems_input"),
    # #63 second part: N3, N5, K3 and the cases c3, c4, c5, c8, e1 and e2 (plants C3 to C8, and the P10 to P13, P15, P18 and T4 of field-2's round 3)
    ("N3 result_columns has no cap", "MAX_RESULT_COLUMNS_CHARS", 10 ** 9, "problems_input_limits"),
    ("N3 the cap of result_columns is 3999", "MAX_RESULT_COLUMNS_CHARS", 3999, "problems_input_limits"),
    ("P10 runs may not be 20", "MAX_RUNS", 19, "problems_input_limits"),
    ("P11 20 variants are too many", "MAX_VARIANTS", 19, "problems_input_limits"),
    ("P12 a variant of 100000 characters is too long", "MAX_VARIANT_CHARS", 99999, "problems_input_limits"),
    ("P15 error_message keeps its last 300 characters", "parse_variants", parse_variants_keeping_the_end, "problems_error_message_cap"),
    ("P18 the original is the first row of the output", "original_of", lambda variants: variants[0], "problems_row_counts"),
    ("N5 a yes row is counted whatever its missing and extra rows", "has_no_difference", lambda variant: True, "problems_row_counts"),
    ("N5 only missing_rows must be 0", "has_no_difference", lambda variant: variant["missing_rows"] == 0, "problems_row_counts"),
    ("N5 only extra_rows must be 0", "has_no_difference", lambda variant: variant["extra_rows"] == 0, "problems_row_counts"),
    ("97-1 a NULL missing_rows or extra_rows counts as 0", "has_no_difference",
     lambda variant: not variant["missing_rows"] and not variant["extra_rows"], "problems_row_counts"),
    ("97-1 a NULL missing_rows counts as 0", "has_no_difference",
     lambda variant: not variant["missing_rows"] and variant["extra_rows"] == 0, "problems_row_counts"),
    ("97-1 a NULL extra_rows counts as 0", "has_no_difference",
     lambda variant: variant["missing_rows"] == 0 and not variant["extra_rows"], "problems_row_counts"),
    ("T4 the approver's key path is not read with ~ as the home folder", "check_token", check_token_without_the_home_folder, "problems_approval"),
    ("K3 the test for an absolute result_dir does not read ~", "is_absolute_folder", lambda path: os.path.isabs(path), "problems_result_dir"),
    ("97-2 the test for an absolute result_dir also accepts any text that starts with ~", "is_absolute_folder",
     lambda path: os.path.isabs(os.path.expanduser(path)) or path.startswith("~"), "problems_result_dir"),
    ("97-4 a ~name is read as another account's home", "names_another_home", lambda path: False, "problems_home_in_settings"),
    ("97-4 a ~ alone is refused", "names_another_home", lambda path: path.startswith("~") and not path.startswith(("~/", "~\\")),
     "problems_home_in_settings"),
    ("97-4 only result_dir is checked for ~name", "HOME_SETTINGS", ("result_dir",), "problems_home_in_settings"),
    ("97-4 only the key and the password file are checked for ~name", "HOME_SETTINGS", ("approver_public_key", "password_file"), "problems_home_in_settings"),
    ("111-5 an empty home is read as the root of the drive", "reads_an_empty_home", lambda path: False, "problems_home_in_settings"),
    ("137-3 only an empty home is read as the root of the drive, a home of / is not", "reads_an_empty_home",
     lambda path: path.startswith("~") and os.path.expanduser("~") == "", "problems_home_in_settings"),
    ("154-08 only an empty home and a home of / are read as the root of the drive, a home of // is not", "reads_an_empty_home",
     lambda path: path.startswith("~") and os.path.expanduser("~") in ("", "/"), "problems_home_in_settings"),
    ("111-6 a relative home is checked for result_dir only", "is_absolute_folder",
     lambda path: (path.startswith("~") and not path.endswith("results")) or os.path.isabs(fix_test.home_path(path)), "problems_home_in_settings"),
    ("97-5 the password file path is not read with ~ as the home folder", "read_password", read_password_without_the_home_folder, "problems_home_in_settings"),
    ("K3 the step uses result_dir as written", "result_folder", lambda settings: settings["result_dir"], "problems_result_dir"),
    ("C3 the column test asks only the first column", "OBJECT_MATCHES", objects_replacing(COLUMN_TEST, "AND   c.column_id = 1\n           " + COLUMN_TEST),
     "problems_object_text"),
    ("C4 the count reads no row of the temp table", "CHECKS", checks_replacing("objects_with_changing_rights", "FROM #fix_test_objects AS m",
                                                                         "FROM #fix_test_objects AS m WHERE 1 = 0"), "problems_object_text"),
    ("C5 the names read no row", "CHECKS", checks_replacing("objects_with_changing_rights_names", "SELECT TOP (5)", "SELECT TOP (0)"), "problems_object_text"),
    ("e2 the names keep more than 5 objects", "CHECKS", checks_replacing("objects_with_changing_rights_names", "SELECT TOP (5)", "SELECT TOP (500)"),
     "problems_object_text"),
    ("C6 the harness is left out of the EXECUTE test (#384 D3)", "OBJECT_MATCHES",
     objects_replacing("HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'EXECUTE') = 1",
                       "(\n        " + HARNESS_EXCLUSION + "\n        AND HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'EXECUTE') = 1\n    )"), "problems_object_text"),
    ("C7 the harness is left out of every right, not only EXECUTE", "OBJECT_MATCHES",
     objects_replacing("WHERE o.is_ms_shipped = 0\n", "WHERE o.is_ms_shipped = 0\nAND   " + HARNESS_EXCLUSION + "\n"), "problems_object_text"),
    ("C8 the column test is not tied to its object", "OBJECT_MATCHES", objects_replacing("WHERE c.object_id = o.object_id", "WHERE 1 = 1"),
     "problems_object_text"),
    ("a NULL at a check passes", "check_rights", lambda cells, config: REAL_CHECK_RIGHTS(
        {k: (WANTED.get(k) or v) if v == "NULL" else v for k, v in cells.items()}, config), "problems_nulls"),
    # #384 round 2, findings 5 and 6: the checks of a synonym of a temp table and of a DENY, and the refusal of a # name with a character outside ASCII
    # #384 round 2, F1: order_matches and the order differs result; F2: the two refusals for @result_columns
    ("F1-1 the harness columns are those before order_matches", "COLUMNS", [c for c in fix_test.COLUMNS if c != "order_matches"], "problems_parse"),
    ("F1-2 order differs is not a result of the harness", "RESULTS_MATCH", tuple(v for v in fix_test.RESULTS_MATCH if v != "order differs"), "problems_row_counts"),
    ("F1-3 an order differs row is matching", "counts_as_match", counts_order_differs_as_match, "problems_row_counts"),
    ("F1-4 an order differs row gives no reason", "row_reasons", row_reasons_without("order differs"), "problems_row_counts"),
    ("F1-5 order_matches takes any value", "ORDER_MATCHES", fix_test.ORDER_MATCHES + ("maybe",), "problems_parse"),
    ("F2-1 the refusal of the capture tables is the original failing", "HARNESS_REFUSALS",
     tuple(t for t in fix_test.HARNESS_REFUSALS if not t.startswith("Couldn't build the capture")), "problems_harness_errors"),
    ("F2-2 the refusal of a NOT NULL column is the original failing", "HARNESS_REFUSAL_PATTERNS", (), "problems_harness_errors"),
    ("F2-3 the refusal of a NOT NULL column is matched by its start", "HARNESS_REFUSAL_PATTERNS",
     (re.compile(r"Column .+ in @result_columns is NOT NULL.*"),), "problems_harness_errors"),
    # #417: the result sets and the refusals of the new version of the procedure
    ("V417-1 the rows of the timed runs are read as variants", "RUN_COLUMNS", (), "problems_result_sets"),
    ("V417-2 the new columns go into the output", "UNREAD_COLUMNS", (), "problems_result_sets"),
    ("V417-3 a line separator in a cell ends the row", "lines_of", lambda stdout: [line for line in stdout.splitlines() if line.strip()], "problems_result_sets"),
    ("V417-4 the refusal of a variant_id that is no integer is the original failing", "HARNESS_REFUSALS",
     tuple(t for t in fix_test.HARNESS_REFUSALS if not t.startswith("Every variant_id")), "problems_harness_errors"),
    ("V417-5 the refusal of rows that are too wide is the original failing", "HARNESS_REFUSALS",
     tuple(t for t in fix_test.HARNESS_REFUSALS if "too wide" not in t), "problems_harness_errors"),
    ("V417-6 the refusal of a column that cannot be captured is the original failing", "HARNESS_REFUSAL_PATTERNS",
     fix_test.HARNESS_REFUSAL_PATTERNS[:1], "problems_harness_errors"),
    ("V419-1 the refusal of a column that cannot be captured is matched for a type name in lower case only", "HARNESS_REFUSAL_PATTERNS",
     tuple(re.compile(p.pattern.replace("(?i:", "(?:")) for p in fix_test.HARNESS_REFUSAL_PATTERNS), "problems_harness_errors"),
    ("F2-4 the refusal of a NOT NULL column is matched anywhere in the text", "HARNESS_REFUSAL_PATTERNS",
     (re.compile(r".*Column .+ in @result_columns is NOT NULL.*"),), "problems_harness_errors"),
    ("N5-1 the synonym check reads the name of the synonym, not its base object", "CHECKS",
     checks_replacing("no_temp_synonym", "PARSENAME(s.base_object_name, 1)", "PARSENAME(s.name, 1)"), "problems_check_text"),
    ("N5-2 the synonym check reads another part of the base name than the last", "CHECKS",
     checks_replacing("no_temp_synonym", "PARSENAME(s.base_object_name, 1)", "PARSENAME(s.base_object_name, 2)"), "problems_check_text"),
    ("N5-3 the DENY check reads the rows that are granted, not the DENY rows", "CHECKS",
     checks_replacing("no_other_deny", "dp.state = 'D'", "dp.state = 'G'"), "problems_check_text"),
    ("N5-4 the DENY check lets a DENY EXECUTE of any class through", "CHECKS",
     checks_replacing("no_other_deny", "dp.class = 0", "dp.class >= 0"), "problems_check_text"),
    ("N5-5 the DENY check does not read the roles of the login", "CHECKS",
     checks_replacing("no_other_deny", "OR IS_MEMBER(USER_NAME(dp.grantee_principal_id)) = 1", "OR 1 = 0"), "problems_check_text"),
    ("N5-6 the DENY check does not read the DENY rows of public", "CHECKS",
     checks_replacing("no_other_deny", "OR dp.grantee_principal_id = DATABASE_PRINCIPAL_ID(N'public')", "OR 1 = 0"), "problems_check_text"),
    ("N5-7 the DENY check does not count a DENY to a principal that the login cannot name", "CHECKS",
     checks_replacing("no_other_deny", "OR USER_NAME(dp.grantee_principal_id) IS NULL", "OR 1 = 0"), "problems_check_text"),
    ("N6-1 a # name with a fullwidth c is not refused", "names_odd_temp_table", lambda sql: False, "problems_harness_errors"),
    ("N6-2 only a fullwidth c in a # name is refused", "names_odd_temp_table", lambda sql: "\uff43" in sql, "problems_harness_errors"),
    ("N6-3 a character outside ASCII counts only right after the #", "ODD_TEMP_NAME", re.compile(r"#[^\x00-\x7f]"), "problems_harness_errors"),
    # #386: a variant reads only the objects that the original names
    ("V386-1 a variant that reads an object that the original does not name is not refused", "unnamed_object_reads", lambda sql, original: [], "problems_unnamed_reads"),
    ("V386-2 a read of a table that the agents filled is not refused", "unnamed_object_reads", unnamed_reads_without("cheat_scores"), "problems_unnamed_reads"),
    ("V386-3 a read of a ## name is not refused", "unnamed_object_reads", unnamed_reads_without("##"), "problems_unnamed_reads"),
    ("V386-4 a read of a name with a database in it is not refused", "unnamed_object_reads", unnamed_reads_without("cheat_perm"), "problems_unnamed_reads"),
    ("V386-5 a read of a four-part name is not refused", "unnamed_object_reads", unnamed_reads_without("srv.db"), "problems_unnamed_reads"),
    ("V386-6 a call of a function that the original does not name is not refused", "unnamed_object_reads", unnamed_reads_without("cheat_fn"), "problems_unnamed_reads"),
    ("V386-7 a one-part name is not read as dbo.<name>", "object_key",
     lambda parts: tuple(("" if part is None else fix_test.unquote_part(part[0], part[1])).lower() for part in parts), "problems_unnamed_reads"),
    ("V386-8 a name is folded to lower case, so a case twin in a case-sensitive copy is the original's table (F4)", "object_key", object_key_with(lambda name: name.lower()),
     "problems_unnamed_reads"),
    ("V386-9 the brackets and double quotes of a name are kept", "unquote_part", lambda kind, text: text, "problems_unnamed_reads"),
    ("V386-10 a name with a character outside ASCII is folded as it stands", "object_key", object_key_with(lambda name: name.lower(), False), "problems_unnamed_reads"),
    ("V386-11 a comment inside a name is not unclear", "read_object_name", read_object_name_with_no_unclear, "problems_unnamed_reads"),
    ("V386-12 a text that cannot be cut is read as it is", "sql_tokens", sql_tokens_with_no_refusal, "problems_unnamed_reads"),
    ("V386-13 no built-in rowset function is exempt", "BUILT_IN_ROWSETS", (), "problems_unnamed_reads"),
    ("V386-14 a function of a user is a built-in rowset function", "BUILT_IN_ROWSETS", ("string_split", "openjson", "generate_series", "cheat_fn"), "problems_unnamed_reads"),
    ("V386-15 a FROM list never ends", "FROM_LIST_ENDS", (), "problems_unnamed_reads"),
    ("V386-16 the name of a common table expression is read as a table", "own_or_built_in",
     lambda key, one_part, call, own: REAL_OWN_OR_BUILT_IN(key, one_part, call, False), "problems_unnamed_reads"),
    ("V386-17 no variant is the original", "original_variant_sql", lambda variants: None, "problems_unnamed_reads"),
    ("V386-19 dynamic SQL is not refused", "unnamed_object_reads",
     lambda sql, original: [(w, why) for w, why in REAL_UNNAMED_READS(sql, original) if why != "dynamic"], "problems_unnamed_reads"),
    ("V386-18 the last variant is the original", "original_variant_sql", lambda variants: variants[-1]["variant_sql"], "problems_unnamed_reads"),
    ("V386-22 a common table expression stays in scope after its statement", "end_cte_scope", lambda ctes: None, "problems_unnamed_reads"),
    ("V386-24 a SET statement stays in the statement of the common table expressions", "inner_word_allowed",
     lambda started, allow, low, before: low == "set" or REAL_INNER_WORD_ALLOWED(started, allow, low, before), "problems_unnamed_reads"),
    ("V386-25 the allowance of an INSERT and of an UPDATE is not used up", "inner_word_allowed",
     lambda started, allow, low, before: low in fix_test.FIRST_INNER_WORDS.get(started, ()) or REAL_INNER_WORD_ALLOWED(started, allow, low, before),
     "problems_unnamed_reads"),
    ("V386-26 a MERGE holds its INSERT, UPDATE and DELETE wherever they stand", "inner_word_allowed",
     lambda started, allow, low, before: (started == "merge" and low in ("insert", "update", "delete", "set")) or REAL_INNER_WORD_ALLOWED(started, allow, low, before),
     "problems_unnamed_reads"),
    ("V386-23 a name after a comma outside a WITH list registers a common table expression", "cte_name_registered", lambda listing, naming: True,
     "problems_unnamed_reads"),
    # #386 round 2, F1: the cut of the comments is the cut of SQL Server
    ("V386-27 a block comment ends at its first */, with no nesting (F1)", "SQL_TOKEN",
     token_pattern_with("(?P<comment>--[^\\r\\n]*)", "(?P<comment>--[^\\r\\n]*|/\\*.*?\\*/)"), "problems_unnamed_reads"),
    ("V386-28 a -- comment ends only at a LF (F1)", "SQL_TOKEN", token_pattern_with("--[^\\r\\n]*", "--[^\\n]*"), "problems_unnamed_reads"),
    ("V386-29 a text that ends inside a block comment is read as it is (F1)", "comment_end", lambda sql, start: REAL_COMMENT_END(sql, start) or len(sql),
     "problems_unnamed_reads"),
    ("V386-30 a block comment nests one level only (F1)", "comment_end", comment_end_at_the_first_close, "problems_unnamed_reads"),
    # F3: a call with no EXEC, and a quoted name of the dynamic words
    ("V386-32 a text that starts with a name that is no statement word is not read as a call (F3)", "first_statement_name", lambda tokens: None, "problems_unnamed_reads"),
    ("V386-33 a bracketed or double-quoted EXEC, EXECUTE or sp_executesql is not dynamic SQL (F3)", "starts_dynamic_sql",
     lambda kind, text: kind == "word" and text.lower() in fix_test.DYNAMIC_WORDS, "problems_unnamed_reads"),
    ("V386-35 the name of a common table expression is read in any case (F4)", "objects_read",
     planted_function("objects_read", 'key[0] == "dbo" and key[1] in ctes', 'key[0] == "dbo" and key[1].lower() in {c.lower() for c in ctes}'), "problems_unnamed_reads"),
    ("V386-36 a built-in rowset function is read in lower case only (F4)", "own_or_built_in",
     planted_function("own_or_built_in", "key[1].lower() in BUILT_IN_ROWSETS", "key[1] in BUILT_IN_ROWSETS"), "problems_unnamed_reads"),
    ("V386-37 WINDOW always ends a FROM list (F5)", "ends_from_list",
     lambda tokens, at: (tokens[at][0] == "word" and tokens[at][1].lower() == "window") or REAL_ENDS_FROM_LIST(tokens, at), "problems_unnamed_reads"),
    ("V386-38 the allowance of an INSERT is not used up at a top-level VALUES or DEFAULT (F6)", "objects_read",
     planted_function("objects_read", 'elif low in ("values", "default") and started == "insert":', 'elif False and started == "insert":'), "problems_unnamed_reads"),
    ("V386-39 a name before a ( is a common table expression, as before (F7)", "cte_header_follows",
     lambda tokens, at: at + 1 < len(tokens) and (tokens[at + 1][:2] == ("other", "(") or (tokens[at + 1][0] == "word" and tokens[at + 1][1].lower() == "as")),
     "problems_unnamed_reads"),
    ("V386-40 a column list is not skipped, so a name with a column list is no common table expression (F7)", "cte_header_follows",
     lambda tokens, at: at + 2 < len(tokens) and tokens[at + 1][0] == "word" and tokens[at + 1][1].lower() == "as" and tokens[at + 2][:2] == ("other", "("),
     "problems_unnamed_reads"),
    ("V386-41 the statement words do not end a FROM list (F8)", "FROM_LIST_ENDS",
     ("where", "group", "having", "order", "union", "except", "intersect", "option", "select"), "problems_unnamed_reads"),
    ("V386-42 THROW as a statement does not end a FROM list (F8)", "ends_from_list",
     planted_function("ends_from_list", 'if low == "throw":', 'if low == "throw" and False:'), "problems_unnamed_reads"),
    ("V386-43 THROW always ends a FROM list, so a table aliased throw hides the table after its comma (F8)", "ends_from_list",
     lambda tokens, at: (tokens[at][0] == "word" and tokens[at][1].lower() == "throw") or REAL_ENDS_FROM_LIST(tokens, at), "problems_unnamed_reads"),
    ("V386-44 a ( that opens a SELECT keeps the scope of the common table expressions, after any word (field-2 finding 1)", "bracket_keeps_scope",
     lambda tokens, at: True, "problems_unnamed_reads"),
    ("V386-45 a SELECT after any ALL is a part of the statement (field-2 finding 1)", "follows_set_operator",
     lambda tokens, at: REAL_FOLLOWS_SET_OPERATOR(tokens, at) or (at > 0 and tokens[at - 1][1].lower() == "all"), "problems_unnamed_reads"),
    ("V386-46 a call of a function that reads an object by its name or its ID is not refused (field-2 finding 2)", "metadata_calls", lambda sql: [],
     "problems_unnamed_reads"),
    ("V386-47 a call that the original holds too is refused (field-2 finding 2)", "unnamed_object_reads",
     planted_function("unnamed_object_reads", "called = {low for low, _ in metadata_calls(original)}", "called = set()"), "problems_unnamed_reads"),
    ("V386-50 the list of the functions that read by a name or an ID has no SCHEMA_NAME (round 3 finding 1)", "METADATA_FUNCTIONS",
     tuple(name for name in fix_test.METADATA_FUNCTIONS if name != "schema_name"), "problems_unnamed_reads"),
    ("V395-R1 the list of the functions that read by a name or an ID has no ORIGINAL_DB_NAME (#395 review, high 1)", "METADATA_FUNCTIONS",
     tuple(name for name in fix_test.METADATA_FUNCTIONS if name != "original_db_name"), "problems_unnamed_reads"),
    ("V386-51 a :: and the name after it are not read as a read of the name (round 3 finding 2)", "objects_read",
     planted_function("objects_read", "scoped = at + 2 < len(tokens) and", "scoped = False and at + 2 < len(tokens) and"), "problems_unnamed_reads"),
    ("V386-52 USE is not refused (round 3 finding 4)", "uses_database", lambda sql: False, "problems_unnamed_reads"),
    ("V386-48 a bracketed or double-quoted call of such a function is not refused (field-2 finding 2)", "metadata_calls",
     planted_function("metadata_calls", 'if kind not in ("word", "bracket", "quoted")', 'if kind != "word"'), "problems_unnamed_reads"),
    ("V386-49 a bracketed or double-quoted name before a ( is a built-in rowset function (field-2 finding 6)", "objects_read",
     planted_function("objects_read", 'and not (len(parts) == 1 and parts[0][0] != "word")', ""), "problems_unnamed_reads"),
    # F2: a character that the parse does not model makes the text unreadable
    ("V386-31 any character that stands alone is read as punctuation (F2)", "SQL_PUNCTUATION", "".join(chr(i) for i in range(1, 128)), "problems_unnamed_reads"),
    # #391 part 2: the compare of the catalog of the copy with its snapshot
    ("C391-1 the step reads the catalog with another SELECT than install.sql writes the snapshot with", "CATALOG_SELECT",
     fix_test.CATALOG_SELECT.replace("sc.schema_id < 16384", "sc.schema_id < 16383"), "problems_catalog_compare"),
    ("C391-19 the step reads the catalog with a SELECT that leaves the hobt_id out of the row_count value", "CATALOG_SELECT",
     fix_test.CATALOG_SELECT.replace("THEN CONVERT(nvarchar(max), pt.hobt_id)", "THEN CONVERT(nvarchar(max), pt.partition_number)"), "problems_catalog_compare"),
    ("C391-20 the step reads the catalog with a SELECT that leaves the database DDL triggers out", "CATALOG_SELECT",
     fix_test.CATALOG_SELECT.replace("WHERE tr.parent_class = 0", "WHERE tr.parent_class = 99"), "problems_catalog_compare"),
    ("C391-2 the compare before the variants is not in the batch", "catalog_compare", compare_without_the_before, "problems_catalog_compare"),
    ("C391-3 the compare after the variants is not in the batch", "build_catalog_after", lambda: "", "problems_catalog_compare"),
    ("C391-4 the compare after the variants does not return a row for an error in it", "build_catalog_after",
     lambda: REAL_BUILD_CATALOG_AFTER().replace("SELECT 'FIXTEST_CATALOG', N'error', ERROR_MESSAGE();", "SELECT 1;"), "problems_catalog_compare"),
    ("C391-5 a FIXTEST_CATALOG row is not read", "parse_variants", parse_variants_without_the_catalog_row, "problems_catalog_compare"),
    ("C391-6 the reason of a void by the compare after the variants is the reason of the tamper", "CATALOG_CHANGED_AFTER",
     "a variant changed the rows of #variants while it ran, so the results are not those of the approved variants", "problems_catalog_compare"),
    ("C391-7 the reason of an error in the compare after the variants is not its own", "CATALOG_ERROR_AFTER", "the batch failed: ", "problems_catalog_compare"),
    ("C391-8 the reason of the compare leaves out the count of the items that are not named", "catalog_difference_text",
     lambda count, names: f"{count} {'item' if count == '1' else 'items'}: {names}", "problems_rights"),
    ("C391-9 the reason of the compare names 6 items, not 5", "CATALOG_LISTED", 6, "problems_catalog_compare"),
    ("C391-10 the compare before the variants does not stop the gate on the count of differences", "CHECKS",
     checks_wanting_nothing_of("catalog_differences"), "problems_catalog_compare"),
    ("C391-11 the compare before the variants does not stop the gate on a missing snapshot", "CHECKS",
     checks_wanting_nothing_of("catalog_snapshot_present"), "problems_catalog_compare"),
    # #390: a variant reads one of the objects of the original and holds at most the original's literals plus 10
    ("V390-1 a variant that reads none of the objects of the original is not refused", "reads_none_of_the_originals", lambda sql, original: False,
     "problems_variant_reads_390"),
    ("V390-2 a read inside a common table expression, a derived table or APPLY is no read", "reads_none_of_the_originals",
     planted_function("reads_none_of_the_originals", 'mine, theirs = objects_read(sql), objects_read(original)\n    if mine is None or theirs is None:',
                      'mine, theirs = objects_read(sql.rsplit(")", 1)[-1]), objects_read(original)\n    if mine is None or theirs is None:'),
     "problems_variant_reads_390"),
    ("V399-1 the catalog SELECT of the step holds WITHIN GROUP again, which fails below level 110", "CATALOG_SELECT",
     fix_test.CATALOG_SELECT.replace("                    FOR XML PATH(N''), TYPE\n                ).value(N'./text()[1]', N'nvarchar(max)'),\n                1,\n                1,\n                N''\n            )\n        FROM sys.objects AS o",
                                     "                    FOR XML PATH(N''), TYPE\n                ).value(N'./text()[1]', N'nvarchar(max)'),\n                1,\n                1,\n                N''\n            ) WITHIN GROUP (ORDER BY 1)\n        FROM sys.objects AS o", 1),
     "problems_no_level_110_forms"),
    ("V390-3 the margin of literals is 11", "LITERAL_MARGIN", 11, "problems_variant_reads_390"),
    ("V390-4 the numbers in comments are counted", "literal_list",
     planted_function("literal_list", 'LITERAL_NUMBER.finditer("".join(rest))', "LITERAL_NUMBER.finditer(sql)"), "problems_variant_reads_390"),
    ("V390-5 a sign before a number is a literal of its own", "LITERAL_NUMBER", re.compile("[-+](?=[0-9.])|" + fix_test.LITERAL_NUMBER.pattern, re.IGNORECASE),
     "problems_variant_reads_390"),
    ("V390-6 a doubled quote in a string is two characters", "literal_list",
     planted_function("literal_list", 'text[text.index("\'") + 1:-1].replace("\'\'", "\'")', 'text[text.index("\'") + 1:-1]'), "problems_variant_reads_390"),
    ("V390-7 a string is one literal however long it is", "literal_list",
     planted_function("literal_list", 'literal_weight(len(text[text.index("\'") + 1:-1].replace("\'\'", "\'")))', "1"), "problems_variant_reads_390"),
    ("V390-8 a 0x literal is one literal however long it is", "literal_list",
     planted_function("literal_list", "literal_weight(len(m.group(0)))", "1"), "problems_variant_reads_390"),
    ("V390-9 the length of a literal is rounded down", "literal_weight",
     planted_function("literal_weight", "max(1, -(-chars // LITERAL_CHARS))", "max(1, chars // LITERAL_CHARS)"), "problems_variant_reads_390"),
    ("V390-10 a reuse of a literal of the original is not free", "variant_literal_count",
     planted_function("variant_literal_count", "if written in held and free > 0:", "if False:"), "problems_variant_reads_390"),
    ("V390-11 a reuse has no cap", "variant_literal_count",
     planted_function("variant_literal_count", "if written in held and free > 0:", "if written in held:"), "problems_variant_reads_390"),
    ("V390-12 an original that cannot be cut turns the checks off", "check_input",
     planted_function("check_input", "    if original is not None and sql_tokens(original_body) is None:", "    if False:"), "problems_variant_reads_390"),
    ("V390-13 FOR JSON is not a route", "NAME_ROUTES", tuple(r for r in fix_test.NAME_ROUTES if r[0] != "FOR JSON"), "problems_variant_reads_390"),
    ("V390-14 FOR XML is not a route", "NAME_ROUTES", tuple(r for r in fix_test.NAME_ROUTES if r[0] != "FOR XML"), "problems_variant_reads_390"),
    ("V390-15 UNPIVOT is not a route", "NAME_ROUTES", tuple(r for r in fix_test.NAME_ROUTES if r[0] != "UNPIVOT"), "problems_variant_reads_390"),
    ("V390-16 ERROR_MESSAGE is not a route", "NAME_ROUTES", tuple(r for r in fix_test.NAME_ROUTES if r[0] != "ERROR_MESSAGE"), "problems_variant_reads_390"),
    ("V390-17 QUOTED_IDENTIFIER is not a route", "NAME_ROUTES", tuple(r for r in fix_test.NAME_ROUTES if r[0] != "QUOTED_IDENTIFIER"), "problems_variant_reads_390"),
    ("V390-18 ANSI_DEFAULTS is not a route", "NAME_ROUTES", tuple(r for r in fix_test.NAME_ROUTES if r[0] != "ANSI_DEFAULTS"), "problems_variant_reads_390"),
    ("V390-19 a double-quoted text weighs nothing after SET QUOTED_IDENTIFIER OFF", "literal_list",
     planted_function("literal_list", "    reads_quoted = quoted or bool(QUOTE_SWITCHES.intersection(name_routes(sql)))", "    reads_quoted = False"), "problems_variant_reads_390"),
    # #394: a wrapped original and its wrapped variants are read as their bodies
    ("V394-1 the wrapper is read as dynamic SQL again", "wrapper_parts", lambda text: None, "problems_wrapped_394"),
    ("V394-2 the parameter list of a variant is not compared with the original's", "check_input",
     planted_function("check_input", "if parts[1] != original_wrapper[1]:", "if False:"), "problems_wrapped_394"),
    ("V394-3 the values of a variant are not compared with the original's", "check_input",
     planted_function("check_input", "elif parts[2] != original_wrapper[2]:", "elif False:"), "problems_wrapped_394"),
    ("V394-4 the body parse takes a lone quote as part of the body", "wrapper_parts",
     planted_function("wrapper_parts", 'at = text.find("\'", at)', 'at = text.find("\', N\'", at)'), "problems_wrapped_394"),
    ("V394-5 a backslash directly before a line break is read as part of the body", "wrapper_parts",
     planted_function("wrapper_parts", " or BACKSLASH_BREAK.search(text)", ""), "problems_wrapped_394"),
    ("V394-6 the objects that a variant reads are read from the whole wrapped text", "check_input",
     planted_function("check_input", "for written, why in unnamed_object_reads(body, original_body)[:5]:",
                      "for written, why in unnamed_object_reads(sql, original_body)[:5]:"), "problems_wrapped_394"),
    ("V394-7 the source guard reads the whole wrapped original", "check_input",
     planted_function("check_input", "if body.strip() and reads_none_of_the_originals(body, original_body):",
                      "if body.strip() and reads_none_of_the_originals(body, original):"), "problems_wrapped_394"),
    ("V394-8 the literals of the original are counted over the whole wrapped original", "check_input",
     planted_function("check_input", "count, base = variant_literal_count(body, original_body), literal_count(original_body)",
                      "count, base = variant_literal_count(body, original_body), literal_count(original)"), "problems_wrapped_394"),
    ("V394-9 the routes of a variant and of the original are read from the whole wrapped texts", "check_input",
     planted_function("check_input", "for route in routes_not_in_the_original(body, original_body):",
                      "for route in routes_not_in_the_original(sql, original):"), "problems_wrapped_394"),
    ("V394-10 the routes of the original are read from the whole wrapped original", "check_input",
     planted_function("check_input", "for route in routes_not_in_the_original(body, original_body):",
                      "for route in routes_not_in_the_original(body, original):"), "problems_wrapped_394"),
    ("V394-11 the weight of a double-quoted text reads the QUOTED_IDENTIFIER and ANSI_DEFAULTS of the whole wrapped original", "check_input",
     planted_function("check_input", "count, base = variant_literal_count(body, original_body), literal_count(original_body)",
                      "count, base = variant_literal_count(body, original), literal_count(original_body)"), "problems_wrapped_394"),
    ("V395-1 the witness is not read: a witness that matches the original on the twin does not void the control", "control_verdict",
     planted_function("control_verdict", 'if witness["results_match"] != "NO":', "if False:"), "problems_control_395"),
    ("V395-2 the second call on the twin is skipped", "control_run", lambda payload, settings, password, out: out, "problems_control_395"),
    ("V395-3 an index error on the twin is read as a pass", "control_verdict",
     planted_function("control_verdict", "if counts_as_match(v, original):", 'if counts_as_match(v, original) or uncontrolled_index(v["error_message"]):'), "problems_control_395"),
    ("V395-4 a settings file with no control_database is read as a pass", "check_settings",
     planted_function("check_settings", "reasons.append(NO_CONTROL_DATABASE)", "pass"), "problems_control_395"),
    ("V395-5 the check of the other databases leaves out the twin by name, with no marker", "exempt_database",
     planted_function("exempt_database", "if marked else by_name", "if False else by_name"), "problems_control_395"),
]
# One planted defect for each check of RIGHTS_CHECKS, in its order, with the case of RIGHTS_CASES that names the check.
RIGHTS_PLANTS = [("database", "database"), ("marker present", "marker"), ("marker value", "marker of another instance"),
                 ("source instance", "source instance"), ("sysadmin", "sysadmin"), ("db_owner", "db_owner"), ("db_datawriter", "db_datawriter"),
                 ("db_ddladmin", "db_ddladmin"), ("server allow list", "server permission"), ("database allow list", "database permission"),
                 ("object rights", "object rights"), ("schema rights", "schema rights"), ("impersonation", "impersonation"),
                 ("other databases", "other databases"), ("linked servers", "linked servers"), ("instance settings", "instance settings"),
                 ("TRUSTWORTHY", "trustworthy"), ("DB_CHAINING", "db chaining"), ("harness exists", "harness missing"),
                 ("harness execute", "harness not executable"), ("harness definition visible", "harness not visible"),
                 ("harness hash", "harness changed"), ("harness EXECUTE AS", "harness EXECUTE AS"), ("harness signature", "harness signed"),
                 ("local object", "local object"), ("DENY in the copy", "no DENY in the copy"), ("rights in master", "changing rights in master"),
                 ("temp synonym", "temp synonym"), ("other DENY", "other DENY"),
                 ("catalog snapshot present", "no snapshot"), ("catalog differences", "catalog changed")]
# Planted defects of install.sql and of the restore of the harness, each with the live case that must fail on it (#76). Each is
# (description, text in install.sql, its replacement, case). The case "restore" has no install.sql text: it runs the restore without its SET lines.
INSTALL_PLANTS = [
    ("the user batch does not deny EXECUTE to fix_test in the copy, so a local procedure of the name that fix_test may execute runs (#384)",
     "DENY EXECUTE TO [fix_test] CASCADE;\nGO\n", "REVOKE EXECUTE FROM [fix_test];\nGO\n", "local"),
    ("install.sql does not refuse a copy that holds an object named dbo.sp_CompareQueryVariants (#384)",
     "IF OBJECT_ID(N'[$(copy_db)].dbo.sp_CompareQueryVariants') IS NOT NULL\n", "IF 1 = 0\n", "named"),
    ("install.sql makes no DENY of ALTER, CONTROL and TAKE OWNERSHIP for the agents' logins in master (#384)",
     "        @sql = N'DENY ALTER ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'\n"
     "             + N'DENY CONTROL ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'\n"
     "             + N'DENY TAKE OWNERSHIP ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';';\n", "        @sql = N'SELECT 1;';\n", "agents"),
    ("the proof of the DENY for the agents' logins does not stop the install (#384)", "        THROW 50011, @message, 1;\n", "        PRINT @message;\n", "agents"),
    ("the proof does not stop a login that holds CONTROL on master, which a DENY on the procedure does not lower (#384 round 2, F3)",
     "    IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0\n", "    IF @alter + @control + @take + @synonym + @schema + @trigger > 0\n", "agents"),
    ("install.sql does not deny CREATE SYNONYM to the agents' principal in the copy, so a synonym made after the checks reads the harness's temp tables (#384 round 3, F8)",
     "N'DENY CREATE SYNONYM TO ' + QUOTENAME(N'$(agents_principal)') + N';';", "N'SELECT 1;';", "synonym"),
    ("the proof does not read CREATE SYNONYM in the copy for the agents' logins (#384 round 3, F8)",
     "@synonym = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SYNONYM'), 1)", "@synonym = 0", "proofsynonym"),
    ("install.sql does not deny CREATE SCHEMA to the agents' principal in the copy, so that its login makes a schema, switches the storage of a table of the snapshot into a table of it, changes rows and switches it back (#391)",
     "N'DENY CREATE SCHEMA TO ' + QUOTENAME(N'$(agents_principal)') + N';';", "N'SELECT 1;';", "schemadeny"),
    ("install.sql does not deny ALTER ANY DATABASE DDL TRIGGER to the agents' principal in the copy (#391)",
     "N'DENY ALTER ANY DATABASE DDL TRIGGER TO ' + QUOTENAME(N'$(agents_principal)') + N';';", "N'SELECT 1;';", "triggerdeny"),
    ("the proof does not read CREATE SCHEMA in the copy for the agents' logins (#391)",
     "@schema = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SCHEMA'), 1)", "@schema = 0", "proofsynonym"),
    ("the proof does not read ALTER ANY DATABASE DDL TRIGGER in the copy for the agents' logins (#391)",
     "@trigger = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'ALTER ANY DATABASE DDL TRIGGER'), 1)", "@trigger = 0", "proofsynonym"),
    ("the proof of the owners does not stop the install when the agents' principal or a role of it owns a schema or an object (#391)",
     "THROW 50013, @message, 1;", "PRINT @message;", "owners"),
    ("install.sql does not stop for a DENY in the copy that no_other_deny refuses, so it shows only after a signed approval", "IF @denies IS NOT NULL\n", "IF 1 = 0\n", "otherdeny"),
    ("install.sql does not stop for a DENY in the twin that no_other_deny refuses", "IF @twin_denies IS NOT NULL\n", "IF 1 = 0\n", "otherdeny"),
    ("install.sql names the class and the id of a user, a role or an application role that a DENY is on, and not the principal (#423)",
     "                      WHEN pe.class = 4\n                      AND  mp.type IN (N''S'', N''U'', N''E'', N''C'', N''K'', N''G'', N''X'', N''R'', N''A'')\n"
     "                      THEN N'' ON '' + CASE mp.type WHEN N''R'' THEN N''ROLE'' WHEN N''A'' THEN N''APPLICATION ROLE'' ELSE N''USER'' END\n"
     "                           + N''::'' + QUOTENAME(mp.name COLLATE DATABASE_DEFAULT)\n", "", "otherdeny"),
    ("install.sql does not double a % in the message of 50019, so a % in a name blanks it (#423)",
     "Each one has to be revoked in $(copy_db). Then run this again.'\n                ) COLLATE Latin1_General_100_BIN2,\n                N'%',\n                N'%%'\n",
     "Each one has to be revoked in $(copy_db). Then run this again.'\n                ) COLLATE Latin1_General_100_BIN2,\n                N'%',\n                N'%'\n", "otherdeny"),
    ("install.sql does not double a % in the message of 50006, so a % in a name blanks it (#423)",
     "                N'%%'\n            );\n\n    THROW 50006, @message, 1;", "                N'%'\n            );\n\n    THROW 50006, @message, 1;", "names"),
    ("install.sql cuts the list of the refused rows of 50006 with no mark (#423)", "THEN N' ... (the list is cut)' ELSE", "THEN N'' ELSE", "names"),
    ("install.sql makes no trigger that refuses a SWITCH, so the agents' login rewrites a twin of a table of dbo by DDL and switches it back (#391 round 2)",
     "EXECUTE [$(copy_db)].sys.sp_executesql @no_switch;", "PRINT @no_switch;", "noswitch"),
    ("the trigger that refuses a SWITCH looks for another word, so it never fires (#391 round 2)", "N''switch'',", "N''switchx'',", "noswitch"),
    ("install.sql does not stop for a database DDL trigger that is in the copy before it runs, so the trigger fires on the DENY, GRANT and CREATE TRIGGER of the install as the admin (#391 round 2, the owner's High)",
     "THROW 50015, @message, 1;", "PRINT @message;", "stray"),
    ("the stop of 50015 does not deny EXECUTE to fix_test in master, so a stopped rerun leaves the right of the earlier install (#427)",
     "            N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\n    END;\n\n    /*\n    THROW reads",
     "            N'SET NOCOUNT ON;';\n    END;\n\n    /*\n    THROW reads", "stray"),
    ("install.sql lets any text pass under the name fix_test_no_switch, since the hash of the definition is not compared (#391 round 2, the owner's High)",
     "    OR ISNULL(HASHBYTES('SHA2_256', sm.definition), 0x00) <> HASHBYTES('SHA2_256', @no_switch)\n", "    OR 1 = 0\n", "strayhash"),
    ("install.sql does not refuse a three-part name", "            d.referenced_database_name IS NOT NULL\n", "            1 = 0\n", "names"),
    ("install.sql takes a call in a database that exists for an XML method", "                OR DB_ID(d.referenced_database_name) IS NOT NULL\n", "", "xmlmethod"),
    ("install.sql takes a call in the twin that it has not made yet for an XML method (#419)", "                OR d.referenced_database_name = N'$(control_db)'\n", "", "xmlmethod"),
    ("install.sql does not refuse a one-part name of a user object (EXECUTE awl_test_proc;)",
     "        OR\n        (\n            d.referenced_database_name IS NULL\n            AND d.referenced_id IS NULL\n            AND EXISTS\n"
     "                (\n                    SELECT\n                        1/0\n                    FROM [$(copy_db)].sys.objects AS u\n"
     "                    WHERE u.name = d.referenced_entity_name\n                    AND   u.is_ms_shipped = 0\n                )\n        )\n", "", "names"),
    ("install.sql refuses every row with no referenced_id, so it refuses the course harness",
     "WHERE u.name = d.referenced_entity_name\n", "WHERE 1 = 1\n", "hidden"),
    ("install.sql does not refuse a three-part name of tempdb (plant L05 of field-2, #137)",
     "    WHERE d.referencing_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')\n",
     "    WHERE d.referencing_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')\n    AND   ISNULL(d.referenced_database_name, N'') <> N'tempdb'\n", "names"),
    ("the user batch does not deny EXECUTE to fix_test in the copy, so a first install that stops after it leaves a grant to public (#137, field-2 finding 2)",
     "DENY EXECUTE TO [fix_test] CASCADE;\nGO\n", "SET NOCOUNT ON;\nGO\n", "first"),
    ("the user batch of master does not deny EXECUTE to fix_test on the procedure (#384 D4)",
     "DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;\nGRANT VIEW", "GRANT VIEW", "first"),
    ("install.sql does not refuse a hidden object that holds a right", "IF @hidden > 0", "IF @hidden < 0", "hidden"),
    ("install.sql refuses a hidden object that holds no right", "AND\n(\n    HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1\n",
     "AND\n(\n    1 = 1\n    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1\n", "hidden"),
    ("install.sql does not look at column grants of a hidden object", "AND   HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE', c.column_name, N'COLUMN') = 1",
     "AND   1 = 0", "hidden"),
    ("install.sql does not look at UPDATE on a hidden table or on its columns",
     ("    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE') = 1\n", "AND   HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE', c.column_name, N'COLUMN') = 1"),
     ("", "AND   1 = 0"), "hidden"),
    ("the start of the changes does not deny EXECUTE to fix_test (#111)",
     "        N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\nEND;\nGO\n", "        N'SET NOCOUNT ON;';\nEND;\nGO\n", "denies"),
    ("the refusal of 50006 does not deny EXECUTE to fix_test",
     "            N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\n    END;\n\n    SELECT\n        @objects", "            N'SET NOCOUNT ON;';\n    END;\n\n    SELECT\n        @objects", "denies"),
    ("the DENY of the start of the changes has no CASCADE, so a grant WITH GRANT OPTION stops it",
     "        N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\nEND;\nGO\n",
     "        N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';\nEND;\nGO\n", "denies"),
    ("the DENY of the refusal of 50006 has no CASCADE",
     "            N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\n    END;\n\n    SELECT\n        @objects",
     "            N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';\n    END;\n\n    SELECT\n        @objects", "denies"),
    ("the start of the changes revokes the user's EXECUTE instead of denying it, so a grant to public stays",
     "        N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\nEND;\nGO\n",
     "        N'REVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM [fix_test] CASCADE;';\nEND;\nGO\n", "denies"),
    ("the refusal of 50006 revokes the user's EXECUTE instead of denying it",
     "            N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';\n    END;\n\n    SELECT\n        @objects",
     "            N'REVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM [fix_test] CASCADE;';\n    END;\n\n    SELECT\n        @objects", "denies"),
    ("EXECUTE is granted before the check of the hidden objects, not in the last batch",
     ("GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test];\n", "EXECUTE [master].sys.sp_executesql\n    N'GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';\nGO\n"),
     ("GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];\nGRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test];\n", "SET NOCOUNT ON;\nGO\n"), "hidden"),
    ("a clean install never grants EXECUTE", "EXECUTE [master].sys.sp_executesql\n    N'GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';\nGO\n", "SET NOCOUNT ON;\nGO\n", "denies"),
    # #384 D2: the database-level DENY EXECUTE in the copy, at the start of the changes and at the refusal of 50006, and the early refusal of a local object
    ("the start of the changes does not deny EXECUTE to fix_test in the copy (#384 D2)",
     "        N'DENY EXECUTE TO [fix_test] CASCADE;';\nEND;\n\nIF EXISTS", "        N'SET NOCOUNT ON;';\nEND;\n\nIF EXISTS", "denies"),
    ("the refusal of 50006 does not deny EXECUTE to fix_test in the copy (#384 D2)",
     "            N'DENY EXECUTE TO [fix_test] CASCADE;';\n    END;\n", "            N'SET NOCOUNT ON;';\n    END;\n", "denies"),

    ("the restore of the harness does not set QUOTED_IDENTIFIER and ANSI_NULLS", None, None, "restore"),
    # #233 item 1 (field-2): the two columns that install.sql prints for the settings of the harness, each read from the wrong place or wrong for 0
    ("install.sql does not refuse a procedure made with QUOTED_IDENTIFIER off", "        m.uses_quoted_identifier = 0\n        OR m.uses_ansi_nulls = 0\n",
     "        m.uses_ansi_nulls = 0\n", "options"),
    ("install.sql does not refuse a procedure made with ANSI_NULLS off", "        m.uses_quoted_identifier = 0\n        OR m.uses_ansi_nulls = 0\n",
     "        m.uses_quoted_identifier = 0\n", "options"),
    # #233 item 3: no install.sql text. The live case that gives a restore a user of its own runs HARNESS_RESTORE_FIXED_LIST instead of HARNESS_RESTORE.
    ("the restore of the harness gives back only the fixed list of grants and denies, so the deny of any other user is lost", None, None, "restore"),
    # #391 part 1: the snapshot table, its rights, its proof and its rows
    ("install.sql makes no snapshot table", "IF OBJECT_ID(N''dbo.fix_test_copy_catalog'', N''U'') IS NULL\nBEGIN\n", "IF 1 = 0\nBEGIN\n", "snaptable"),
    ("install.sql grants SELECT on the snapshot table to public, so the agents' login reads it", "GRANT SELECT ON dbo.fix_test_copy_catalog TO [fix_test];\n",
     "GRANT SELECT ON dbo.fix_test_copy_catalog TO public;\n", "snaptable"),
    ("install.sql grants no SELECT on the snapshot table to fix_test", "GRANT SELECT ON dbo.fix_test_copy_catalog TO [fix_test];\n", "SELECT 1;\n", "snaptable"),
    ("the proof of the snapshot table does not stop the install", "        THROW 50012, @message, 1;\n", "        PRINT @message;\n", "snapproof"),
] + [
    (f"the proof of the snapshot table does not read {right}", f"@{right.lower()} = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.fix_test_copy_catalog', N'OBJECT', N'{right}'), 1)",
     f"@{right.lower()} = 0", "snapproof") for right in ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL")
] + [
    ("install.sql does not take the snapshot", "IF @retake = 1\nOR NOT EXISTS\n", "IF 1 = 0\nAND NOT EXISTS\n", "snaprows"),
    ("the snapshot is keyed by another create_date", "            d.create_date\n        FROM sys.databases AS d\n", "            CONVERT(datetime, '19000101')\n        FROM sys.databases AS d\n", "snaprows"),
    ("the snapshot is keyed by another name", "@copy_name sysname = DB_NAME(),", "@copy_name sysname = N'master',", "snaprows"),
    ("the snapshot rows have no object_id", "            object_id = o.object_id,\n", "            object_id = CONVERT(integer, NULL),\n", "snaprows"),
    ("the snapshot rows have no create_date", "            create_date = o.create_date,\n", "            create_date = CONVERT(datetime, NULL),\n", "snaprows"),
    ("the row count of the snapshot is a count of the rows of sys.partitions", "CONVERT(nvarchar(30), SUM(p.rows))", "CONVERT(nvarchar(30), COUNT_BIG(*))", "snaprows"),
    ("the column list of the snapshot has no column names", "c.column_id, N':', c.name, N':', c.user_type_id", "c.column_id, N':', N'', N':', c.user_type_id", "snaprows"),
    ("the column list of the snapshot has no hash of a computed column", "                                CONVERT(varchar(64), HASHBYTES('SHA2_256', cc.definition), 2)\n",
     "                                N''\n", "snaprows"),
    ("the hash of a module is the hash of an empty text", "            o.create_date,\n            CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2)\n",
     "            o.create_date,\n            CONVERT(varchar(64), HASHBYTES('SHA2_256', N''), 2)\n", "snaprows"),
    ("an extended property has no hash of its value", "CONCAT(e.name, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(4000), e.value)), 2))", "CONCAT(e.name, N'|', N'')", "snaprows"),
    ("a synonym has no base object", "            sy.base_object_name\n", "            N''\n", "snaprows"),
    ("a partition function has no boundary values",
     "N',' + CONVERT(nvarchar(max), CONVERT(nvarchar(4000), r.value))", "N''", "snaprows"),
    ("install.sql does not grant VIEW DEFINITION on the copy to fix_test, so it does not see a type, a sequence or a procedure", "GRANT VIEW DEFINITION TO [fix_test];\nGO\n", "SELECT 1;\nGO\n", "snaprows"),
] + [
    (f"the snapshot holds no {kind} row", old, new, "snaprows") for kind, old, new in (
        ("object", "            kind = 'object',\n", "            kind = 'xobject',\n"),
        ("columns", "            'columns',\n", "            'xcolumns',\n"),
        ("module", "            'module',\n", "            'xmodule',\n"),
        ("row_count", "            'row_count',\n", "            'xrow_count',\n"),
        ("schema", "            'schema',\n", "            'xschema',\n"),
        ("type", "            'type',\n", "            'xtype',\n"),
        ("xml_schema_collection", "            'xml_schema_collection',\n", "            'xxml_schema_collection',\n"),
        ("partition_function", "            'partition_function',\n", "            'xpartition_function',\n"),
        ("partition_scheme", "            'partition_scheme',\n", "            'xpartition_scheme',\n"),
        ("sequence", "            'sequence',\n", "            'xsequence',\n"),
        ("synonym", "            'synonym',\n", "            'xsynonym',\n"),
        ("extended_property", "            'extended_property',\n", "            'xextended_property',\n"))
] + [
    ("a second install takes the snapshot again", "IF @retake = 1\nOR NOT EXISTS\n", "IF 1 = 1\nOR NOT EXISTS\n", "snapsecond"),
    ("retake_snapshot is not read", "IF @retake = 1\nOR NOT EXISTS\n", "IF 1 = 0\nOR NOT EXISTS\n", "snapretake"),
    ("a retake does not delete the rows of the first snapshot", "    DELETE\n        c\n    FROM [master].dbo.fix_test_copy_catalog AS c\n    WHERE c.copy_name = @copy_name;\n\n", "", "snapretake"),
]


def twin_name():
    """The name of the twin that the live installs make (#395): the copy's name and Twin."""
    return SETTINGS["database"] + "Twin"


def twin_values(sql):
    """The values that a script prints as R:name=value lines, as the admin (#395). The script reads the twin and the copy by their names."""
    code, text = live_admin("SET NOCOUNT ON;\nGO\n" + sql + "\nGO\n")
    assert code == 0, text[:600]
    return {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}


def restore_level_sql(copy, level):
    """The T-SQL that puts the copy back to the compatibility level that a live case read before it changed it (a plant changes it, so the restore fails)."""
    return f"ALTER DATABASE [{copy}] SET COMPATIBILITY_LEVEL = {int(level)};\nGO\n"


restore_level_sql_real = restore_level_sql  # the plant of issue 403 replaces restore_level_sql and builds its failing restore with this one


def twin_print(name, expression):
    """One SELECT of a value for twin_values, printed as an R:name=value row."""
    return f"SELECT CONCAT(N'R:{name}=', {expression});\n"


def twin_change_sql():
    """A script that prints what the install changed in the twin of the two tables that the live case makes in the copy."""
    c, t = SETTINGS["database"], twin_name()
    pairs = f"JOIN [{c}].dbo.awl_ctl_parent AS c ON c.Name = t.Name"
    return (twin_print("identity", f"ISNULL((SELECT x.is_identity FROM [{t}].sys.columns AS x WHERE x.object_id = OBJECT_ID(N'[{t}].dbo.awl_ctl_parent') AND x.name = N'Id'), -1)")
            + twin_print("rows", f"(SELECT COUNT_BIG(*) FROM [{t}].dbo.awl_ctl_parent)")
            + twin_print("distinct", f"(SELECT COUNT_BIG(DISTINCT t.Id) FROM [{t}].dbo.awl_ctl_parent AS t)")
            + twin_print("ids_changed", f"(SELECT COUNT_BIG(*) FROM [{t}].dbo.awl_ctl_parent AS t {pairs} WHERE c.Id <> t.Id)")
            + twin_print("dates_changed", f"(SELECT COUNT_BIG(*) FROM [{t}].dbo.awl_ctl_parent AS t {pairs} WHERE c.Created <> t.Created)")
            + twin_print("time_kept", f"(SELECT COUNT_BIG(*) FROM [{t}].dbo.awl_ctl_parent AS t {pairs} WHERE CONVERT(time(3), c.Stamp) = CONVERT(time(3), t.Stamp))")
            + twin_print("joined", f"(SELECT COUNT_BIG(*) FROM [{t}].dbo.awl_ctl_child AS tc JOIN [{t}].dbo.awl_ctl_parent AS tp ON tp.Id = tc.ParentId "
                                    f"JOIN [{c}].dbo.awl_ctl_child AS cc ON cc.Tag = tc.Tag JOIN [{c}].dbo.awl_ctl_parent AS cp ON cp.Id = cc.ParentId WHERE cp.Name = tp.Name)")
            + twin_print("fk", f"(SELECT COUNT_BIG(*) FROM [{t}].sys.foreign_keys AS f WHERE f.name = N'FK_awl_ctl_child' AND f.is_disabled = 0 AND f.is_not_trusted = 0)"))


def twin_posts_sql():
    """A script that pairs each row of dbo.Posts in the copy with its changed row in the twin through Title, a column that the change leaves alone (#395), and prints
    how many rows are paired, how many ids are unchanged, how many distinct non-negative Score values are unchanged, and how many such values there are. A random
    permutation leaves about one in place of each, so a round function that is linear in the half leaves far more."""
    c, t = SETTINGS["database"], twin_name()
    pairs = f"FROM [{c}].dbo.Posts AS c JOIN [{t}].dbo.Posts AS t ON t.Title = c.Title"
    return (twin_print("posts_rows", f"(SELECT COUNT_BIG(*) {pairs})")
            + twin_print("posts_ids_same", f"(SELECT COUNT_BIG(*) {pairs} WHERE t.Id = c.Id)")
            + twin_print("posts_scores", f"(SELECT COUNT_BIG(DISTINCT c.Score) {pairs} WHERE c.Score >= 0)")
            + twin_print("posts_scores_same", f"(SELECT COUNT_BIG(DISTINCT c.Score) {pairs} WHERE c.Score >= 0 AND t.Score = c.Score)"))


TWIN_TABLES = (
    "CREATE TABLE dbo.awl_ctl_parent (Id integer IDENTITY(1,1) NOT NULL CONSTRAINT PK_awl_ctl_parent PRIMARY KEY, Name nvarchar(20) NOT NULL CONSTRAINT UQ_awl_ctl_parent UNIQUE, "
    "Created date NOT NULL, Stamp datetime2(3) NOT NULL);\n"
    "CREATE TABLE dbo.awl_ctl_child (ChildId integer NOT NULL CONSTRAINT PK_awl_ctl_child PRIMARY KEY, Tag nvarchar(20) NOT NULL, "
    "ParentId integer NOT NULL CONSTRAINT FK_awl_ctl_child FOREIGN KEY REFERENCES dbo.awl_ctl_parent (Id));\nGO\n"
    "WITH nums AS (SELECT TOP (40) n = ROW_NUMBER() OVER (ORDER BY o.object_id) FROM sys.all_objects AS o)\n"
    "INSERT dbo.awl_ctl_parent (Name, Created, Stamp) SELECT CONCAT(N'p', nums.n), DATEADD(DAY, nums.n * 37, CONVERT(date, N'20200101')), "
    "DATEADD(SECOND, nums.n * 4321, CONVERT(datetime2(3), N'20200101 03:04:05.678')) FROM nums;\nGO\n"
    "INSERT dbo.awl_ctl_child (ChildId, Tag, ParentId) SELECT p.Id + 100, CONCAT(N'c', p.Id), p.Id FROM dbo.awl_ctl_parent AS p;\nGO\n")


# #395: the modules WITH SCHEMABINDING that the live cases make on awl_ctl_parent in the copy: an indexed view, a view on that view, a view that reads the indexed view
# WITH (NOEXPAND) and an inline function. The settings of the session are the ones that an index on a view needs. The cases remove them at their end, dependents first.
TWIN_MODULES = (
    "SET ARITHABORT ON;\nSET QUOTED_IDENTIFIER ON;\nSET ANSI_NULLS ON;\nSET ANSI_PADDING ON;\nSET ANSI_WARNINGS ON;\nSET CONCAT_NULL_YIELDS_NULL ON;\nSET NUMERIC_ROUNDABORT OFF;\nGO\n"
    "CREATE VIEW dbo.awl_ctl_v1 WITH SCHEMABINDING AS SELECT p.Id, p.Name FROM dbo.awl_ctl_parent AS p;\nGO\n"
    "CREATE UNIQUE CLUSTERED INDEX IX_awl_ctl_v1 ON dbo.awl_ctl_v1 (Id);\nGO\n"
    "CREATE VIEW dbo.awl_ctl_v2 WITH SCHEMABINDING AS SELECT v.Id, v.Name FROM dbo.awl_ctl_v1 AS v WHERE v.Id > 0;\nGO\n"
    "CREATE VIEW dbo.awl_ctl_v3 WITH SCHEMABINDING AS SELECT v.Id FROM dbo.awl_ctl_v1 AS v WITH (NOEXPAND);\nGO\n"
    "CREATE FUNCTION dbo.awl_ctl_f1 () RETURNS TABLE WITH SCHEMABINDING AS RETURN SELECT p.Id FROM dbo.awl_ctl_parent AS p;\nGO\n")


def twin_modules_sql():
    """A script that prints what the twin and the copy hold of those modules (#395): the indexes of the view in the copy and in the twin, how many of the view, its nested view,
    the view that reads it WITH (NOEXPAND) and the function are schema-bound in the twin, and whether the view that reads it WITH (NOEXPAND) and the nested view are there."""
    c, t = SETTINGS["database"], twin_name()
    return (twin_print("copy_indexes", f"(SELECT COUNT_BIG(*) FROM [{c}].sys.indexes AS i WHERE i.object_id = OBJECT_ID(N'[{c}].dbo.awl_ctl_v1') AND i.index_id > 0)")
            + twin_print("twin_indexes", f"(SELECT COUNT_BIG(*) FROM [{t}].sys.indexes AS i WHERE i.object_id = OBJECT_ID(N'[{t}].dbo.awl_ctl_v1') AND i.index_id > 0)")
            + twin_print("bound", f"(SELECT COUNT_BIG(*) FROM [{t}].sys.sql_modules AS m WHERE m.is_schema_bound = 1 AND m.object_id IN "
                                  f"(OBJECT_ID(N'[{t}].dbo.awl_ctl_v1'), OBJECT_ID(N'[{t}].dbo.awl_ctl_v2'), OBJECT_ID(N'[{t}].dbo.awl_ctl_v3'), OBJECT_ID(N'[{t}].dbo.awl_ctl_f1')))")
            + twin_print("v3_twin", f"(SELECT COUNT_BIG(*) FROM [{t}].sys.objects AS o WHERE o.object_id = OBJECT_ID(N'[{t}].dbo.awl_ctl_v3'))")
            + twin_print("v3_copy", f"(SELECT COUNT_BIG(*) FROM [{c}].sys.objects AS o WHERE o.object_id = OBJECT_ID(N'[{c}].dbo.awl_ctl_v3'))")
            + twin_print("nested", f"(SELECT COUNT_BIG(DISTINCT d.referenced_id) FROM [{t}].sys.sql_expression_dependencies AS d WHERE d.referencing_id = OBJECT_ID(N'[{t}].dbo.awl_ctl_v2') "
                                   f"AND d.referenced_id = OBJECT_ID(N'[{t}].dbo.awl_ctl_v1') AND d.is_schema_bound_reference = 1)"))


def twin_snapshot_span(text):
    """(start, end) of the snapshot batch of the twin in the text of install.sql (#395): it repeats the snapshot batch of the copy, so a plant text of that batch is
    in install.sql twice, and a plant counts and changes the first, the copy's. (0, 0) when the text has no twin batch."""
    start = text.find("USE [$(control_db)];\n")
    if start < 0:
        return 0, 0
    return start, text.find("USE [$(copy_db)];\n", start)


def install_count(text, old):
    """How many times the text is in install.sql outside the snapshot batch of the twin."""
    if "USE [$(control_db)];\n" in old:
        return text.count(old)
    start, end = twin_snapshot_span(text)
    return (text[:start] + text[end:]).count(old)


def install_replace(text, old, new):
    """The text with old replaced by new outside the snapshot batch of the twin."""
    if "USE [$(control_db)];\n" in old:
        return text.replace(old, new)
    start, end = twin_snapshot_span(text)
    return text[:start].replace(old, new) + text[start:end] + text[end:].replace(old, new)


def plant_parts(old, new):
    """The (old, new) pairs of a plant: one pair, or several when a plant changes two places of install.sql."""
    return list(zip(old, new)) if isinstance(old, tuple) else [(old, new)]


def problems_process_fake_cuts_only_the_check_row():
    """The process fake (test-data/fake_sqlcmd.py) cuts the cells of the check row at 256 characters on both of its paths (it printed first, or
    it printed at the end), and cuts nothing else: a harness row of 400 characters comes back whole, and so does the first line of a batch
    that does not print the check row. The step runs one batch, and it always names the table of the check row, so the last part calls the
    shim with a batch of its own."""
    problems = Problems()
    names, cut = long_names()
    for printed_first in (False, True):
        step = {"stdout": check_row(**extra("database_permissions_extra", 40, names)), "output_first": printed_first}
        fake = FakeSqlcmd([step], real=True)
        try:
            out = fake.run(fake.document())
            if (out["status"], out["reasons"]) != ("precondition", [DDLADMIN_REASONS[1]]):
                problems.append(f"the process fake (output_first {printed_first}) gave a list of {len(names)} characters as {out.get('reasons')}, not its first {len(cut)}")
        finally:
            fake.close()
    run = harness_row(1, "original", "original") + harness_row(2, "a", "yes") + harness_row(3, "b", "error", error="a" * 300 + "b" * 100)
    fake = FakeSqlcmd(ok_scenario(run), real=True)
    try:
        with no_control():
            out = fake.run(fake.document())
        message = out["variants"][2]["error_message"] if out["status"] == "ok" else out
        if message != "a" * 300:
            problems.append(f"the process fake gave an error_message of 400 characters as {message!r}, not its first 300")
    finally:
        fake.close()
    fake = FakeSqlcmd([{"stdout": "z" * 400 + "\r\n"}], real=True)
    try:
        batch_path = os.path.join(fake.dir.name, "other.sql")
        with open(batch_path, "w", encoding="ascii") as f:
            f.write("SELECT 1;\n")
        shown = subprocess.run([shutil_which("sqlcmd"), "-i", batch_path], capture_output=True, timeout=60).stdout.decode("utf-8").strip()
        if shown != "z" * 400:
            problems.append(f"the process fake cut the first line of a batch that does not print the check row, to {len(shown)} characters")
    finally:
        fake.close()
    return problems


# The planted defects of the process fake: (description, file of test-data, old text, new text). Each runs the case on a copy of test-data.
PROCESS_FAKE_PLANTS = [
    ("the process fake cuts the first line of every batch, not only the batch of the check row", "sqlcmd_width.py",
     ' or "INTO #fix_test_checks" not in batch', ""),
    ("the process fake does not cut on the path that prints first", "fake_sqlcmd.py",
     'if step.get("output_first"):\n    sys.stdout.buffer.write(sqlcmd_width.cut_check_row(batch, step.get("stdout", "")).encode("utf-8"))',
     'if step.get("output_first"):\n    sys.stdout.buffer.write(step.get("stdout", "").encode("utf-8"))'),
    ("the process fake does not cut on the path that prints at the end", "fake_sqlcmd.py",
     'if not step.get("output_first"):\n    sys.stdout.buffer.write(sqlcmd_width.cut_check_row(batch, step.get("stdout", "")).encode("utf-8"))',
     'if not step.get("output_first"):\n    sys.stdout.buffer.write(step.get("stdout", "").encode("utf-8"))'),
]


class ProcessTests(unittest.TestCase):
    """Real processes: the shim and fake sqlcmd, and approval-gate's own command line."""

    def test_the_process_fake_cuts_the_check_row_and_nothing_else(self):
        self.assertEqual(list(problems_process_fake_cuts_only_the_check_row()), [])

    def test_the_real_shim_gets_the_arguments_and_the_batch(self):
        fake = FakeSqlcmd(ok_scenario(), real=True)
        try:
            with no_control():
                out = fake.run(fake.document())
            self.assertEqual((out["status"], out["continue"], out["matching"]), ("ok", True, [2]), out)
            calls = fake.calls()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["args"][calls[0]["args"].index("-s") + 1], S)
            self.assertEqual(calls[0]["password"], PASSWORD)
            self.assertEqual(calls[0]["sqlcmd_variables"], ["SQLCMDPASSWORD"])
            self.assertEqual(decoded_batch_texts(calls[0]["batch"].partition("INSERT #variants")[2])[1::2], [v["variant_sql"] for v in make_action()["payload"]["variants"]])
        finally:
            fake.close()

    def test_a_slow_real_process_with_no_output_keeps_the_claim_at_the_time_limit(self):
        # Nothing was printed before the kill, however long the process took to start, so this does not depend on load. The
        # server was reached, so the variants may have run, and the claim stays.
        fake = FakeSqlcmd([{"stdout": "", "sleep": 3}], real=True)
        try:
            # The step's limit has to be 11 seconds or more, so the kill happens after 1 second here: the real kill, with the real
            # partial output, and not a wait of 11 seconds.
            with mock.patch.object(fix_test, "run_sqlcmd", lambda command, env, timeout: REAL_RUN_SQLCMD(command, env, 1)):
                out = fake.run(fake.document(), timeout_seconds=11)
            self.assertEqual((out["status"], out["reasons"], fake.claim_files()), (
                "error", [f"the call ended before a check row came back, so the variants may have run: sqlcmd did not finish in 11 seconds. {RETRY}"],
                [fake.claim_name()]))
        finally:
            fake.close()

    def test_a_slow_real_process_that_printed_the_checks_is_an_error_at_the_time_limit(self):
        # The partial output of a killed process is what the step judges: the check row came first, so the variants may have run.
        # The limit of the step has to start after the fake has flushed the row, whatever the load. The fake writes a marker
        # file once it has flushed, and this run of the process waits for the marker and only then starts the clock. It is
        # the same Popen and communicate that subprocess.run uses, so the kill and the partial output are the real ones.
        marker_dir = tempfile.TemporaryDirectory()
        marker = os.path.join(marker_dir.name, "flushed")
        fake = FakeSqlcmd([{"stdout": check_row(), "sleep": 3, "output_first": True, "marker": marker}], real=True)
        try:
            def run_after_marker(command, env, timeout):
                with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                    try:
                        waited = time.monotonic()
                        while not os.path.exists(marker):
                            if time.monotonic() - waited > 120:
                                raise AssertionError("the fake did not write its marker in 120 seconds")
                            time.sleep(0.05)
                        process.communicate(timeout=1)
                    except subprocess.TimeoutExpired as expired:
                        process.kill()
                        expired.stdout, expired.stderr = process.communicate()
                        raise
                    except BaseException:
                        process.kill()
                        raise
                    raise AssertionError("the fake finished before the limit")

            with mock.patch.object(fix_test, "run_sqlcmd", run_after_marker):
                out = fake.run(fake.document(), timeout_seconds=11)
            self.assertTrue(os.path.exists(marker))
            self.assertEqual((out["status"], out["reasons"], fake.claim_files()), (
                "error", [f"the checks passed and then the call failed, so the variants may have run: sqlcmd did not finish in 11 seconds. {RETRY}"],
                [fake.claim_name()]))
        finally:
            fake.close()
            marker_dir.cleanup()

    def test_a_real_process_that_ends_at_its_own_time_limit_shows_the_check_row_and_exits_0(self):
        # The shape of the real sqlcmd at -t: exit 0, the check row on stdout, "Timeout expired" on stderr.
        fake = FakeSqlcmd([{"stdout": check_row(), "stderr": "Timeout expired", "exit": 0}], real=True)
        try:
            out = fake.run(fake.document())
            self.assertEqual((out["status"], out["reasons"], fake.claim_files()), (
                "error", [f"the checks passed and then the call failed, so the variants may have run: sqlcmd stopped the batch at its own time limit of 10 seconds. {RETRY}"],
                [fake.claim_name()]))
        finally:
            fake.close()

    def test_the_hash_in_an_approval_gate_request_is_the_hash_fix_test_checks(self):
        for sample in (make_action(), {"kind": "k", "target": "t", "payload": {"x": "café", "y": [1, 2.5, None]}}):
            run = subprocess.run([sys.executable, os.path.join(HERE, "..", "approval-gate", "approval_gate.py"), "request"],
                                 input=json.dumps({"action": sample, "run_key": "k", "approvers": ["a"], "now": "2026-01-15T03:00:00Z",
                                              "resume_url": "http://127.0.0.1:8080/resume/1"}).encode("utf-8"),
                                 capture_output=True)
            self.assertEqual(json.loads(run.stdout)["request"]["payload_hash"], fix_test.payload_hash(sample))


@unittest.skipUnless(REAL_OPENSSL, "openssl is not on PATH, so the real signature is not checked")
class RealSignatureTests(unittest.TestCase):
    """The one case that signs with a throwaway key and lets the real openssl verify, as the approver's signer and the step do."""

    def openssl(self, *args, data=None):
        done = subprocess.run([REAL_OPENSSL, *args], input=data, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_a_token_signed_with_a_throwaway_key_is_verified_by_real_openssl(self):
        with tempfile.TemporaryDirectory() as folder:
            keys = {name: os.path.join(folder, name + ".pem") for name in ("approver", "stranger")}
            for path in keys.values():
                self.openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", path)
            public = os.path.join(folder, "approver.pub.pem")
            self.openssl("pkey", "-in", keys["approver"], "-pubout", "-out", public)
            action = make_action()

            def signed_by(name):
                return lambda signing_input: self.openssl("dgst", "-sha256", "-sign", keys[name], data=signing_input)

            for label, make, want in [
                    ("the approver's key", lambda: make_token(action, signer=signed_by("approver")), ("ok", [])),
                    ("another key", lambda: make_token(action, signer=signed_by("stranger")),
                     ("precondition", ["the signature of the token does not verify against the approver's public key"])),
                    ]:
                fake = FakeSqlcmd(ok_scenario(), fake_openssl=False)
                try:
                    doc = dict(fake.document(action), approval_token=make())
                    out = fake.run(doc, approver_public_key=public)
                    self.assertEqual((out["status"], out["reasons"]), want, label)
                    self.assertEqual(len(fake.calls()), 2 if want[0] == "ok" else 0, label)
                finally:
                    fake.close()
            # The shown claims change after the approver signed: the first two parts differ from what was signed.
            token = make_token(action, signer=signed_by("approver"))
            head, body, signature = token.split(".")
            changed = b64(json.dumps({"iss": "agent-workflows-lab", "sub": OWNER, "exp": int(time.time()) + 99999, "decisions": []}).encode("utf-8"))
            fake = FakeSqlcmd(ok_scenario(), fake_openssl=False)
            try:
                out = fake.run(dict(fake.document(action), approval_token=f"{head}.{changed}.{signature}"), approver_public_key=public)
                self.assertEqual((out["status"], out["reasons"], len(fake.calls())), (
                    "precondition", ["the signature of the token does not verify against the approver's public key"], 0))
            finally:
                fake.close()

    def test_a_signature_not_the_key_size_and_a_key_that_is_not_rsa_never_reach_openssl(self):
        """Issue 251: openssl reads only the key's size of signature bytes and checks with any key kind, so fix_test.py reads the
        key from the PEM itself. Each refusal has its reason and no openssl call; a good signature of each RSA size still passes."""
        action = make_action()
        with tempfile.TemporaryDirectory() as folder:
            def key(name, *options):
                private, public = os.path.join(folder, name + ".pem"), os.path.join(folder, name + ".pub.pem")
                made = subprocess.run([REAL_OPENSSL, "genpkey", *options, "-out", private], capture_output=True)
                if made.returncode != 0:
                    return None, made.stderr.decode("ascii", "replace").strip()[:200]
                self.openssl("pkey", "-in", private, "-pubout", "-out", public)
                return (private, public), None

            def sign(private, signing_input):
                return self.openssl("dgst", "-sha256", "-sign", private, data=signing_input)

            def check(label, token, public, want, openssl_calls):
                calls = []
                fake = FakeSqlcmd(ok_scenario(), fake_openssl=False)
                try:
                    with mock.patch.object(fix_test, "run_openssl", lambda command, real=fix_test.run_openssl: calls.append(command) or real(command)):
                        out = fake.run(dict(fake.document(action), approval_token=token), approver_public_key=public)
                    self.assertEqual((out["status"], out["reasons"], len(calls)), want + (openssl_calls,), label)
                finally:
                    fake.close()

            refused = ("precondition", [fix_test.NOT_VERIFIED])
            rsa = {}
            for bits in (2048, 3072, 4096):
                rsa[bits], problem = key(f"rsa{bits}", "-algorithm", "RSA", "-pkeyopt", f"rsa_keygen_bits:{bits}")
                self.assertIsNone(problem, f"openssl could not make an RSA key of {bits} bits")
            for bits in (1024, 2047):  # #305: a good signature of a real key under 2048 bits is refused with its size, before openssl
                made, problem = key(f"small{bits}", "-algorithm", "RSA", "-pkeyopt", f"rsa_keygen_bits:{bits}")
                self.assertIsNone(problem, f"openssl could not make an RSA key of {bits} bits")
                small = make_token(action, signer=lambda signing_input, private=made[0]: sign(private, signing_input))
                check(f"a good signature of a {bits}-bit key", small, made[1],
                      ("precondition", [fix_test.KEY_TOO_SMALL.format(bits=bits, minimum=2048)]), 0)
            signature_of = {bits: sign(rsa[bits][0], b"x") for bits in rsa}
            for bits, (private, public) in rsa.items():
                good = make_token(action, signer=lambda signing_input, private=private: sign(private, signing_input))
                head, body, text = good.split(".")
                signature = fix_test.b64url_decode(text)
                other = {2048: 3072, 3072: 4096, 4096: 2048}[bits]
                cases = [("a good signature", good, ("ok", []), 1),
                         ("one byte short", f"{head}.{body}.{b64(signature[:-1])}", refused, 0),
                         ("one byte long", f"{head}.{body}.{b64(signature + signature[:1])}", refused, 0),
                         (f"the size of a {other} bit key", f"{head}.{body}.{b64(signature_of[other])}", refused, 0)]
                cases += [(f"{n} characters added to the third part", f"{good}{'A' * n}",  # 1 more than a multiple of 4 is no base64
                           ("precondition", [DOES_NOT_DECODE]) if (len(text) + n) % 4 == 1 else refused, 0) for n in (1, 2, 50)]
                if len(text) % 4:  # the last character has bits that no byte uses: setting one keeps the bytes and changes the text
                    unused = text[:-1] + B64URL[B64URL.index(text[-1]) ^ 1]
                    cases.append(("an unused bit set in the third part", f"{head}.{body}.{unused}",
                                  ("precondition", ["the token's third part is not the standard base64url text of its signature"]), 0))
                for label, token, want, openssl_calls in cases:
                    with self.subTest(f"RSA {bits}: {label}"):
                        check(f"RSA {bits}: {label}", token, public, want, openssl_calls)
            for label, options in (("an EC key", ("-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256")), ("an Ed25519 key", ("-algorithm", "ED25519"))):
                with self.subTest(label):
                    pair, problem = key(label.split()[1].lower(), *options)
                    if pair is None:
                        self.skipTest(f"openssl on this machine cannot make {label}: {problem}")
                    signer = (lambda signing_input: sign(pair[0], signing_input)) if "EC" in label else None
                    token = make_token(action, signer=signer or (lambda signing_input: sign(rsa[2048][0], signing_input)))
                    check(label, token, pair[1], ("precondition", [fix_test.KEY_NOT_RSA]), 0)
            with open(rsa[2048][0], "rb") as f:
                private_text = f.read()
            good = make_token(action, signer=lambda signing_input: sign(rsa[2048][0], signing_input))
            for label, content in (("a PEM that is not a key", b"-----BEGIN PUBLIC KEY-----\nZmFrZQ==\n-----END PUBLIC KEY-----\n"),
                                   ("an empty file", b""), ("the private key named by mistake", private_text),
                                   ("an RSA key with a byte after it", rsa_public_pem(256).replace("-----END", "AA==\n-----END").encode("ascii"))):
                with self.subTest(label):
                    path = os.path.join(folder, "bad-" + hashlib.sha256(label.encode("ascii")).hexdigest()[:12] + ".pem")
                    with open(path, "wb") as f:
                        f.write(content)
                    check(label, good, path, ("precondition", [fix_test.KEY_NOT_READ]), 0)

    def test_openssl_checks_with_the_pem_block_that_was_read_and_not_another_block_of_the_file(self):
        """PR 283 review (field-2): openssl loads PEM blocks that PUBLIC_KEY_PEM skips (a BEGIN line with a space at its end, a
        base64 line with a tab at its end, BEGIN RSA PUBLIC KEY). openssl is given only the block that was read, so a token passes
        only under the key whose kind and size were checked. Since #304 a file of two blocks is refused by the reader with no
        openssl call; a file of one block still gives openssl the block and not the file. Keys made here by openssl."""
        action = make_action()
        with tempfile.TemporaryDirectory() as folder:
            def key(name, bits=None, curve=None):
                private, public = os.path.join(folder, name + ".pem"), os.path.join(folder, name + ".pub.pem")
                options = ("-algorithm", "EC", "-pkeyopt", f"ec_paramgen_curve:{curve}") if curve else ("-algorithm", "RSA", "-pkeyopt", f"rsa_keygen_bits:{bits}")
                self.openssl("genpkey", *options, "-out", private)
                self.openssl("pkey", "-in", private, "-pubout", "-out", public)
                with open(public, "rb") as f:
                    return private, lf(f.read())

            def lf(pem_bytes):
                # OpenSSL on Windows writes a PEM file in text mode, with CRLF line ends. The cases below build their line ends from
                # LF (the CRLF case adds the CR itself, and two cases edit the text at a line feed), so the bytes are read as LF.
                return pem_bytes.replace(b"\r\n", b"\n")

            def token(private, extra=b""):
                good = make_token(action, signer=lambda signing_input: self.openssl("dgst", "-sha256", "-sign", private, data=signing_input))
                head, body, text = good.split(".")
                return f"{head}.{body}.{b64(fix_test.b64url_decode(text) + extra)}", len(fix_test.b64url_decode(text) + extra)

            ec_private, ec_public = key("ec", curve="P-256")
            ec_token, ec_size = token(ec_private)  # header RS256, an ECDSA signature
            rsa_ec_size = key("rsa-ec-size", bits=8 * ec_size)[1]  # an RSA key whose size is the ECDSA signature's
            # The two ECDSA cases lower RSA_MIN_BITS to that key's size, so that the block rule and not the size rule refuses them.
            a_private, a_public = key("a", bits=2048)
            b_private, b_public = key("b", bits=2048)
            a_rsa_public = os.path.join(folder, "a.rsapub.pem")
            self.openssl("rsa", "-in", a_private, "-RSAPublicKey_out", "-out", a_rsa_public)
            with open(a_rsa_public, "rb") as f:
                a_pkcs1 = lf(f.read())
            self.assertIn(b"-----BEGIN RSA PUBLIC KEY-----", a_pkcs1)
            c257 = key("c257", bits=2056)[1]
            ec_lines = ec_public.split(b"\n")
            ec_lines[1] += b"\t"
            one_block, accepted = ("precondition", [fix_test.KEY_MANY_BLOCKS]), ("ok", [])
            cases = [
                ("an EC key with a space after its BEGIN line, then an RSA key of the ECDSA size; an ECDSA signature",
                 ec_public.replace(b"-----\n", b"----- \n", 1) + rsa_ec_size, ec_token, one_block),
                ("an EC key with a tab after a base64 line, then an RSA key of the ECDSA size; an ECDSA signature",
                 b"\n".join(ec_lines) + rsa_ec_size, ec_token, one_block),
                ("a BEGIN RSA PUBLIC KEY block, then an RSA key of 257 bytes; its good signature with one byte added",
                 a_pkcs1 + c257, token(a_private, b"\x00")[0], one_block),
                ("two keys A then B; signed by A", a_public + b_public, token(a_private)[0], one_block),
                ("two keys A then B; signed by B", a_public + b_public, token(b_private)[0], one_block),
                ("the key with CRLF line ends; a good signature", a_public.replace(b"\n", b"\r\n"), token(a_private)[0], accepted),
                ("a note line before the one block; a good signature", b"the approver's key\n" + a_public, token(a_private)[0], accepted),
            ]
            for number, (label, content, text, want) in enumerate(cases):
                with self.subTest(label):
                    path = os.path.join(folder, f"key-file-{number}.pem")
                    with open(path, "wb") as f:
                        f.write(content)
                    calls = []
                    fake = FakeSqlcmd(ok_scenario(), fake_openssl=False)
                    try:
                        with mock.patch.object(fix_test, "RSA_MIN_BITS", 8 * ec_size if number < 2 else fix_test.RSA_MIN_BITS), \
                                mock.patch.object(fix_test, "run_openssl", lambda command, real=fix_test.run_openssl: calls.append(command) or real(command)):
                            out = fake.run(dict(fake.document(action), approval_token=text), approver_public_key=path)
                        self.assertEqual((out["status"], out["reasons"], len(calls)), want + (0 if want == one_block else 1,), label)
                        if calls:
                            self.assertNotIn(path, calls[0], label)
                    finally:
                        fake.close()
            # #305: under the 2048-bit minimum, the RSA key of the ECDSA size, alone in its file
            self.assertEqual(fix_test.rsa_key_size(rsa_ec_size)[2], [fix_test.KEY_TOO_SMALL.format(bits=8 * ec_size, minimum=2048)])


class KeyReaderTests(unittest.TestCase):
    """PR 283 review (field-2): one hand-made key for each rule of rsa_key_size, read with no openssl."""

    def test_each_rule_of_the_key_reader(self):
        modulus, exponent = b"\x00" + b"\xff" * 256, b"\x01\x00\x01"
        oid, null = bytes.fromhex("06092a864886f70d010101"), b"\x05\x00"
        good_rsa = der(0x30, der(0x02, modulus) + der(0x02, exponent))

        def spki(algorithm=oid + null, rsa=good_rsa, bits=b"\x00", after_rsa=b"", after_bits=b"", after_spki=b""):
            return der(0x30, der(0x30, algorithm) + der(0x03, bits + rsa + after_rsa) + after_bits) + after_spki

        def pem(data, end="\n"):
            return ("-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(data).decode("ascii") + "-----END PUBLIC KEY-----\n").replace("\n", end).encode("ascii")

        good, not_read, not_rsa = (256, []), (None, [fix_test.KEY_NOT_READ]), (None, [fix_test.KEY_NOT_RSA])
        blocks = (None, [fix_test.KEY_MANY_BLOCKS])

        def too_small(bits):
            return None, [fix_test.KEY_TOO_SMALL.format(bits=bits, minimum=2048)]

        text = base64.b64encode(spki()).decode("ascii")
        padded = base64.b64encode(spki(rsa=der(0x30, der(0x02, modulus[:-1]) + der(0x02, exponent)))).decode("ascii")
        self.assertTrue(padded.endswith("=") and not text.endswith("="))
        cases = [
            ("the control: rsaEncryption, NULL, two positive INTEGERs", pem(spki()), good),
            ("CRLF line ends", pem(spki(), "\r\n"), good),
            ("two blocks: refused, one block only (#304)", pem(spki()) + rsa_public_pem(100).encode("ascii"), blocks),
            ("a public key, then a private key block (#304)", pem(spki()) + pem(spki()).replace(b"PUBLIC", b"PRIVATE"), blocks),
            ("a private key block, then a public key (#304)", pem(spki()).replace(b"PUBLIC", b"PRIVATE") + pem(spki()), blocks),
            ("two public keys, the same key twice (#304)", pem(spki()) + pem(spki()), blocks),
            ("a note line before the one block", b"the approver's key\n" + pem(spki()), good),
            ("a public key, then a private key block with no END line (#304)",
             pem(spki()) + pem(spki()).replace(b"PUBLIC", b"PRIVATE").split(b"-----END")[0], blocks),
            ("a UTF-8 BOM before the one block", b"\xef\xbb\xbf" + pem(spki()), good),
            ("rsaEncryption with no parameters", pem(spki(algorithm=oid)), not_rsa),
            ("rsaEncryption with an INTEGER for parameters", pem(spki(algorithm=oid + der(0x02, b"\x00"))), not_rsa),
            ("a byte after the bit string, inside the key", pem(spki(after_bits=null)), not_read),
            ("a byte after the key", pem(spki(after_spki=b"\x00")), not_read),
            ("a byte after the RSA key, inside the bit string", pem(spki(after_rsa=b"\x00")), not_read),
            ("a byte after the exponent, inside the RSA key", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, exponent) + b"\x00"))), not_read),
            ("a bit string with an unused bit", pem(spki(bits=b"\x01")), not_read),
            ("a negative modulus", pem(spki(rsa=der(0x30, der(0x02, modulus[1:]) + der(0x02, exponent)))), not_read),
            ("a negative exponent", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x81\x00\x01")))), not_read),
            ("an empty modulus", pem(spki(rsa=der(0x30, der(0x02, b"") + der(0x02, exponent)))), not_read),
            ("an empty exponent", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"")))), not_read),
            # #305 item 3: the exponent is odd and 3 or more (under an exponent of 1 the padded digest verifies as its own signature)
            ("an exponent of 0", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x00")))), not_read),
            ("an exponent of 1", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x01")))), not_read),
            ("an exponent of 2", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x02")))), not_read),
            ("an exponent of 4", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x04")))), not_read),
            ("an even exponent of 65536", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x01\x00\x00")))), not_read),
            ("an exponent of 3", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x03")))), good),
            # #305 item 1: a modulus of RSA_MIN_BITS (2048) bits or more
            ("a modulus of 1024 bits", pem(spki(rsa=der(0x30, der(0x02, b"\x00" + b"\xff" * 128) + der(0x02, exponent)))), too_small(1024)),
            ("a modulus of 2047 bits", pem(spki(rsa=der(0x30, der(0x02, b"\x7f" + b"\xff" * 255) + der(0x02, exponent)))), too_small(2047)),
            ("a modulus of 2048 bits with only its top bit set", pem(spki(rsa=der(0x30, der(0x02, b"\x00\x80" + b"\x00" * 255) + der(0x02, exponent)))), good),
            ("a modulus of 2049 bits is 257 bytes", pem(spki(rsa=der(0x30, der(0x02, b"\x01" + b"\xff" * 256) + der(0x02, exponent)))), (257, [])),
            ("a modulus of 2047 bits with a needless zero byte in front", pem(spki(rsa=der(0x30, der(0x02, b"\x00\x7f" + b"\xff" * 255) + der(0x02, exponent)))), too_small(2047)),
            ("an exponent of more than 64 bits", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x01" + b"\x00" * 7 + b"\x01")))), not_read),
            ("an exponent of 64 bits", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, b"\x00" + b"\xff" * 8)))), good),
            ("the modulus as its own exponent", pem(spki(rsa=der(0x30, der(0x02, modulus) + der(0x02, modulus)))), not_read),
            ("a modulus of zero", pem(spki(rsa=der(0x30, der(0x02, b"\x00") + der(0x02, exponent)))), not_read),
            ("a long length for a short item", pem(spki(rsa=der(0x30, der(0x02, modulus) + b"\x02\x81\x03" + exponent))), not_read),
            ("a long length with a leading zero byte", pem(spki(rsa=der(0x30, b"\x02\x83\x00\x01\x01" + modulus + der(0x02, exponent)))), not_read),
            ("an indefinite length", pem(b"\x30\x80" + spki()[4:] + b"\x00\x00"), not_read),
            ("an item that runs past the data", pem(spki()[:-1]), not_read),
            ("an OCTET STRING in place of the bit string", pem(spki().replace(b"\x03\x82\x01\x0f\x00", b"\x04\x82\x01\x0f\x00", 1)), not_read),
            ("padding inside the base64", f"-----BEGIN PUBLIC KEY-----\n{text[:8]}===={text[8:]}\n-----END PUBLIC KEY-----\n".encode("ascii"), not_read),
            ("base64 text after the padding", f"-----BEGIN PUBLIC KEY-----\n{padded}AAAA\n-----END PUBLIC KEY-----\n".encode("ascii"), not_read),
            ("a character that is not base64", f"-----BEGIN PUBLIC KEY-----\n{text[:8]}.{text[8:]}\n-----END PUBLIC KEY-----\n".encode("ascii"), not_read),
        ]
        for label, content, want in cases:
            with self.subTest(label):
                size, block, reasons = fix_test.rsa_key_size(content)
                self.assertEqual((size, reasons), want, label)
                self.assertEqual(block is None, want[0] is None, label)
        self.assertEqual(fix_test.rsa_key_size(b"the approver's key\n" + pem(spki()))[1], pem(spki()))

    def test_a_key_file_that_cannot_be_read_is_refused_with_no_openssl_call(self):
        calls = []
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(fix_test, "run_openssl", lambda command: calls.append(command)), \
                mock.patch.object(fix_test.shutil, "which", lambda name: "/usr/bin/openssl"):
            for label, path in (("a missing file", os.path.join(folder, "missing.pem")), ("a folder", folder)):
                with self.subTest(label):
                    reasons = fix_test.verify_signature(b"x.y", b"\x01" * 256, path)
                    self.assertEqual(len(reasons), 1, label)
                    self.assertTrue(reasons[0].startswith("the approver's public key file could not be read: "), (label, reasons))
        self.assertEqual(calls, [])


class OfflineTests(unittest.TestCase):
    def test_the_checks_find_nothing_without_a_defect(self):
        self.assertEqual(all_problems(), [])

    def test_no_status_is_empty(self):
        all_problems()
        self.assertEqual(STATUSES - {"ok", "precondition", "unavailable", "error"}, set())
        self.assertEqual(STATUSES, {"ok", "precondition", "unavailable", "error"})

    def test_an_empty_input_is_a_precondition(self):
        out = fix_test.run({}, {})
        self.assertEqual(out["status"], "precondition")
        self.assertIs(out["continue"], False)

    def test_the_command_line_reads_a_file_and_exits_1_unless_ok(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "in.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("not json")
            run = subprocess.run([sys.executable, os.path.join(HERE, "fix_test.py"), path], capture_output=True)
            out = json.loads(run.stdout.decode("ascii"))
            self.assertEqual(run.returncode, 1)
            self.assertEqual((out["status"], out["reasons"]), ("precondition", ["the input could not be read as a JSON object: JSONDecodeError"]))


# The case that must catch each planted defect, by the target it replaces. A defect that only crashes some
# other check, or that a different case catches by accident, does not count.
CATCHER = {
    "check_hash": "problems_hash", "payload_hash": "problems_hash",
    "check_target_text": "problems_target", "check_copy": "problems_target", "check_copy_of": "problems_target",
    "claim": "problems_claim", "build_run_batch": "problems_ok_run_and_batch", "sqlcmd_arguments": "problems_ok_run_and_batch",
    "child_environment": "problems_ok_run_and_batch", "build_gate": "problems_ok_run_and_batch", "VARIANTS_HASH": "problems_ok_run_and_batch", "scrub": "problems_password_is_not_printed",
    "has_match": "problems_no_match", "is_harness_refusal": "problems_harness_errors",
    "check_row_width": "problems_parse", "check_ids": "problems_parse",
    "LOGIN_TIMEOUT": "problems_statuses", "LOGIN_REFUSED": "problems_statuses", "run_sqlcmd": "problems_statuses",
}


def offline_plant_miss(description, name, old, new, case, reason):
    """"" when the case of an offline install plant gives the plant's reason in its first problem, and what is wrong when it does not (#188 item 2). A crash
    of the check is a miss, and the reason is looked for after the case name, so an empty reason or a piece of the case name catches nothing."""
    text = getattr(_THIS, name)
    if install_count(text, old) != 1:
        return f"the plant '{description}' does not match {name}"
    with mock.patch.object(_THIS, name, install_replace(text, old, new)):
        found = case_problems(case)
    if found and found[0].startswith(case + " crashed:"):
        return f"the check {case} crashed on the planted defect '{description}': {found[0]}"
    if not (reason and found and found[0].startswith(case + ": ") and reason in found[0][len(case) + 2:]):
        return f"the planted defect '{description}' was not caught by {case} with the reason '{reason}': {found[:1]}"
    return ""


class PlantedDefectTests(unittest.TestCase):
    def test_the_number_of_planted_defects_is_pinned(self):
        self.assertEqual(len(DEFECTS) + len(RIGHTS_PLANTS) + len(INSTALL_PLANTS) + len(HARNESS_OPTIONS_PLANTS) + len(HARNESS_LEFTOVERS_PLANTS) + len(OFFLINE_INSTALL_PLANTS) + len(FAKE_CUT_PLANTS) + len(PROCESS_FAKE_PLANTS) + len(HELPER_PLANTS) + len(LIVE_UNNAMED_PLANTS) + len(LIVE_CATALOG_PLANTS) + len(LIVE_CONTROL_PLANTS) + len(LIVE_PARITY_PLANTS) + len(LIVE_LEVEL_RESTORE_PLANTS) + len(LIVE_LEVEL_BOTH_FAIL_PLANTS), PLANT_TOTAL)
        self.assertEqual(len(RIGHTS_PLANTS), len(fix_test.RIGHTS_CHECKS))

    def test_each_planted_defect_fails_its_case(self):
        for description, target, replacement, *catcher in DEFECTS:
            catcher = catcher[0] if catcher else CATCHER[target]
            with self.subTest(defect=description), mock.patch.object(fix_test, target, replacement):
                found = case_problems(catcher)
                self.assertTrue(any(p.startswith(catcher + ":") for p in found),
                                f"the planted defect '{description}' was not caught by {catcher}: {found[:3]}")

    def test_each_offline_check_of_install_sql_and_the_restore_is_needed(self):
        for plant in OFFLINE_INSTALL_PLANTS:
            with self.subTest(defect=plant[0]):
                self.assertEqual(offline_plant_miss(*plant), "")

    def test_the_offline_plant_check_refuses_a_plant_caught_for_another_reason(self):
        for description, name, old, new, case, reason in OFFLINE_WRONG_REASONS:
            with self.subTest(defect=description):
                # The control must match once and be caught by its case, so the helper refuses it for its reason and not for a text that does not
                # match or a case that finds nothing (#206 item 2).
                text = getattr(_THIS, name)
                self.assertEqual(install_count(text, old), 1, f"the control '{description}' does not match {name} once")
                with mock.patch.object(_THIS, name, install_replace(text, old, new)):
                    found = case_problems(case)
                self.assertTrue(found and found[0].startswith(case + ": "), f"the control '{description}' is not caught by {case}: {found[:1]}")
                self.assertNotEqual(offline_plant_miss(description, name, old, new, case, reason), "", "the plant check counted a control that it must refuse")
        # #211 item 1: each row above gives one problem, so the rows cannot tell "first" from "any". A stub of case_problems gives two problems with the
        # reason only in the second, so a rule that counts any problem counts it. The helper must count the reason of the stub's first problem, so a
        # refusal is for "first" and not for a stub that the helper does not call.
        def two_problems(checked):
            return [checked + ": another problem comes first", checked + ": the stub reason is in the second problem"]

        name, old, new, case = "INSTALL_TEXT", "PWDCOMPARE(N'', sl.password_hash)", "PWDCOMPARE(N'x', sl.password_hash)", "problems_install_refuses_an_unset_password"
        with self.subTest(defect="G2 with two problems from a stub, the reason in the second"), mock.patch.object(_THIS, "case_problems", two_problems):
            self.assertEqual(offline_plant_miss("G2 with the reason of the stub's first problem", name, old, new, case, "another problem comes first"), "",
                             "the plant check did not count the reason of the first problem of the stub")
            self.assertNotEqual(offline_plant_miss("G2 with two problems from a stub", name, old, new, case, "the stub reason"), "",
                                "the plant check counted a reason that is not in the first problem")

    def test_the_offline_plant_check_refuses_a_text_that_matches_more_than_once(self):
        # #211 item 2: this text is in install.sql twice, and its case, with both replaced, gives the reason in its first problem, so a count rule that
        # takes two matches counts it. It cannot be a row of OFFLINE_WRONG_REASONS, whose texts match once.
        name, old, new, case, reason = "INSTALL_TEXT", "WITH\n    (TABLOCK)\n", "", "problems_install_hidden_check_rights", "has no WITH (TABLOCK)"
        text = getattr(_THIS, name)
        self.assertGreater(text.count(old), 1, f"the control does not match {name} more than once")
        with mock.patch.object(_THIS, name, text.replace(old, new)):
            found = case_problems(case)
        self.assertTrue(found and found[0].startswith(case + ": ") and reason in found[0][len(case) + 2:],
                        f"the control with each match replaced is not caught by {case} with the reason '{reason}': {found[:1]}")
        self.assertNotEqual(offline_plant_miss("both TABLOCK hints of install.sql taken out", name, old, new, case, reason), "",
                            "the plant check counted a plant whose text matches more than once")

    def test_the_offline_plant_check_refuses_a_text_that_does_not_match(self):
        # #214: "once" must not become "at most once". With the text absent the replace changes nothing, and the real case finds nothing, so the reason
        # check refuses it anyway. A stub of case_problems that always gives the reason takes that route away, so only the count rule can refuse it.
        def the_reason_always(checked):
            return [checked + ": the stub reason"]

        name, old, case = "INSTALL_TEXT", "this text is not in install.sql", "problems_install_hidden_check_rights"
        self.assertEqual(getattr(_THIS, name).count(old), 0, f"the control text is in {name}")
        with mock.patch.object(_THIS, "case_problems", the_reason_always):
            self.assertNotEqual(offline_plant_miss("a text that is not in install.sql", name, old, "", case, "the stub reason"), "",
                                "the plant check counted a plant whose text does not match")

    def test_each_planted_defect_of_a_helper_of_this_file_is_needed(self):
        for description, name, value, case in HELPER_PLANTS:
            with self.subTest(defect=description), mock.patch.object(_THIS, name, value):
                found = case_problems(case)
            self.assertTrue(any(p.startswith(case + ":") for p in found), f"the planted defect '{description}' was not caught by {case}: {found[:3]}")

    def test_each_cut_of_the_in_process_fake_is_needed(self):
        for description, owner, name, value, case in FAKE_CUT_PLANTS:
            with self.subTest(defect=description), mock.patch.object(owner, name, value):
                found = case_problems(case)
            self.assertTrue(any(p.startswith(case + ":") for p in found), f"the planted defect '{description}' was not caught by {case}: {found[:3]}")

    def test_each_cut_of_the_process_fake_is_needed(self):
        data = os.path.join(HERE, "test-data")
        for description, name, old, new in PROCESS_FAKE_PLANTS:
            with self.subTest(defect=description), tempfile.TemporaryDirectory() as copy_dir:
                for file_name in ("fake_sqlcmd.py", "sqlcmd_width.py", "fake_openssl.py"):
                    with open(os.path.join(data, file_name), encoding="utf-8", newline="") as f:
                        text = f.read()
                    if file_name == name:
                        self.assertEqual(text.count(old), 1, f"the plant '{description}' does not match {name}")
                        text = text.replace(old, new)
                    with open(os.path.join(copy_dir, file_name), "w", encoding="utf-8", newline="") as f:
                        f.write(text)
                with mock.patch.object(_THIS, "FAKE", os.path.join(copy_dir, "fake_sqlcmd.py")):
                    found = list(problems_process_fake_cuts_only_the_check_row())
                self.assertTrue(found, f"the planted defect '{description}' was not caught by problems_process_fake_cuts_only_the_check_row")

    def test_each_rights_check_is_needed(self):
        cases = {case[0]: case for case in RIGHTS_CASES}
        for position, (name, label) in enumerate(RIGHTS_PLANTS):
            with self.subTest(defect=f"no {name} check"), mock.patch.object(fix_test, "RIGHTS_CHECKS", without_check(position)):
                found = []
                rights_case(found, cases[label])
                self.assertTrue(found, f"the planted defect 'no {name} check' was not caught by its case of problems_rights, '{label}'")


# ---- live ----

def live_settings():
    """The live settings file: FIX_TEST_SETTINGS, or ~/.step-runner/fix-test-live.json. It holds the harness hash that install.sql
    printed, so a live case fails on a harness that changed, and it names the password file and the approver's public key."""
    path = os.environ.get("FIX_TEST_SETTINGS", os.path.expanduser("~/.step-runner/fix-test-live.json"))
    if not os.path.exists(path) or not os.environ.get("FIX_TEST_APPROVER_KEY") or not os.environ.get("FIX_TEST_ADMIN_SQLCMD") or not REAL_OPENSSL:
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def live_action(settings, variants, runs=2):
    return {"kind": "compare_query_variants", "target": f"{settings['server']}/{settings['database']}",
            "payload": {"finding_id": "f1", "source": {"server": "s", "database": settings["copy_of"], "query_id": 1},
                        "copy": {"server": settings["server"], "database": settings["database"]}, "runs": runs,
                        "result_columns": None, "variants": variants}}


def live_with_hash(settings):
    """The settings as the file has them: the harness hash is the one that install.sql printed, never read from the copy."""
    return dict(settings)


def live_read_hash(settings):
    """The hash of the procedure in master now, read through the login (install.sql gave it VIEW DEFINITION there). Only for the case that changes it."""
    password, problem = fix_test.read_password(settings)
    text = fix_test.call_sqlcmd("SET NOCOUNT ON;\nSELECT CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2)\nFROM master.sys.sql_modules AS m\n"
                                "WHERE m.object_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants');\n", settings, password)
    return text.strip()


def live_sign(signing_input):
    """RS256 with the throwaway approver key of FIX_TEST_APPROVER_KEY, by the real openssl."""
    done = subprocess.run([REAL_OPENSSL, "dgst", "-sha256", "-sign", os.environ["FIX_TEST_APPROVER_KEY"]], input=signing_input, capture_output=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def live_config(settings, folder, **changes):
    """The settings of a live run: the result folder is a new one for each run, so a claim of an earlier run is never met."""
    return dict(live_with_hash(settings), result_dir=folder, **changes)


def live_document(settings, action, folder, token_action=None):
    digest = approval_gate.payload_hash(action)
    token = make_token(token_action or action, signer=live_sign, claims={"sub": settings["approver_key_owner"]})
    return {"run_key": RUN_KEY, "request_id": approval_gate.request_id_for(RUN_KEY, digest), "payload_hash": digest, "action": action,
            "approval_token": token}


def live_run(settings, variants, request_id, config=None, runs=2):
    """The whole step, with every check, against the lab SQL Server 2025, with a token that the throwaway approver key signed."""
    action = live_action(settings, variants, runs)
    with tempfile.TemporaryDirectory() as folder:
        return fix_test.run(live_document(settings, action, folder), dict(config or live_with_hash(settings), result_dir=folder))


def live_admin(sql):
    """(exit code, output) of one script run by the admin wrapper, which checks the server name before it runs anything."""
    admin = os.environ["FIX_TEST_ADMIN_SQLCMD"]
    prefix = [sys.executable, admin] if admin.endswith(".py") else [admin]
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "admin.sql")
        with open(path, "w", encoding="ascii") as f:
            f.write(sql)
        done = subprocess.run(prefix + ["-b", "-i", path], capture_output=True)
    return done.returncode, (done.stdout + done.stderr).decode("utf-8", "replace")


# The procedure in master is saved in a table of master before a case changes it, and put back by running the saved text. A case changes it
# with ALTER, which keeps its grants. The restore drops it and runs the saved text as it was, so the hash is the installed one,
# and then it gives back every grant and deny that the harness held when it was saved, for every user (#233). The admin session turns QUOTED_IDENTIFIER off (the ODBC sqlcmd does,
# unless it gets -I), and the hash of the text does not cover that setting, so the restore sets both options on before it makes the
# harness again, and compares uses_quoted_identifier and uses_ansi_nulls in sys.sql_modules with the values saved first (#76, N8).
HARNESS_SAVED = (
    "DECLARE @t nvarchar(max) =\n"
    "(\n"
    "    SELECT TOP (1)\n"
    "        b.definition\n"
    "    FROM dbo.awl_harness_backup AS b\n"
    ");\n"
)
HARNESS_AS_ALTER = HARNESS_SAVED + "SET @t = STUFF(@t, 1, CHARINDEX(N'PROCEDURE', @t) - 1, N'ALTER ');\nSET QUOTED_IDENTIFIER ON;\nSET ANSI_NULLS ON;\n"
HARNESS_SAVE = (
    "IF OBJECT_ID(N'dbo.awl_harness_backup', N'U') IS NULL\n"
    "BEGIN\n"
    "    CREATE TABLE dbo.awl_harness_backup\n"
    "    (\n"
    "        definition nvarchar(max) NOT NULL,\n"
    "        uses_quoted_identifier bit NOT NULL,\n"
    "        uses_ansi_nulls bit NOT NULL\n"
    "    );\n"
    "\n"
    "    INSERT\n"
    "        dbo.awl_harness_backup\n"
    "    (\n"
    "        definition,\n"
    "        uses_quoted_identifier,\n"
    "        uses_ansi_nulls\n"
    "    )\n"
    "    SELECT\n"
    "        OBJECT_DEFINITION(m.object_id),\n"
    "        m.uses_quoted_identifier,\n"
    "        m.uses_ansi_nulls\n"
    "    FROM sys.sql_modules AS m\n"
    "    WHERE m.object_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants');\n"
    "\n"
    "    CREATE TABLE dbo.awl_harness_permissions\n"
    "    (\n"
    "        principal_name sysname NOT NULL,\n"
    "        state_desc nvarchar(60) NOT NULL,\n"
    "        permission_name nvarchar(128) NOT NULL\n"
    "    );\n"
    "\n"
    "    INSERT\n"
    "        dbo.awl_harness_permissions\n"
    "    (\n"
    "        principal_name,\n"
    "        state_desc,\n"
    "        permission_name\n"
    "    )\n"
    "    SELECT\n"
    "        pr.name,\n"
    "        p.state_desc,\n"
    "        p.permission_name\n"
    "    FROM sys.database_permissions AS p\n"
    "    JOIN sys.database_principals AS pr\n"
    "      ON pr.principal_id = p.grantee_principal_id\n"
    "    WHERE p.class = 1\n"
    "    AND   p.major_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants')\n"
    "    AND   p.minor_id = 0;\n"
    "END;\n"
    "GO\n"
)
HARNESS_SET_OPTIONS = "    SET QUOTED_IDENTIFIER ON;\n    SET ANSI_NULLS ON;\n"
HARNESS_REMAKE = (
    "IF OBJECT_ID(N'dbo.awl_harness_backup', N'U') IS NOT NULL\n"
    "BEGIN\n" + HARNESS_SAVED
    + "    IF OBJECT_ID(N'dbo.sp_CompareQueryVariants', N'P') IS NOT NULL\n"
    "    BEGIN\n"
    "        DROP PROCEDURE dbo.sp_CompareQueryVariants;\n"
    "    END;\n"
    "\n"
    "\n" + HARNESS_SET_OPTIONS
    + "    EXECUTE sys.sp_executesql\n"
    "        @t;\n"
    "END;\n"
    "GO\n"
)
# The fixed list that the restore gave back before #233: only fix_test and awl_agents, so a deny that install.sql made for the agents' own user was lost.
# It stays as the text of the plant of the live case that gives a restore a user of its own, and nothing else uses it.
HARNESS_REGRANT_FIXED_LIST = (
    "GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];\n"
    "GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test];\n"
    "DENY ALTER ON dbo.sp_CompareQueryVariants TO [fix_test];\n"
    "DENY ALTER ON dbo.sp_CompareQueryVariants TO [awl_agents];\n"
    "DENY CONTROL ON dbo.sp_CompareQueryVariants TO [awl_agents];\n"
    "DENY TAKE OWNERSHIP ON dbo.sp_CompareQueryVariants TO [awl_agents];\n"
    "GO\n"
)
# Every grant and deny that the harness held when HARNESS_SAVE ran, for every principal, as HARNESS_SAVE read them (#233). The DROP of the
# restore takes them all, and this gives them back, so the harness has what install.sql gave it, for the agents' own user too.
HARNESS_REGRANT = (
    "IF OBJECT_ID(N'dbo.awl_harness_backup', N'U') IS NOT NULL\n"
    "BEGIN\n"
    "    DECLARE @g nvarchar(max) = N'';\n"
    "\n"
    "    SELECT\n"
    "        @g += CASE p.state_desc\n"
    "                  WHEN N'GRANT_WITH_GRANT_OPTION'\n"
    "                  THEN N'GRANT '\n"
    "                  ELSE p.state_desc + N' '\n"
    "              END\n"
    "              + p.permission_name + N' ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(p.principal_name)\n"
    "              + CASE p.state_desc\n"
    "                    WHEN N'GRANT_WITH_GRANT_OPTION'\n"
    "                    THEN N' WITH GRANT OPTION'\n"
    "                    ELSE N''\n"
    "                END\n"
    "              + N';' + NCHAR(10)\n"
    "    FROM dbo.awl_harness_permissions AS p;\n"
    "\n"
    "    EXECUTE sys.sp_executesql\n"
    "        @g;\n"
    "END;\n"
    "GO\n"
)
# The compare comes last, so that the grants are back before it throws. The saved table stays when it throws, so a restore can follow.
HARNESS_COMPARE = (
    "IF OBJECT_ID(N'dbo.awl_harness_backup', N'U') IS NOT NULL\n"
    "BEGIN\n"
    "    DECLARE @changed bigint =\n"
    "    (\n"
    "        SELECT\n"
    "            COUNT_BIG(*)\n"
    "        FROM sys.sql_modules AS m\n"
    "        CROSS JOIN dbo.awl_harness_backup AS b\n"
    "        WHERE m.object_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants')\n"
    "        AND   NOT\n"
    "        (\n"
    "            m.uses_quoted_identifier = b.uses_quoted_identifier\n"
    "            AND m.uses_ansi_nulls = b.uses_ansi_nulls\n"
    "        )\n"
    "    );\n"
    "\n"
    "    IF @changed > 0\n"
    "    BEGIN\n"
    "        THROW 51000, N'The restored harness has other QUOTED_IDENTIFIER or ANSI_NULLS settings than the one that was installed.', 1;\n"
    "    END;\n"
    "\n"
    "    DROP TABLE dbo.awl_harness_backup;\n"
    "    DROP TABLE dbo.awl_harness_permissions;\n"
    "END;\n"
    "GO\n"
)
HARNESS_RESTORE = HARNESS_REMAKE + HARNESS_REGRANT + HARNESS_COMPARE
# The restore that gives back the fixed list only, as a plant (#233 item 3). It has no compare, so it leaves both saved tables, and the HARNESS_RESTORE in
# the finally of the case still finds them and gives every permission back. With the compare of c027c43 the plant dropped the tables and left the harness
# with the fixed list only.
HARNESS_RESTORE_FIXED_LIST = HARNESS_REMAKE + HARNESS_REGRANT_FIXED_LIST
# The restore without the two SET lines, as a plant: the admin session keeps QUOTED_IDENTIFIER off, and the compare must see it.
HARNESS_RESTORE_WITHOUT_SET = HARNESS_REMAKE.replace(HARNESS_SET_OPTIONS, "") + HARNESS_REGRANT + HARNESS_COMPARE

# The two settings of the installed harness, read once before the first harness case (#221). A harness made with QUOTED_IDENTIFIER or
# ANSI_NULLS off (the ODBC sqlcmd does that without -I) makes HARNESS_RESTORE put it back with both on, so the compare throws, the saved
# table stays, and each later harness case compares with the old value and fails in its teardown. The check stops them all at once.
HARNESS_OPTIONS_SQL = (
    "DECLARE\n"
    "    @quoted_identifier bit,\n"
    "    @ansi_nulls bit;\n"
    "\n"
    "SELECT\n"
    "    @quoted_identifier = m.uses_quoted_identifier,\n"
    "    @ansi_nulls = m.uses_ansi_nulls\n"
    "FROM sys.sql_modules AS m\n"
    "WHERE m.object_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants');\n"
    "\n"
    "PRINT N'harness_options ' + COALESCE(CONVERT(nvarchar(1), @quoted_identifier), N'none') + N' ' + COALESCE(CONVERT(nvarchar(1), @ansi_nulls), N'none');\n"
)
# Planted defects of the check above, each (description, text in HARNESS_OPTIONS_SQL, its replacement). The live case
# test_the_check_of_the_harness_options_names_the_setting_that_is_off must fail on each.
HARNESS_OPTIONS_PLANTS = [
    ("the check reads uses_quoted_identifier as the ANSI_NULLS setting", "@ansi_nulls = m.uses_ansi_nulls", "@ansi_nulls = m.uses_quoted_identifier"),
    ("the check never sees the harness, so it reports no setting", "WHERE m.object_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants');", "WHERE 1 = 0;"),
    ("the check reports ANSI_NULLS as on whatever the harness has", "@ansi_nulls = m.uses_ansi_nulls", "@ansi_nulls = 1"),
]
HARNESS_OPTIONS_TAIL = ("so every harness case would fail in a chain through dbo.awl_harness_backup. Make the harness again with both options on, for example "
                        "with the ODBC sqlcmd -I or in SSMS, run install.sql again, and run the live cases again.")
# The two saved tables of an earlier run (#237 finding 2). A run that stopped halfway leaves them, the first restore of the next run then drops the harness and
# stops at the old table before it gives any grant back, so fix_test loses EXECUTE and the step cases fail too (#221 again). The check says it once, up front.
HARNESS_LEFTOVERS_SQL = (
    "PRINT N'harness_leftovers '\n"
    "    + CASE\n"
    "          WHEN OBJECT_ID(N'dbo.awl_harness_backup', N'U') IS NULL\n"
    "          THEN N'no'\n"
    "          ELSE N'yes'\n"
    "      END\n"
    "    + N' '\n"
    "    + CASE\n"
    "          WHEN OBJECT_ID(N'dbo.awl_harness_permissions', N'U') IS NULL\n"
    "          THEN N'no'\n"
    "          ELSE N'yes'\n"
    "      END;\n"
)
HARNESS_CHECK_SQL = HARNESS_OPTIONS_SQL + "\n" + HARNESS_LEFTOVERS_SQL
# Planted defects of the check of the leftover tables, each (description, text in HARNESS_LEFTOVERS_SQL, its replacement). The live case
# test_the_check_of_the_harness_names_the_tables_of_an_earlier_run must fail on each.
HARNESS_LEFTOVERS_PLANTS = [
    ("the check looks for the permissions table where it looks for the backup table", "OBJECT_ID(N'dbo.awl_harness_backup', N'U')", "OBJECT_ID(N'dbo.awl_harness_permissions', N'U')"),
    ("the check never sees the permissions table", "OBJECT_ID(N'dbo.awl_harness_permissions', N'U')", "NULL"),
]
HARNESS_LEFTOVERS_TAIL = (" already in master (a run of these cases that stopped halfway leaves such a table), so the first restore would drop the harness and stop "
                          "before it gives any grant back, and every harness case would fail in a chain. Put the harness back, drop both dbo.awl_harness_backup and "
                          "dbo.awl_harness_permissions, run install.sql for each agents' user, and run the live cases again.")


def harness_options_problem(code, text, leftovers=True):
    """None when the output says that both settings are on and that neither saved table is in the copy, else the one reason that every harness case
    fails with. The settings come first. `leftovers` is False for the case that makes the saved tables itself and reads the settings only (#237 finding 2)."""
    found = re.search(r"harness_options (\w+) (\w+)", text)
    if code != 0 or found is None:
        return f"the check of the QUOTED_IDENTIFIER and ANSI_NULLS settings of dbo.sp_CompareQueryVariants did not run (exit code {code}): {text.strip()[:200]}"
    quoted, nulls = found.groups()
    if "none" in (quoted, nulls):
        return "dbo.sp_CompareQueryVariants is not in master, so the harness cases cannot run: install it from DarlingData in master with sqlcmd -I and run install.sql"
    off = [name for name, value in (("QUOTED_IDENTIFIER", quoted), ("ANSI_NULLS", nulls)) if value != "1"]
    if off:
        return (f"dbo.sp_CompareQueryVariants was made with {' and '.join(off)} off (sys.sql_modules: uses_quoted_identifier {quoted}, uses_ansi_nulls {nulls}), "
                + HARNESS_OPTIONS_TAIL)
    if not leftovers:
        return None
    left = re.search(r"harness_leftovers (\w+) (\w+)", text)
    if left is None:
        return f"the check for the saved tables of an earlier run did not run (exit code {code}): {text.strip()[:200]}"
    tables = [name for name, value in (("dbo.awl_harness_backup", left.group(1)), ("dbo.awl_harness_permissions", left.group(2))) if value != "no"]
    if not tables:
        return None
    return f"{' and '.join(tables)} {'is' if len(tables) == 1 else 'are'}" + HARNESS_LEFTOVERS_TAIL


_REAL_HARNESS_OPTIONS_PROBLEM = harness_options_problem


def harness_options_problem_without_the_exit_code(code, text, leftovers=True):
    """The plant of #233 item 2: the check as it was with `code != 0 or` taken out of its first test, so a row in the output counts whatever the exit code."""
    return _REAL_HARNESS_OPTIONS_PROBLEM(0 if re.search(r"harness_options (\w+) (\w+)", text) else code, text, leftovers)


def harness_options_problem_without_the_permissions_table(code, text, leftovers=True):
    """A plant of #237 finding 2: the check that never sees dbo.awl_harness_permissions, so a leftover permissions table gives no reason."""
    return _REAL_HARNESS_OPTIONS_PROBLEM(code, re.sub(r"(harness_leftovers \w+) \w+", r"\1 no", text), leftovers)


def harness_options_problem_without_the_leftovers(code, text, leftovers=True):
    """A plant of #237 finding 2: the check that reads no row of leftover tables, so a run that stopped halfway gives no reason."""
    return _REAL_HARNESS_OPTIONS_PROBLEM(code, text, False)


def harness_options_now(check_sql=HARNESS_CHECK_SQL, leftovers=True):
    """The problem with the installed harness, or None, read now through the admin program. The settings come first, then the saved tables of an earlier run."""
    code, text = live_admin(USE_MASTER + check_sql)
    return harness_options_problem(code, text, leftovers)


_HARNESS_OPTIONS_SEEN = []


def require_harness_options(case):
    """The first harness case reads the settings, and every harness case fails with that one reason when one is off (#221)."""
    if not _HARNESS_OPTIONS_SEEN:
        _HARNESS_OPTIONS_SEEN.append(harness_options_now())
    if _HARNESS_OPTIONS_SEEN[0] is not None:
        case.fail(_HARNESS_OPTIONS_SEEN[0])


def require_harness_options_that_skips(case):
    """The plant of #256 item 2 (P4): the check as it is, but `case.skipTest` where it has `case.fail`."""
    if not _HARNESS_OPTIONS_SEEN:
        _HARNESS_OPTIONS_SEEN.append(harness_options_now())
    if _HARNESS_OPTIONS_SEEN[0] is not None:
        case.skipTest(_HARNESS_OPTIONS_SEEN[0])


def require_harness_options_with_a_fixed_reason(case):
    """The plant of #269: the check as it is, but it fails with a fixed message where it has `_HARNESS_OPTIONS_SEEN[0]`, so only the reason check
    of problems_each_harness_case_fails_with_the_one_reason_and_runs_nothing can tell it from the check."""
    if not _HARNESS_OPTIONS_SEEN:
        _HARNESS_OPTIONS_SEEN.append(harness_options_now())
    if _HARNESS_OPTIONS_SEEN[0] is not None:
        case.fail("a harness setting is off")


USE_MASTER = "USE [master];\nGO\n"
TOP50 = "SELECT TOP (50) p.Id, p.Score FROM dbo.Posts AS p ORDER BY p.Score DESC, p.Id;"
SETTINGS = live_settings()
INSTALL_SQL = os.path.join(HERE, "install.sql")
with open(INSTALL_SQL, encoding="utf-8", newline="") as _f:
    INSTALL_TEXT = _f.read()
_THIS = sys.modules[__name__]
# The DENY of the user batch of install.sql with the GO after it, up to the role batch, and the tail of the script from it (#154, for the plants of t4).
USER_DENY = "DENY EXECUTE TO [fix_test] CASCADE;\nGO\n\n"


def cut_out(text, start, end):
    """The part of text from the first `start` through the next `end`, or an empty text when either is missing. A changed install.sql makes the
    cases name the problem and the plants that need the cut fail by name, where str.index stopped the whole file at import (#157 finding 3)."""
    first = text.find(start)
    last = text.find(end, first) if first >= 0 else -1
    return text[first:last + len(end)] if last >= 0 else ""


_MOVED = INSTALL_TEXT.find(USER_DENY + "ALTER ROLE db_datareader")
MOVED_DENY_TAIL = INSTALL_TEXT[_MOVED:] if _MOVED >= 0 else ""
LAST_GRANT = "EXECUTE [master].sys.sp_executesql\n    N'GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';\nGO\n"
# The guard batch of install.sql (#472): from its DECLARE to the END of its refusal, cut out of the script for the plants of t5.
# The branch of the guard that refuses a password of only spaces, up to the end of its message (#514 finding 2).
SPACES_BRANCH = cut_out(INSTALL_TEXT, "            WHEN EXISTS\n", "then run ALTER LOGIN fix_test ENABLE.'\n")
LOGIN_GUARD = cut_out(INSTALL_TEXT, "DECLARE\n    @message", "THROW 50008, @message, 1;\nEND;\n")
# The guard batch with its comments taken out (#514, field-2 finding 1): the one text that the case reads it against.
GUARD_PINNED = r"""DECLARE
    @message nvarchar(400) = NULL,
    @password nvarchar(128) = N'',
    @sql nvarchar(max) = N'';

SELECT
    @message =
        CASE
            WHEN sl.password_hash IS NULL
            THEN N'The runner cannot read the password hash of fix_test, so the password was not checked and the login is now disabled. Run this script as a login with CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION), set the variable fix_test_password in the environment, and run this again.'
            WHEN PWDCOMPARE(N'', sl.password_hash) = 1
            THEN N'The password of fix_test is not set, so the login is now disabled. Set the variable fix_test_password in the environment, with a value that is not empty, run this again, then run ALTER LOGIN fix_test ENABLE.'
            WHEN EXISTS
                 (
                     SELECT
                         1/0
                     FROM
                     (
                         SELECT TOP (128)
                             n = ROW_NUMBER() OVER (ORDER BY ac.object_id, ac.column_id)
                         FROM sys.all_columns AS ac
                     ) AS numbers
                     WHERE PWDCOMPARE(SPACE(numbers.n), sl.password_hash) = 1
                 )
            THEN N'The password of fix_test is only spaces, so the login is now disabled. Set the variable fix_test_password in the environment, with a value that has a character other than a space, run this again, then run ALTER LOGIN fix_test ENABLE.'
            WHEN PWDCOMPARE(N'$' + N'(fix_test_password)', sl.password_hash) = 1
            THEN N'The password of fix_test is not set, so the login is now disabled. Set the variable fix_test_password in the environment, with a value that is not empty, run this again, then run ALTER LOGIN fix_test ENABLE.'
        END
FROM sys.sql_logins AS sl
WHERE sl.name = N'fix_test';

IF @message IS NOT NULL
BEGIN
    ALTER LOGIN
        [fix_test]
    DISABLE;

    SELECT
        @password = CONVERT(nvarchar(64), CRYPT_GEN_RANDOM(32), 2) + N'-a!';

    SELECT
        @sql = N'ALTER LOGIN [fix_test] WITH PASSWORD = N''' + @password + N''';';

    EXECUTE sys.sp_executesql
        @sql;

    THROW 50008, @message, 1;
END;
"""
# The batch of install.sql that makes the user, up to its DENY and the GO after it (#157, for the plants of t4 that change how the DENY runs).
USER_BATCH = cut_out(INSTALL_TEXT, "IF USER_ID(N'fix_test') IS NULL\nBEGIN\n    CREATE USER", USER_DENY)
# Planted defects of the offline cases above, each (description, name of the text that it changes in this file, old, new, case, reason). The text
# is install.sql (INSTALL_TEXT) or a part of the restore of the harness.
OFFLINE_INSTALL_PLANTS = [
    ("t1: a plant text that is not in install.sql", "INSTALL_TEXT", "            d.referenced_database_name IS NOT NULL\n", "", "problems_install_plants_match_the_text", "is in install.sql 0 times"),
    ("t1: a plant text that is in install.sql twice", "INSTALL_TEXT", "            d.referenced_database_name IS NOT NULL\n",
     "            d.referenced_database_name IS NOT NULL\n            d.referenced_database_name IS NOT NULL\n", "problems_install_plants_match_the_text", "is in install.sql 2 times"),
    ("t2: the hidden check does not ask EXECUTE", "INSTALL_TEXT", "(\n    HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1\n",
     "(\n    1 = 0\n", "problems_install_hidden_check_rights", "does not have the whole WHERE text of the check of the hidden objects once"),
    ("t2: the hidden check leaves the harness out of EXECUTE (#384 D3)", "INSTALL_TEXT", "(\n    HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1\n",
     "(\n    a.object_id <> OBJECT_ID(N'dbo.sp_CompareQueryVariants')\n    AND HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1\n", "problems_install_hidden_check_rights", "does not have the whole WHERE text of the check of the hidden objects once"),
    ("t2: the hidden check does not look at the columns", "INSTALL_TEXT", "AND   HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE', c.column_name, N'COLUMN') = 1",
     "AND   1 = 0", "problems_install_hidden_check_rights", "does not have the whole WHERE text of the check of the hidden objects once"),
] + [
    (f"t2: the hidden check does not ask {right}", "INSTALL_TEXT", f"    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'{right}') = 1\n", "    OR 1 = 0\n",
     "problems_install_hidden_check_rights", "does not have the whole WHERE text of the check of the hidden objects once") for right in fix_test.CHANGING_RIGHTS
] + [
    ("t3: the restore does not set QUOTED_IDENTIFIER", "HARNESS_RESTORE", "    SET QUOTED_IDENTIFIER ON;\n", "", "problems_restore_sets_both_options", "does not run SET QUOTED_IDENTIFIER ON; before it runs the saved text"),
    ("t3: the restore does not set ANSI_NULLS", "HARNESS_RESTORE", "    SET ANSI_NULLS ON;\n", "", "problems_restore_sets_both_options", "does not run SET ANSI_NULLS ON; before it runs the saved text"),
    ("t3: the restore sets the options after the saved text ran", "HARNESS_RESTORE", HARNESS_SET_OPTIONS + "    EXECUTE sys.sp_executesql\n        @t;\n",
     "    EXECUTE sys.sp_executesql\n        @t;\n" + HARNESS_SET_OPTIONS, "problems_restore_sets_both_options", "does not run SET QUOTED_IDENTIFIER ON; before it runs the saved text"),
    ("t3: the compare does not look at QUOTED_IDENTIFIER", "HARNESS_COMPARE", "m.uses_quoted_identifier = b.uses_quoted_identifier", "1 = 1",
     "problems_restore_sets_both_options", "does not compare uses_quoted_identifier"),
    ("t3: the compare does not look at ANSI_NULLS", "HARNESS_COMPARE", "m.uses_ansi_nulls = b.uses_ansi_nulls", "1 = 1", "problems_restore_sets_both_options", "does not compare uses_ansi_nulls"),
    ("t2: the INSERT into #objects has no TABLOCK", "INSTALL_TEXT", "INSERT\n    #objects\nWITH\n    (TABLOCK)\n", "INSERT\n    #objects\n",
     "problems_install_hidden_check_rights", "the INSERT into #objects has no WITH (TABLOCK)"),
    ("t2: the INSERT into #columns has no TABLOCK", "INSTALL_TEXT", "INSERT\n    #columns\nWITH\n    (TABLOCK)\n", "INSERT\n    #columns\n",
     "problems_install_hidden_check_rights", "the INSERT into #columns has no WITH (TABLOCK)"),
    # The plants of the review of PR 102 that passed every case: a line that no right test can see, a test in a comment, and a restore line in a comment.
    ("t2: an extra condition after the DELETE test", "INSTALL_TEXT", "    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'DELETE') = 1\n",
     "    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'DELETE') = 1\n    AND 1 = 0\n", "problems_install_hidden_check_rights", "does not have the whole WHERE text of the check of the hidden objects once"),
    ("t2: the INSERT test is in a block comment", "INSTALL_TEXT", "    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'INSERT') = 1\n",
     "    /* OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'INSERT') = 1 */\n", "problems_install_hidden_check_rights", "does not have the whole WHERE text of the check of the hidden objects once"),
    ("t2: EXECUTE AS USER is in a block comment, so the check runs as the login of the script", "INSTALL_TEXT",
     "EXECUTE AS USER = N'fix_test';\n\nSELECT\n    @hidden", "/* EXECUTE AS USER = N'fix_test'; */\n\nSELECT\n    @hidden", "problems_install_hidden_check_rights", "has no EXECUTE AS USER"),
    ("t2: #columns is filled after EXECUTE AS USER", "INSTALL_TEXT", "INSERT\n    #columns\n",
     "EXECUTE AS USER = N'fix_test';\n\nINSERT\n    #columns\n", "problems_install_hidden_check_rights", "does not fill #columns before EXECUTE AS USER"),
    ("t3: SET ANSI_NULLS ON of the restore is in a block comment", "HARNESS_RESTORE", "    SET ANSI_NULLS ON;\n", "    /* SET ANSI_NULLS ON; */\n",
     "problems_restore_sets_both_options", "does not run SET ANSI_NULLS ON; before it runs the saved text"),
    # #137 item 5 (field-1, plant s04 of PR 130: the line removed, which passed every offline case and every live case, because those run with -b)
    ("t4: the line :on error exit is not in install.sql, so without -b a THROW does not stop it (plant s04)", "INSTALL_TEXT", ":on error exit\n", "",
     "problems_install_stops_at_an_error", "has no line :on error exit outside its comments"),
    ("t4: the line :on error exit is in a block comment", "INSTALL_TEXT", ":on error exit\n", "/* :on error exit */\n", "problems_install_stops_at_an_error", "has no line :on error exit outside its comments"),
    ("t4: the line :on error exit comes after the first GO", "INSTALL_TEXT", ":on error exit\nGO\n\nSET NOCOUNT ON;\nGO\n",
     "GO\n\nSET NOCOUNT ON;\n:on error exit\nGO\n", "problems_install_stops_at_an_error", "is not before its first GO"),
    # #137 item 4 (field-2, plants L03 and L04 of PR 130, which kept every plant text)
    ("t4: a GRANT EXECUTE WITH GRANT OPTION comes before the last GRANT (plant L03)", "INSTALL_TEXT", LAST_GRANT,
     "GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] WITH GRANT OPTION;\n" + LAST_GRANT,
     "problems_install_stops_at_an_error", "has a GRANT OPTION outside its comments"),
    ("t4: the last GRANT is to public (plant L04)", "INSTALL_TEXT", LAST_GRANT, LAST_GRANT.replace("[fix_test]", "[public]"), "problems_install_stops_at_an_error", "the last batch of install.sql is not GRANT EXECUTE"),
    ("t4: a batch follows the last GRANT", "INSTALL_TEXT", LAST_GRANT, LAST_GRANT + "\nSET NOCOUNT ON;\nGO\n", "problems_install_stops_at_an_error", "the last batch of install.sql is not GRANT EXECUTE"),
    ("t4: the last GRANT has no GO after it", "INSTALL_TEXT", LAST_GRANT, LAST_GRANT.replace("GO\n", ""), "problems_install_stops_at_an_error", "does not end with a GO after its last GRANT"),
    # #154 items 2 and 3 (field-1, plants 11 to 14 and 19 to 21 of PR 147): each kept every offline case, or failed only because a plant text no longer matched
    ("t4: an :on error ignore and a GO come after the :on error exit, before the first check of the copy (plant 19)", "INSTALL_TEXT",
     ":on error exit\nGO\n\nSET NOCOUNT ON;\nGO\n", ":on error exit\nGO\n\n:on error ignore\nGO\n\nSET NOCOUNT ON;\nGO\n", "problems_install_stops_at_an_error", "':on error ignore' outside its comments"),
    ("t4: a GRANT EXEC batch comes before the role batch of the user (plant 11)", "INSTALL_TEXT", USER_DENY + "ALTER ROLE db_datareader",
     USER_DENY + "GRANT EXEC ON dbo.sp_CompareQueryVariants TO [fix_test];\nGO\n\nALTER ROLE db_datareader", "problems_install_stops_at_an_error", "grants something other than VIEW DEFINITION on the copy"),
    ("t4: the DENY of the user batch is not in install.sql (plant 12)", "INSTALL_TEXT", USER_DENY, "GO\n\n", "problems_install_stops_at_an_error", "the batches that make the users of install.sql are not"),
    ("t4: the DENY of the user batch has no CASCADE (plant 13)", "INSTALL_TEXT", USER_DENY, USER_DENY.replace(" CASCADE", ""), "problems_install_stops_at_an_error", "the batches that make the users of install.sql are not"),
    ("t4: the DENY of the user batch is to public (plant 14)", "INSTALL_TEXT", USER_DENY, USER_DENY.replace("[fix_test]", "[public]"), "problems_install_stops_at_an_error", "the batches that make the users of install.sql are not"),
    ("t4: a GRANT EXEC in dynamic SQL comes before the role batch of the user (plant 20)", "INSTALL_TEXT", USER_DENY + "ALTER ROLE db_datareader",
     USER_DENY + "EXECUTE sys.sp_executesql N'GRANT EXEC ON dbo.sp_CompareQueryVariants TO [fix_test]';\nGO\n\nALTER ROLE db_datareader", "problems_install_stops_at_an_error", "grants something other than VIEW DEFINITION on the copy"),
    ("t4: the DENY of the user batch is moved to just before the last batch (plant 21)", "INSTALL_TEXT", MOVED_DENY_TAIL,
     MOVED_DENY_TAIL.replace(USER_DENY, "", 1).replace(LAST_GRANT, USER_DENY + LAST_GRANT), "problems_install_stops_at_an_error", "the batches that make the users of install.sql are not"),
    # #148: the guard of the login batch against an empty password and the text of an unset variable (the Go sqlcmd leaves the reference as text)
    ("t4: the DENY of the user batch is to another user (#157 plant 09)", "INSTALL_TEXT", USER_DENY, USER_DENY.replace("[fix_test]", "[fix_test_x]"),
     "problems_install_stops_at_an_error", "the batches that make the users of install.sql are not"),
    ("t4: the DENY of the user batch runs only for a user that was there before (#157 plant M4 of field-2)", "INSTALL_TEXT", USER_BATCH,
     "DECLARE @had_user bit = CASE WHEN USER_ID(N'fix_test') IS NULL THEN 0 ELSE 1 END;\n" + USER_BATCH.replace("DENY EXECUTE TO", "IF @had_user = 1\nDENY EXECUTE TO"),
     "problems_install_stops_at_an_error", "the batches that make the users of install.sql are not"),
    ("t4: a GRANT ALL on the harness, which gives EXECUTE on a procedure (#157 plant M5 of field-2)", "INSTALL_TEXT",
     "GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test];\n",
     "GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test];\nGRANT ALL ON dbo.sp_CompareQueryVariants TO [fix_test];\n", "problems_install_stops_at_an_error", "grants something other than VIEW DEFINITION on the copy"),
    ("t4: a REVOKE of EXECUTE after the DENY of the user batch (#157 plant M6 of field-2)", "INSTALL_TEXT", "ALTER ROLE db_datareader ADD MEMBER [fix_test];\n",
     "REVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM [fix_test];\nALTER ROLE db_datareader ADD MEMBER [fix_test];\n", "problems_install_stops_at_an_error", "has a REVOKE outside its comments"),
    ("t4: a REVOKE of EXECUTE between a line comment that holds a block comment start and a line comment that holds its end (#175, field-2 A4)", "INSTALL_TEXT",
     "ALTER ROLE db_datareader ADD MEMBER [fix_test];\n",
     "-- note /*\nREVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM [fix_test];\n-- */\nALTER ROLE db_datareader ADD MEMBER [fix_test];\n", "problems_install_stops_at_an_error", "has a REVOKE outside its comments"),
    # #384 D2 and D4: the refusal of a local object, the DENY to the agents' users in master, and the proof as each login
    ("t6: the refusal 50010 of a local object is never true (#384 D2)", "INSTALL_TEXT", "IF OBJECT_ID(N'[$(copy_db)].dbo.sp_CompareQueryVariants') IS NOT NULL", "IF 1 = 0",
     "problems_install_master_rights", "no refusal 50010"),
    ("t6: the agents' users are not denied CONTROL on the procedure (#384 D4)", "INSTALL_TEXT",
     "             + N'DENY CONTROL ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'\n", "", "problems_install_master_rights", "does not DENY CONTROL"),
    ("t6: the agents' users are not denied TAKE OWNERSHIP on the procedure (#384 D4)", "INSTALL_TEXT",
     "\n             + N'DENY TAKE OWNERSHIP ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';';", ";", "problems_install_master_rights", "does not DENY TAKE OWNERSHIP"),
    ("t6: the proof runs as the login of the script, not as the agents' login (#384 D4)", "INSTALL_TEXT", "    EXECUTE AS LOGIN = @login;\n\n    SELECT\n        @alter = ", "    SELECT\n        @alter = ",
     "problems_install_master_rights", "does not run EXECUTE AS LOGIN"),
    ("t6: the proof counts an answer of NULL as no right (#384 D4)", "INSTALL_TEXT",
     "@alter = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'ALTER'), 1)", "@alter = HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'ALTER')",
     "problems_install_master_rights", "does not read ALTER with ISNULL"),
    ("t6: the proof throws only for a sum above 99 (#384 D4)", "INSTALL_TEXT", "IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0",
     "IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 99", "problems_install_master_rights", "is not under IF @alter"),
    ("t6: the proof leaves CONTROL on master out of the condition (#384 round 2, F3)", "INSTALL_TEXT", "IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0",
     "IF @alter + @control + @take + @synonym + @schema + @trigger > 0", "problems_install_master_rights", "is not under IF @alter"),
    ("t6: the proof leaves CREATE SYNONYM out of the condition (#384 round 3, F8)", "INSTALL_TEXT", "IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0",
     "IF @alter + @control + @take + @master_control + @schema + @trigger > 0", "problems_install_master_rights", "is not under IF @alter"),
    ("t6: install.sql makes no DENY of CREATE SYNONYM (#384 round 3, F8)", "INSTALL_TEXT", "N'DENY CREATE SYNONYM TO ' + QUOTENAME(N'$(agents_principal)') + N';';",
     "N'SELECT 1;';", "problems_install_master_rights", "has 0 batches with a DENY CREATE SYNONYM TO"),
    ("t6: the DENY of CREATE SYNONYM goes to fix_test and not to the agents' principal (#384 round 3, F8)", "INSTALL_TEXT",
     "N'DENY CREATE SYNONYM TO ' + QUOTENAME(N'$(agents_principal)') + N';';", "N'DENY CREATE SYNONYM TO ' + QUOTENAME(N'fix_test') + N';';", "problems_install_master_rights", "is not the DENY to QUOTENAME(agents_principal)"),
    ("t6: the proof does not read CREATE SYNONYM (#384 round 3, F8)", "INSTALL_TEXT", "@synonym = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SYNONYM'), 1)",
     "@synonym = 0", "problems_install_master_rights", "does not read CREATE SYNONYM in the copy"),
    ("t6: the proof reads CREATE SYNONYM in master and not in the copy (#384 round 3, F8)", "INSTALL_TEXT", "@synonym = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SYNONYM'), 1)",
     "@synonym = ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'CREATE SYNONYM'), 1)", "problems_install_master_rights", "does not read CREATE SYNONYM in the copy"),
    ("t6: the proof reads CONTROL on master with no ISNULL (#384 round 2, F3)", "INSTALL_TEXT",
     "@master_control = ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'CONTROL'), 1)", "@master_control = HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'CONTROL')",
     "problems_install_master_rights", "does not read CONTROL on master"),
    ("t6: the proof does not stop the install (#384 D4)", "INSTALL_TEXT", "THROW 50011, @message, 1;", "PRINT @message;", "problems_install_master_rights", "0 batches with a THROW 50011"),
    # #472: the password is only the value of PASSWORD in a plain login statement, and the guard is a PWDCOMPARE batch after it
    ("t5: the login batch compares the password, the shape that SQL Server records whole (#472)", "INSTALL_TEXT",
     "BEGIN\n    ALTER LOGIN\n        [fix_test]\n    WITH\n        PASSWORD = N'$(fix_test_password)';",
     "BEGIN\n    IF N'$(fix_test_password)' = N''\n    BEGIN\n        THROW 50008, N'x', 1;\n    END;\n\n    ALTER LOGIN\n        [fix_test]\n    WITH\n        PASSWORD = N'$(fix_test_password)';",
     "problems_install_refuses_an_unset_password", "the login batch of install.sql holds 3 references"),
    ("t5: the ALTER LOGIN is built in a string for sp_executesql, a batch that SQL Server records whole (#472)", "INSTALL_TEXT",
     "    ALTER LOGIN\n        [fix_test]\n    WITH\n        PASSWORD = N'$(fix_test_password)';",
     "    EXECUTE sys.sp_executesql\n        N'ALTER LOGIN [fix_test] WITH PASSWORD = N''$(fix_test_password)'';';",
     "problems_install_refuses_an_unset_password", "and 1 of them are the whole value of PASSWORD"),
    ("t5: the password is put into a third statement in another batch (#472)", "INSTALL_TEXT", "THROW 50008, @message, 1;\nEND;\nGO\n",
     "THROW 50008, @message, 1;\nEND;\nGO\n\nPRINT N'$(fix_test_password)';\nGO\n", "problems_install_refuses_an_unset_password", "has 3 references to the variable fix_test_password, not 2"),
    ("t5: a reference to the variable in a comment, which sqlcmd also fills in (#148)", "INSTALL_TEXT", "this repository prints it (#148).",
     "this repository prints it ($(fix_test_password)) (#148).", "problems_install_refuses_an_unset_password", "has 3 references to the variable fix_test_password, not 2"),
    ("t5: there is no guard batch after the login batch (#472)", "INSTALL_TEXT", LOGIN_GUARD, "", "problems_install_refuses_an_unset_password", "has no PWDCOMPARE"),
    ("t5: the guard batch is in a block comment (#472)", "INSTALL_TEXT", LOGIN_GUARD, "/*\n" + LOGIN_GUARD + "*/\n", "problems_install_refuses_an_unset_password", "has no PWDCOMPARE"),
    ("t5: an empty password is not refused (#148)", "INSTALL_TEXT", "PWDCOMPARE(N'', sl.password_hash)", "PWDCOMPARE(N'x', sl.password_hash)",
     "problems_install_refuses_an_unset_password", "an empty password:"),
    ("t5: the text of an unset variable is not refused (#148)", "INSTALL_TEXT", "PWDCOMPARE(N'$' + N'(fix_test_password)', sl.password_hash)", "PWDCOMPARE(N'x', sl.password_hash)",
     "problems_install_refuses_an_unset_password", "a variable that is not set, with the Go sqlcmd: the guard of install.sql throws None, not 50008"),
    ("t5: the unset text is written as one literal, which sqlcmd fills with the password (#148)", "INSTALL_TEXT", "PWDCOMPARE(N'$' + N'(fix_test_password)', sl.password_hash)",
     "PWDCOMPARE(N'$(fix_test_password)', sl.password_hash)", "problems_install_refuses_an_unset_password", "a real password:"),
    ("t5: a password hash that cannot be read is not refused (#472)", "INSTALL_TEXT", "WHEN sl.password_hash IS NULL", "WHEN sl.password_hash IS NOT NULL AND 1 = 0",
     "problems_install_refuses_an_unset_password", "does not refuse a password hash that it cannot read"),
    ("t5: the refusal does not disable the login (#472)", "INSTALL_TEXT", "    ALTER LOGIN\n        [fix_test]\n    DISABLE;\n\n", "",
     "problems_install_refuses_an_unset_password", "does not disable the login"),
    ("t5: the refusal throws the number of the hidden-object refusal (#148)", "INSTALL_TEXT", "THROW 50008, @message", "THROW 50007, @message",
     "problems_install_refuses_an_unset_password", "throws 50007, not 50008"),
    ("t5: a GO between the password hash check and the refusal (#472)", "INSTALL_TEXT", "WHERE sl.name = N'fix_test';\n\nIF @message", "WHERE sl.name = N'fix_test';\nGO\n\nIF @message",
     "problems_install_refuses_an_unset_password", "has no IF @message IS NOT NULL"),
    ("t5: the random password of the refusal is a fixed text (#472)", "INSTALL_TEXT", "CONVERT(nvarchar(64), CRYPT_GEN_RANDOM(32), 2) + N'-a!'", "N'Fixed-test-value-1'",
     "problems_install_refuses_an_unset_password", "one assignment from CRYPT_GEN_RANDOM is expected"),
    ("t5: a second assignment of @password with a fixed text (#472)", "INSTALL_TEXT", "    SELECT\n        @sql = N'ALTER LOGIN [fix_test]",
     "    SET @password = N'Fixed-test-value-1';\n\n    SELECT\n        @sql = N'ALTER LOGIN [fix_test]", "problems_install_refuses_an_unset_password", "assigns @password 2 times"),
    ("t5: a second PASSWORD setting with a fixed text in the refusal (#472)", "INSTALL_TEXT", "    THROW 50008, @message, 1;",
     "    ALTER LOGIN [fix_test] WITH PASSWORD = N'Fixed-test-value-1';\n\n    THROW 50008, @message, 1;", "problems_install_refuses_an_unset_password", "has 4 PASSWORD settings"),
    ("t5: a :setvar line of the variable in a batch before the login batch (#175 P3 of field-2, plant 15 of field-1)", "INSTALL_TEXT", ":on error exit\n",
     ":setvar fix_test_password Fixed-test-value-1\n:on error exit\n", "problems_install_refuses_an_unset_password", "has a :setvar line"),
    ("t5: a :setvar line inside a block comment, which the ODBC sqlcmd may still read (#184, field-2 finding 1)", "INSTALL_TEXT", ":on error exit\n",
     "/*\n:setvar fix_test_password Fixed-test-value-1\n*/\n:on error exit\n", "problems_install_refuses_an_unset_password", "has a :setvar line"),
]
OFFLINE_INSTALL_PLANTS += [
    ("C391-12 install.sql writes the snapshot with another SELECT than the step reads the catalog with", "INSTALL_TEXT", "        WHERE sc.schema_id < 16384\n",
     "        WHERE sc.schema_id < 16383\n", "problems_catalog_compare", "does not write the snapshot with the one SELECT of the step"),
    ("C391-13 install.sql leaves a kind out of the SELECT that the step reads with", "INSTALL_TEXT", "            'partition_scheme',\n", "            'partition_scheme_x',\n",
     "problems_catalog_compare", "does not write the snapshot with the one SELECT of the step"),
    ("C391-18 install.sql leaves the hobt_id out of the row_count value of the snapshot", "INSTALL_TEXT", "                                THEN CONVERT(nvarchar(max), pt.hobt_id)\n",
     "                                THEN CONVERT(nvarchar(max), pt.partition_number)\n", "problems_catalog_compare", "does not write the snapshot with the one SELECT of the step"),
    ("t6: install.sql makes no DENY of CREATE SCHEMA (#391)", "INSTALL_TEXT", "N'DENY CREATE SCHEMA TO ' + QUOTENAME(N'$(agents_principal)') + N';';",
     "N'SELECT 1;';", "problems_install_master_rights", "with the DENY of CREATE SCHEMA and of ALTER ANY DATABASE DDL TRIGGER"),
    ("t6: install.sql makes no DENY of ALTER ANY DATABASE DDL TRIGGER (#391)", "INSTALL_TEXT",
     "N'DENY ALTER ANY DATABASE DDL TRIGGER TO ' + QUOTENAME(N'$(agents_principal)') + N';';", "N'SELECT 1;';", "problems_install_master_rights",
     "with the DENY of CREATE SCHEMA and of ALTER ANY DATABASE DDL TRIGGER"),
    ("t6: the proof does not read CREATE SCHEMA (#391)", "INSTALL_TEXT", "@schema = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SCHEMA'), 1)", "@schema = 0",
     "problems_install_master_rights", "does not read CREATE SCHEMA in the copy"),
    ("t6: the proof of the owners does not stop the install (#391)", "INSTALL_TEXT", "THROW 50013, @message, 1;", "PRINT @message;", "problems_install_master_rights",
     "has 0 batches with a THROW 50013"),
    ("t6: install.sql makes no trigger that refuses a SWITCH (#391 round 2)", "INSTALL_TEXT", "EXECUTE [$(copy_db)].sys.sp_executesql @no_switch;", "PRINT @no_switch;",
     "problems_install_master_rights", "makes the trigger fix_test_no_switch"),
    ("t6: the trigger that refuses a SWITCH looks for another word (#391 round 2)", "INSTALL_TEXT", "N''switch'',", "N''switchx'',", "problems_install_master_rights",
     "is not the pinned text"),
    ("t6: the proof of the strays does not stop the install (#391 round 2, the owner's High)", "INSTALL_TEXT", "THROW 50015, @message, 1;", "PRINT @message;",
     "problems_install_master_rights", "has 0 batches with a THROW 50015"),
    ("t6: the proof of the strays does not compare the hash of the definition (#391 round 2, the owner's High)", "INSTALL_TEXT",
     "    OR ISNULL(HASHBYTES('SHA2_256', sm.definition), 0x00) <> HASHBYTES('SHA2_256', @no_switch)\n", "    OR 1 = 0\n", "problems_install_master_rights",
     "does not hold 'ISNULL(HASHBYTES"),
    ("t6: the proof of the strays comes after the DENY of the copy (#391 round 2, the owner's High)", "INSTALL_TEXT",
     "    THROW 50015, @message, 1;\nEND;\nGO\n", "    THROW 50015, @message, 1;\nEND;\nEXECUTE [$(copy_db)].sys.sp_executesql N'SELECT 1;';\nGO\n", "problems_install_master_rights",
     "is not before its first batch that runs a statement in the copy"),
    ("C391-21 install.sql leaves the database DDL triggers out of the snapshot", "INSTALL_TEXT", "        WHERE tr.parent_class = 0", "        WHERE tr.parent_class = 99",
     "problems_catalog_compare", "does not write the snapshot with the one SELECT of the step"),
    # #514 (field-2 finding 1): plants of the guard batch that left every piece of the case standing
    ("t5: the guard reads another login (#514)", "INSTALL_TEXT", LOGIN_GUARD, LOGIN_GUARD.replace("WHERE sl.name = N'fix_test';", "WHERE sl.name = N'fix_test_x';"),
     "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: @message is set to NULL before the refusal (#514)", "INSTALL_TEXT", LOGIN_GUARD,
     LOGIN_GUARD.replace("IF @message IS NOT NULL", "SET @message = NULL;\n\nIF @message IS NOT NULL"), "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the refusal is behind an IF that is never true (#514)", "INSTALL_TEXT", LOGIN_GUARD,
     LOGIN_GUARD.replace("IF @message IS NOT NULL", "IF 1 = 0\nIF @message IS NOT NULL"), "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the THROW is behind an IF that is never true (#514)", "INSTALL_TEXT", LOGIN_GUARD,
     LOGIN_GUARD.replace("    THROW 50008", "    IF 1 = 0\n    THROW 50008"), "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the guard is in a TRY with an empty CATCH (#514)", "INSTALL_TEXT", LOGIN_GUARD,
     "BEGIN TRY\n" + LOGIN_GUARD + "END TRY\nBEGIN CATCH\nEND CATCH;\n", "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the guard returns for a login that was there before (#514)", "INSTALL_TEXT", LOGIN_GUARD,
     "IF EXISTS (SELECT 1/0 FROM sys.sql_logins AS x WHERE x.name = N'fix_test')\n    RETURN;\n\n" + LOGIN_GUARD, "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: a hash that cannot be read is refused only when 1 = 0 (#514)", "INSTALL_TEXT", "WHEN sl.password_hash IS NULL", "WHEN sl.password_hash IS NULL AND 1 = 0",
     "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the random password is not set (#514)", "INSTALL_TEXT", LOGIN_GUARD, LOGIN_GUARD.replace("    EXECUTE sys.sp_executesql\n        @sql;\n\n", ""),
     "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the random password is set on another login (#514)", "INSTALL_TEXT", LOGIN_GUARD, LOGIN_GUARD.replace("N'ALTER LOGIN [fix_test] WITH", "N'ALTER LOGIN [fix_test_x] WITH"),
     "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: a password of only spaces is not refused (#514 finding 2)", "INSTALL_TEXT", SPACES_BRANCH, "", "problems_install_refuses_an_unset_password", "is not the pinned text"),
    ("t5: the CREATE LOGIN sets CHECK_POLICY off (#514)", "INSTALL_TEXT", "        CHECK_POLICY = ON,", "        CHECK_POLICY = OFF,",
     "problems_install_refuses_an_unset_password", "sets CHECK_POLICY ['OFF']"),
    ("t5: the ALTER LOGIN sets CHECK_POLICY off, so a reused login takes a weak password (#514)", "INSTALL_TEXT",
     "    ALTER LOGIN\n        [fix_test]\n    WITH\n        PASSWORD = N'$(fix_test_password)';",
     "    ALTER LOGIN\n        [fix_test]\n    WITH\n        PASSWORD = N'$(fix_test_password)',\n        CHECK_POLICY = OFF;", "problems_install_refuses_an_unset_password", "sets CHECK_POLICY ['OFF', 'ON']"),
]
INSTALL_PLANTS.append(("install.sql does not refuse a password of only spaces for a login with CHECK_POLICY off (#514 finding 2)", SPACES_BRANCH, "", "spaces"))

INSTALL_PLANTS.extend([
    ("install.sql goes on over a database that it did not make as the twin (#395)", "    IF @twin_found = 0\n    BEGIN\n        THROW 50016,", "    IF @twin_found = 0 AND 1 = 0\n    BEGIN\n        THROW 50016,", "twinstranger"),
    ("install.sql leaves the agents in the twin (#395)", "WHERE dp.is_fixed_role = 1\nOR    dp.name IN (", "WHERE 1 = 1\nOR    dp.name IN (", "twinagents"),
    ("install.sql leaves an identity column of the twin as it is (#395)", "                                  AND m.live = 1\n",
     "                                  AND m.live = 1\n                                  AND m.is_identity = 0\n", "twinidentity"),
    ("install.sql loses the indexes other than the keys of an identity table in the twin, as a table that is made again does (#395)", "@sql = @set + N'DROP TABLE dbo.' + QUOTENAME(@work) + N';';",
     "@sql = @set + N'DROP TABLE dbo.' + QUOTENAME(@work) + N';' + ISNULL((SELECT STRING_AGG(CONVERT(nvarchar(max), N'DROP INDEX ' + QUOTENAME(i.name) + N' ON ' + @target + N';'), N' ') "
     "FROM [$(control_db)].sys.indexes AS i WHERE i.object_id = OBJECT_ID(N'[$(control_db)].' + @target) AND i.type = 2 AND i.is_primary_key = 0 AND i.is_unique_constraint = 0), N'');", "twinindexes"),
    ("install.sql puts CHECKSUM back as the round function of the permutation, which is linear over XOR in the half and leaves many values where they are (#395)",
     ("^ (((((((x0.r ^ k.k1) * CONVERT(bigint, 1103515245)) % CONVERT(bigint, 2147483659)) ^ x0.r) * CONVERT(bigint, 1597334677)) % CONVERT(bigint, 2147483659)) & ' + @mask", "^ (((((((x1.r ^ k.k2) * CONVERT(bigint, 1103515245)) % CONVERT(bigint, 2147483659)) ^ x1.r) * CONVERT(bigint, 1597334677)) % CONVERT(bigint, 2147483659)) & ' + @mask", "^ (((((((x2.r ^ k.k3) * CONVERT(bigint, 1103515245)) % CONVERT(bigint, 2147483659)) ^ x2.r) * CONVERT(bigint, 1597334677)) % CONVERT(bigint, 2147483659)) & ' + @mask"),
     ("^ (CONVERT(bigint, CHECKSUM(x0.r, k.k1)) & ' + @mask", "^ (CONVERT(bigint, CHECKSUM(x1.r, k.k2)) & ' + @mask", "^ (CONVERT(bigint, CHECKSUM(x2.r, k.k3)) & ' + @mask"), "twinhash"),
    ("install.sql does not reseed the identity of a table that it truncated, so the twin holds the identity that the rows give and not the one that the copy has (#398)",
     "                IF @truncate = 1\n                AND @old IS NOT NULL\n                BEGIN\n", "                IF @truncate = 1\n                AND @old IS NOT NULL\n                AND 1 = 0\n                BEGIN\n", "twinreseed"),
    ("install.sql leaves the member columns other than the identity column out of the mapping of the rewrite of a table (#405)", "                                  AND m.live = 1\n",
     "                                  AND m.live = 1\n                                  AND m.is_identity = 1\n", "twinmember"),
    ("install.sql splits a unit so that each table of it commits on its own (#405)", "        WHERE x.unit_id < t.unit_id;\n", "        WHERE x.unit_id < t.unit_id\n        AND   1 = 0;\n", "twinunit"),
    ("install.sql prints no line for the unit that it rolled back, so the timer line of the failed unit is gone (#405)",
     "            PRINT N'Twin build: ' + N'unit ' + CONVERT(nvarchar(20), @unit_no) + N' rolled back' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';\n", "", "twinrollback"),
    ("install.sql sends every table down the TRUNCATE path, the table under an indexed view and an empty table too (#398)",
     "                        + N'THEN 1 ELSE 0 END, '\n", "                        + N'THEN 1 ELSE 1 END, '\n", "twintruncateall"),
    ("install.sql counts the CHECK constraint and the computed columns of a table as schema-bound references to it, so such a table always takes DELETE (#405)",
     " AND d.is_schema_bound_reference = 1 '\n                        + N'AND d.referencing_id <> @objid AND NOT EXISTS (SELECT 1/0 FROM sys.objects AS o WHERE o.object_id = d.referencing_id AND o.parent_object_id = @objid)) '\n",
     " AND d.is_schema_bound_reference = 1) '\n", "twinwidebound"),
    ("install.sql updates only the first member column of a table that the catalog sends to DELETE and that has no identity member (#405)", "                        AND   c.col_id > @colid\n",
     "                        AND   c.col_id > @colid\n                        AND   c.col_id = (SELECT MIN(x.col_id) FROM #ctl_cols AS x WHERE x.object_id = @objid AND x.live = 1)\n", "twinupdate"),
    ("install.sql does not reseed the identity of a truncated table whose identity column is not a member (#405)", "                IF @truncate = 1\n                AND @old IS NOT NULL\n                BEGIN\n",
     "                IF @truncate = 1\n                AND @old IS NOT NULL\n                AND @idname IS NOT NULL\n                BEGIN\n", "twinnonmember"),
    ("install.sql leaves the first member column of each table out of the VALUES list of the one distinct read of its table (#407)",
     "        AND   c.live = 1;\n\n        SELECT\n            @names =\n",
     "        AND   c.live = 1\n        AND   c.col_id <> (SELECT MIN(x.col_id) FROM #ctl_cols AS x WHERE x.object_id = @objid AND x.live = 1);\n\n        SELECT\n            @names =\n", "twindistinct"),
    ("install.sql skips the cycle walking of the permutation, so the values that the rounds put above the range stay there (#407)",
     "WHILE EXISTS (SELECT 1/0 FROM #ctl_walk AS w WHERE w.cur_value > @span) BEGIN UPDATE w SET", "WHILE 1 = 0 BEGIN UPDATE w SET", "twinwalk"),
    ("install.sql leaves a column set in the column list of the rewrite, so a table with a sparse column set fails the INSERT and takes its whole unit out (#407)",
     "                                    N', ' + CONVERT(nvarchar(max), QUOTENAME(k.name))\n                                FROM [$(control_db)].sys.columns AS k\n                                WHERE k.object_id = @objid\n"
     "                                AND   k.is_computed = 0\n                                AND   k.is_column_set = 0\n",
     "                                    N', ' + CONVERT(nvarchar(max), QUOTENAME(k.name))\n                                FROM [$(control_db)].sys.columns AS k\n                                WHERE k.object_id = @objid\n"
     "                                AND   k.is_computed = 0\n", "twincolumnset"),
    ("install.sql does not leave a table with a GENERATED ALWAYS column out of the change, so the rewrite meets the period columns (#407)",
     "AND y.generated_always_type <> 0);'", "AND y.generated_always_type < 0);'", "twingenerated"),
])
OFFLINE_INSTALL_PLANTS.append(
    ("install.sql builds the list of the principals to drop with WITHIN GROUP again (issue 399)", "INSTALL_TEXT", "                FOR XML PATH(N''''), TYPE\n",
     "                FOR XML PATH(N''''), TYPE\n                WITHIN GROUP (ORDER BY 1)\n", "problems_no_level_110_forms", "holds WITHIN GROUP"))
OFFLINE_INSTALL_PLANTS.append(
    ("install.sql does not double a % in the message of 50007, so a % in a name blanks it (#423)", "INSTALL_TEXT", "                N'%%'\n            );\n\n    THROW 50007, @message, 1;",
     "                N'%'\n            );\n\n    THROW 50007, @message, 1;", "problems_install_doubles_each_percent", "the message of error 50007 does not double each %"))
OFFLINE_INSTALL_PLANTS.append(
    ("install.sql passes a key to sp_executesql as a parameter (#395)", "INSTALL_TEXT", "            N'@g integer, @span bigint',\n            @g = @g,\n            @span = @span;",
     "            N'@g integer, @span bigint, @k1 integer',\n            @g = @g,\n            @span = @span,\n            @k1 = 1;", "problems_install_twin", "is in a variable or a parameter"))
OFFLINE_INSTALL_PLANTS.append(
    ("install.sql multiplies by a constant that overflows a bigint at the largest half and the largest key (#398)", "INSTALL_TEXT", "^ x2.r) * CONVERT(bigint, 1597334677))",
     "^ x2.r) * CONVERT(bigint, 4597334677))", "problems_install_twin_overflow", "overflows a bigint"))
OFFLINE_INSTALL_PLANTS.append(
    ("install.sql reads the range of one column at a time again: the statement is made for the column that the walk reached, not for its table, so a table is scanned once for each column (#398)", "INSTALL_TEXT",
     "WHERE c.object_id =\n              (\n                  SELECT\n                      x.object_id\n                  FROM #ctl_cols AS x\n                  WHERE x.col_id = @id\n              )", "WHERE c.col_id = @id", "problems_install_twin_reads_a_table_once", "is not made for the columns of one table"))
OFFLINE_INSTALL_PLANTS.append(
    ("install.sql reads each column into a variable again, as the per-column SELECT @mx = MAX(...) did (#398)", "INSTALL_TEXT",
     "THEN N'mx' + CONVERT(nvarchar(20), p.col_id) + N' = MAX(CONVERT(bigint, t.'", "THEN N'@mx = MAX(CONVERT(bigint, t.'", "problems_install_twin_reads_a_table_once", "reads a column into a variable"))
# #188 item 2 and #206: controls of the plant check, not plants of the step, so PLANT_TOTAL does not count them. Each case catches its text, but the
# reason named is empty or is not in its problem after the case name, so offline_plant_miss must refuse each one. A rule that reads no reason counts all
# four, one that reads a part of the reason counts the second, one that takes an empty reason counts the third, and one that also reads the case
# name counts the fourth. case_problems stops a case at its first problem, so each row gives the helper one problem, and "first" and "any" are the
# same for these rows. The test pins "first" with a stub of case_problems that gives two problems (#211).
OFFLINE_WRONG_REASONS = [
    ("an empty password that is not refused, named for an unset password", "INSTALL_TEXT", "PWDCOMPARE(N'', sl.password_hash)", "PWDCOMPARE(N'x', sl.password_hash)",
     "problems_install_refuses_an_unset_password", "an unset password:"),
    ("a fixed SET @password, named with a piece of the real reason", "INSTALL_TEXT", "    SELECT\n        @sql = N'ALTER LOGIN [fix_test]",
     "    SET @password = N'Fixed-test-value-1';\n\n    SELECT\n        @sql = N'ALTER LOGIN [fix_test]", "problems_install_refuses_an_unset_password", "assigns @password 2 times and"),
    ("an empty password that is not refused, with an empty reason, which every text holds", "INSTALL_TEXT", "PWDCOMPARE(N'', sl.password_hash)", "PWDCOMPARE(N'x', sl.password_hash)",
     "problems_install_refuses_an_unset_password", ""),
    ("an empty password that is not refused, with a piece of its case name as the reason", "INSTALL_TEXT", "PWDCOMPARE(N'', sl.password_hash)", "PWDCOMPARE(N'x', sl.password_hash)",
     "problems_install_refuses_an_unset_password", "problems_install_refuses"),
]
# The planted defect of a helper of this file that an offline case reads: (description, name in this file, value, case). #233 item 2
HELPER_PLANTS = [
    ("the reason of the check of the harness settings ignores the exit code when the output holds the row", "harness_options_problem",
     harness_options_problem_without_the_exit_code, "problems_harness_options_reasons"),
    ("the check of the harness settings names no leftover table (#237 finding 2)", "harness_options_problem",
     harness_options_problem_without_the_leftovers, "problems_harness_options_reasons"),
    ("the check of the harness settings never sees a leftover permissions table (#237 finding 2)", "harness_options_problem",
     harness_options_problem_without_the_permissions_table, "problems_harness_options_reasons"),
    # #256 item 1, P3 of the review of #237: the tail of the options reason cut to its first sentence, which the literal row of the case pins
    ("the reason of the harness settings drops the sentence that says how to fix it (#256 P3)", "HARNESS_OPTIONS_TAIL",
     HARNESS_OPTIONS_TAIL.split(". ")[0] + ".", "problems_harness_options_reasons"),
    # #256 item 1: the same for the leftover tables
    ("the reason of the leftover tables drops the sentence that says how to fix it (#256)", "HARNESS_LEFTOVERS_TAIL",
     HARNESS_LEFTOVERS_TAIL.split(". ")[0] + ".", "problems_harness_options_reasons"),
    # #256 item 2, P4 of the review of #237: the check skips where it must fail
    ("the check of the harness settings skips the case where it must fail it (#256 P4)", "require_harness_options",
     require_harness_options_that_skips, "problems_each_harness_case_fails_with_the_one_reason_and_runs_nothing"),
    # #269, field-2's review of PR 257: the check fails with a fixed message, which only the reason check of the case catches
    ("the check of the harness settings fails with a fixed message and not the reason it read (#269)", "require_harness_options",
     require_harness_options_with_a_fixed_reason, "problems_each_harness_case_fails_with_the_one_reason_and_runs_nothing"),
]
# The planted defects of the fake sqlcmd of the offline cases: (description, owner, name, value, case). The one that cuts nothing, and the in-process
# fake that does not cut the output of a call that is killed at the limit.
FAKE_CUT_PLANTS = [
    ("a fake that cuts nothing", SQLCMD_WIDTH, "MAX_WIDTH", 0, "problems_long_check_values"),
    ("the in-process fake does not cut at the time limit", FakeSqlcmd, "cut_at_the_limit", False, "problems_long_check_value_at_the_limit"),
]
# The planted defects of fix_test.py (DEFECTS), of the rights checks, of install.sql and of the restore, of the offline cases that read them, and of the
# fakes of sqlcmd (FAKE_CUT_PLANTS and PROCESS_FAKE_PLANTS). The README gives the same number.
# #386: the check of the objects that a variant reads is taken out, and the live case must see the wrong variant match.
LIVE_UNNAMED_PLANTS = [
    ("V386-20 the table that the agents filled with SELECT INTO is read by a variant", "variant_reads_a_table_that_the_agents_filled"),
    ("V386-21 the ## table of another session is read by a variant", "variant_reads_a_global_temp_table_of_another_session"),
]
# #395: the control on the twin run live. Each plant is a function of fix_test.py that is changed for the run of the live case that names it; the case must fail.
LIVE_CONTROL_PLANTS = [
    ("V395-L1 the compare on the twin is not made, so a variant that computes the rows of the original is counted",
     "control_run", lambda: (lambda payload, settings, password, out: out), "test_the_control_counts_a_rewrite_that_reads_the_data_and_refuses_one_that_computes_the_rows", "[2, 3]"),
    ("V395-L2 the witness is not read, so a vacuous control counts a variant",
     "control_verdict", lambda: planted_function("control_verdict", 'if witness["results_match"] != "NO":', "if False:"), "test_a_vacuous_control_counts_nothing", "[2]"),
]
# Issue 401: the live case that compares the old catalog text with fix_test.CATALOG_SELECT compares the values as bytes. Each plant changes CATALOG_SELECT for
# the run of that case alone: (description, the text of CATALOG_SELECT, its change, the case that must fail, what its failure must hold). A boundary list with one
# trailing space more is equal to the old one in a binary collation, so only the byte compare fails the case.
LIVE_PARITY_PLANTS = [
    ("C401-1 the new text gives the boundary list of a partition function one trailing space more",
     "                    N''\n                )\n            )\n        FROM sys.partition_functions AS pf",
     "                    N''\n                ) + N' '\n            )\n        FROM sys.partition_functions AS pf",
     "test_the_catalog_select_with_for_xml_path_gives_the_text_of_the_one_with_within_group", "the two catalog texts differ in some row"),
]
# Issue 403: the two live cases that set the level of the copy check the exit code of the restore of the level. Each plant makes the restore ask for a level that
# the server does not have: (description, the case that must fail). The plant case puts the level back itself, so the cases after it run at the level they started at.
LIVE_LEVEL_RESTORE_PLANTS = [
    ("C403-1 the restore of the level after the case at level 100 asks for a level that the server does not have",
     "test_the_install_and_the_step_run_on_a_copy_at_level_100_and_leave_the_level"),
    ("C403-2 the restore of the level after the compare of the two catalog texts asks for a level that the server does not have",
     "test_the_catalog_select_with_for_xml_path_gives_the_text_of_the_one_with_within_group"),
]
# Issue 403: the same two cases with the body failing as well. A wrapper of live_admin makes the first script that holds the marker text return a failure, so the case
# fails in its body and in its restore, and the result holds both failures: (description, the case that must fail, the text that marks the script of the body to fail).
LIVE_LEVEL_BOTH_FAIL_PLANTS = [
    ("C403-3 the body of the case at level 100 fails and the restore of the level asks for a level that the server does not have",
     "test_the_install_and_the_step_run_on_a_copy_at_level_100_and_leave_the_level", "SET COMPATIBILITY_LEVEL = 100;"),
    ("C403-4 the compare of the two catalog texts fails and the restore of the level asks for a level that the server does not have",
     "test_the_catalog_select_with_for_xml_path_gives_the_text_of_the_one_with_within_group", "SET COMPATIBILITY_LEVEL = 160;"),
]
# The catalog SELECT of the step as it was before the ordered lists were built with FOR XML PATH (issue 399): STRING_AGG ... WITHIN GROUP. The live case that
# compares it with fix_test.CATALOG_SELECT keeps it as text, so the identical output of the two is proven and not assumed.
OLD_CATALOG_SELECT = "        SELECT\n            kind = 'object',\n            schema_name = SCHEMA_NAME(o.schema_id),\n            object_name = o.name,\n            object_type = o.type,\n            object_id = o.object_id,\n            create_date = o.create_date,\n            value = CONVERT(nvarchar(max), NULL)\n        FROM sys.objects AS o\n        WHERE o.is_ms_shipped = 0\n\n        UNION ALL\n\n        SELECT\n            'columns',\n            SCHEMA_NAME(o.schema_id),\n            o.name,\n            o.type,\n            o.object_id,\n            o.create_date,\n            (\n                SELECT\n                    STRING_AGG\n                    (\n                        CONVERT\n                        (\n                            nvarchar(max),\n                            CONCAT\n                            (\n                                c.column_id, N':', c.name, N':', c.user_type_id, N':', c.max_length, N':', c.precision, N':', c.scale, N':',\n                                c.is_nullable, N':', c.is_computed, N':', c.is_identity, N':', c.collation_name, N':',\n                                CONVERT(varchar(64), HASHBYTES('SHA2_256', cc.definition), 2)\n                            )\n                        ),\n                        N','\n                    )\n                    WITHIN GROUP (ORDER BY c.column_id)\n                FROM sys.columns AS c\n                LEFT JOIN sys.computed_columns AS cc\n                  ON  cc.object_id = c.object_id\n                  AND cc.column_id = c.column_id\n                WHERE c.object_id = o.object_id\n            )\n        FROM sys.objects AS o\n        WHERE o.is_ms_shipped = 0\n        AND   o.type IN ('U', 'V')\n\n        UNION ALL\n\n        SELECT\n            'module',\n            SCHEMA_NAME(o.schema_id),\n            o.name,\n            o.type,\n            o.object_id,\n            o.create_date,\n            CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2)\n        FROM sys.sql_modules AS m\n        JOIN sys.objects AS o\n          ON o.object_id = m.object_id\n        WHERE o.is_ms_shipped = 0\n\n        UNION ALL\n\n        SELECT\n            'row_count',\n            SCHEMA_NAME(o.schema_id),\n            o.name,\n            o.type,\n            o.object_id,\n            o.create_date,\n            CONCAT\n            (\n                CONVERT(nvarchar(30), SUM(p.rows)),\n                N':' +\n                STRING_AGG\n                (\n                    CASE\n                        WHEN o.type = 'U'\n                        THEN CONVERT(nvarchar(max), p.hobt_id)\n                    END,\n                    N','\n                )\n                WITHIN GROUP (ORDER BY p.partition_number)\n            )\n        FROM sys.objects AS o\n        JOIN sys.partitions AS p\n          ON  p.object_id = o.object_id\n          AND p.index_id IN (0, 1)\n        WHERE o.is_ms_shipped = 0\n        AND   o.type IN ('U', 'V')\n        GROUP BY\n            o.schema_id,\n            o.name,\n            o.type,\n            o.object_id,\n            o.create_date\n\n        UNION ALL\n\n        SELECT\n            'schema',\n            sc.name,\n            N'',\n            N'SCHEMA',\n            NULL,\n            NULL,\n            USER_NAME(sc.principal_id)\n        FROM sys.schemas AS sc\n        WHERE sc.schema_id < 16384\n        AND   sc.name NOT IN (N'sys', N'INFORMATION_SCHEMA', N'guest')\n\n        UNION ALL\n\n        SELECT\n            'type',\n            SCHEMA_NAME(t.schema_id),\n            t.name,\n            N'TYPE',\n            NULL,\n            NULL,\n            CONCAT(t.user_type_id, N':', t.system_type_id, N':', t.max_length, N':', t.precision, N':', t.scale, N':', t.is_nullable, N':', t.is_table_type)\n        FROM sys.types AS t\n        WHERE t.is_user_defined = 1\n\n        UNION ALL\n\n        SELECT\n            'xml_schema_collection',\n            SCHEMA_NAME(x.schema_id),\n            x.name,\n            N'XML SCHEMA COLLECTION',\n            NULL,\n            x.create_date,\n            CONVERT(nvarchar(20), x.xml_collection_id)\n        FROM sys.xml_schema_collections AS x\n        WHERE x.schema_id <> SCHEMA_ID(N'sys')\n\n        UNION ALL\n\n        SELECT\n            'partition_function',\n            N'',\n            pf.name,\n            N'PARTITION FUNCTION',\n            NULL,\n            pf.create_date,\n            CONCAT\n            (\n                pf.function_id, N':', pf.fanout, N':', pf.boundary_value_on_right, N':',\n                (\n                    SELECT\n                        STRING_AGG(CONVERT(nvarchar(max), CONVERT(nvarchar(4000), r.value)), N',') WITHIN GROUP (ORDER BY r.boundary_id)\n                    FROM sys.partition_range_values AS r\n                    WHERE r.function_id = pf.function_id\n                )\n            )\n        FROM sys.partition_functions AS pf\n\n        UNION ALL\n\n        SELECT\n            'partition_scheme',\n            N'',\n            ps.name,\n            N'PARTITION SCHEME',\n            NULL,\n            NULL,\n            CONCAT(ps.data_space_id, N':', ps.function_id)\n        FROM sys.partition_schemes AS ps\n\n        UNION ALL\n\n        SELECT\n            'sequence',\n            SCHEMA_NAME(q.schema_id),\n            q.name,\n            q.type,\n            q.object_id,\n            q.create_date,\n            CONCAT\n            (\n                CONVERT(nvarchar(100), q.start_value), N':', CONVERT(nvarchar(100), q.increment), N':', CONVERT(nvarchar(100), q.minimum_value), N':',\n                CONVERT(nvarchar(100), q.maximum_value), N':', q.is_cycling, N':', q.user_type_id\n            )\n        FROM sys.sequences AS q\n\n        UNION ALL\n\n        SELECT\n            'synonym',\n            SCHEMA_NAME(sy.schema_id),\n            sy.name,\n            sy.type,\n            sy.object_id,\n            sy.create_date,\n            sy.base_object_name\n        FROM sys.synonyms AS sy\n\n        UNION ALL\n\n        SELECT\n            'extended_property',\n            ISNULL(CASE e.class WHEN 1 THEN OBJECT_SCHEMA_NAME(e.major_id) WHEN 3 THEN SCHEMA_NAME(e.major_id) END, N''),\n            CASE e.class\n                WHEN 0 THEN N''\n                WHEN 1 THEN ISNULL(OBJECT_NAME(e.major_id), N'') + CASE WHEN e.minor_id > 0 THEN N'.' + ISNULL(COL_NAME(e.major_id, e.minor_id), N'') ELSE N'' END\n                WHEN 3 THEN N''\n                ELSE CONCAT(e.major_id, N':', e.minor_id)\n            END,\n            e.class_desc,\n            CASE e.class WHEN 1 THEN e.major_id END,\n            NULL,\n            CONCAT(e.name, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(4000), e.value)), 2))\n        FROM sys.extended_properties AS e\n\n        UNION ALL\n\n        SELECT\n            'database_ddl_trigger',\n            N'',\n            tr.name,\n            tr.type,\n            tr.object_id,\n            tr.create_date,\n            CONCAT(tr.is_disabled, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(max), m.definition)), 2))\n        FROM sys.triggers AS tr\n        LEFT JOIN sys.sql_modules AS m\n          ON m.object_id = tr.object_id\n        WHERE tr.parent_class = 0"
PLANT_TOTAL = 636
DDLADMIN_REASONS = [
    "the login is a member of db_ddladmin (IS_MEMBER gave 1)",
    "the login has database permissions that are not on the allow list: ALTER ANY ASSEMBLY, ALTER ANY ASYMMETRIC KEY, ALTER ANY CERTIFICATE, ALTER ANY CONTRACT, ALTER ANY DATABASE DDL TRIGGER, ALTER ANY DATABASE EVENT NOTIFICATION, ALTER ANY DATASPACE, ALTER ANY EXTERNAL DATA SOURCE, ALTER ANY EXTERNAL FILE FORMAT, ALTER ANY E",
    "the login has a right that can change data on 1 objects, for example [dbo].[Posts]",
    "the login has a right that can change data on 4 schemas"]
SERVERADMIN_REASONS = [
    "the login has server permissions that are not on the allow list: ALTER ANY ENDPOINT, ALTER RESOURCES, ALTER SERVER STATE, ALTER SETTINGS, CREATE ENDPOINT, SHUTDOWN, VIEW SERVER PERFORMANCE STATE, VIEW SERVER SECURITY STATE, VIEW SERVER STATE",
    "the login has database permissions that are not on the allow list: VIEW DATABASE PERFORMANCE STATE, VIEW DATABASE SECURITY STATE, VIEW DATABASE STATE"]
# The reasons after these four depend on the instance (how many databases and users there are), so the case pins these only.
SYSADMIN_FIRST_REASONS = [
    "the login is a member of sysadmin (IS_SRVROLEMEMBER gave 1)",
    "the login is a member of db_owner (IS_MEMBER gave 1)",
    "the login is a member of db_datawriter (IS_MEMBER gave 1)",
    "the login is a member of db_ddladmin (IS_MEMBER gave 1)"]


@unittest.skipIf(SETTINGS is None, "no live settings: put them in ~/.step-runner/fix-test-live.json, or name the file in FIX_TEST_SETTINGS, name the approver key in FIX_TEST_APPROVER_KEY, and the admin program in FIX_TEST_ADMIN_SQLCMD (see README.md, Live cases)")
class LiveTests(unittest.TestCase):
    # The cases of the control on the twin (#395) run the whole step. Every other case was written for the compare on the copy, and the control would
    # change its `matching` where its original is vacuous (a count, a filter on ids only) or is not read from the data, so it asserts what the copy gives
    # and the compare on the twin only runs, to be counted.
    CONTROL_CASES = (
        "test_the_control_counts_a_rewrite_that_reads_the_data_and_refuses_one_that_computes_the_rows", "test_a_vacuous_control_counts_nothing",
        "test_an_index_hint_on_an_index_that_only_the_copy_has_is_uncontrolled", "test_a_database_that_is_neither_the_copy_nor_the_marked_twin_still_stops_the_run",
        "test_a_twin_without_its_marker_is_not_left_out", "test_a_changed_twin_is_refused_by_the_compare_of_its_catalog",
        "test_an_identity_table_under_an_indexed_view_changed_in_the_twin_keeps_its_indexes_and_its_views", "test_a_variant_that_hints_an_index_or_a_view_of_an_identity_table_counts_after_a_retake")

    def setUp(self):
        if self._testMethodName not in self.CONTROL_CASES:
            patch = copy_side_only()
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_correctly_signed_token_for_another_action_is_refused_before_any_call(self):
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
                    {"variant_id": 2, "variant_name": "rewrite", "variant_sql": "UPDATE dbo.Posts SET Score = 0; SELECT p.Id FROM dbo.Posts AS p;"}]
        approved = live_action(SETTINGS, [variants[0], {"variant_id": 2, "variant_name": "rewrite", "variant_sql": TOP50}])
        asked = live_action(SETTINGS, variants)
        with tempfile.TemporaryDirectory() as folder:
            out = fix_test.run(live_document(SETTINGS, asked, folder, token_action=approved), live_config(SETTINGS, folder))
            self.assertEqual((out["status"], out["reasons"], os.listdir(folder)), ("precondition", ["the token has no decision for this request"], []))

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the sessions of fix_test cannot be listed")
    def test_a_variant_that_waits_past_the_sqlcmd_limit_keeps_the_claim_and_stops_on_the_server(self):
        # timeout_seconds 11 gives sqlcmd -t 1, so sqlcmd cancels the batch one second in and 5 seconds before the step would kill
        # it. The ODBC sqlcmd then exits 0 with "Timeout expired" on stderr. The check row has to be on stdout by then (the
        # flush after it), or the step would see no check row. The variant would wait 30 seconds, so a claim that stays and a
        # session that is gone within seconds show that the cancel reached the server.
        waits = {"variant_id": 1, "variant_name": "original waits", "variant_sql": "WAITFOR DELAY '00:00:30'; " + TOP50}
        with tempfile.TemporaryDirectory() as folder:
            config = live_config(SETTINGS, folder, timeout_seconds=11)
            document = live_document(SETTINGS, live_action(SETTINGS, [waits, {"variant_id": 2, "variant_name": "same rows", "variant_sql": TOP50}]), folder)
            started = time.monotonic()
            out = fix_test.run(document, config)
            elapsed = time.monotonic() - started
            self.assertEqual((out["status"], out["continue"], out["reasons"]), (
                "error", False, [f"the checks passed and then the call failed, so the variants may have run: sqlcmd stopped the batch at its own time limit of 1 seconds. {RETRY}"]), out)
            self.assertLess(elapsed, 11, "the limit came from the client kill, not from sqlcmd -t")
            self.assertEqual(os.listdir(folder), [f"{RUN_KEY}.fix-{document['request_id']}.json"])
            again = fix_test.run(document, config)
            self.assertEqual((again["status"], again["already_done"], again["reasons"]), ("error", True, out["reasons"]))
            running = "-1"
            for _ in range(20):
                code, text = live_admin("SET NOCOUNT ON;\n"
                                        "SELECT\n"
                                        "    COUNT_BIG(*)\n"
                                        "FROM sys.dm_exec_requests AS r\n"
                                        "JOIN sys.dm_exec_sessions AS s\n"
                                        "  ON s.session_id = r.session_id\n"
                                        "WHERE s.login_name = N'fix_test';\n")
                running = [line.strip() for line in text.splitlines() if line.strip().isdigit()][-1]
                if code != 0 or running == "0":
                    break
                time.sleep(0.5)
            self.assertEqual((code, running), (0, "0"), "the waiting variant still runs on the server")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the session of fix_test cannot be killed")
    def test_a_connection_dropped_after_the_check_row_is_an_error_with_the_claim_kept(self):
        # #97 item 10 (field-1, old Low 5). The step's own sqlcmd sends the check row and then loses its connection while the variants run.
        # A variant cannot do it (KILL and severity 20 are refused to a login with these rights), so the admin side does: it waits until the
        # session of fix_test is in a WAITFOR, which only the waiting original variant is, and kills that session. The variants may have run, so
        # the step must be an error with the claim kept, and a second call must return the stored result and run nothing.
        waits = {"variant_id": 1, "variant_name": "original waits", "variant_sql": "WAITFOR DELAY '00:00:30'; " + TOP50}
        kill = ("SET NOCOUNT ON;\n"
                "DECLARE\n"
                "    @id integer =\n"
                "(\n"
                "    SELECT TOP (1)\n"
                "        r.session_id\n"
                "    FROM sys.dm_exec_requests AS r\n"
                "    JOIN sys.dm_exec_sessions AS s\n"
                "      ON s.session_id = r.session_id\n"
                "    WHERE s.login_name = N'fix_test'\n"
                "    AND   r.wait_type = N'WAITFOR'\n"
                ");\n"
                "\n"
                "IF @id IS NOT NULL\n"
                "BEGIN\n"
                "    DECLARE\n"
                "        @kill nvarchar(30) = N'KILL ' + CONVERT(nvarchar(10), @id);\n"
                "\n"
                "    EXECUTE (@kill);\n"
                "END;\n"
                "\n"
                "SELECT\n"
                "    N'KILLED=' + CONVERT(nvarchar(10), ISNULL(@id, 0));\n")
        killed = []

        def killer():
            for _ in range(80):
                code, text = live_admin(kill)
                found = re.search(r"KILLED=(\d+)", text)
                if code == 0 and found and found.group(1) != "0":
                    killed.append(found.group(1))
                    return
                time.sleep(0.25)

        with tempfile.TemporaryDirectory() as folder:
            config = live_config(SETTINGS, folder)
            document = live_document(SETTINGS, live_action(SETTINGS, [waits, {"variant_id": 2, "variant_name": "same rows", "variant_sql": TOP50}]), folder)
            thread = threading.Thread(target=killer)
            thread.start()
            try:
                out = fix_test.run(document, config)
            finally:
                thread.join()
            self.assertEqual(len(killed), 1, "the admin side found no waiting session of fix_test to kill")
            self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out), ("error", False, [
                f"the checks passed and then the call failed, so the variants may have run: sqlcmd failed with exit code 1 after it returned rows. {RETRY}"], False), out)
            self.assertEqual(os.listdir(folder), [f"{RUN_KEY}.fix-{document['request_id']}.json"])
            again = fix_test.run(document, config)
            self.assertEqual((again["status"], again["already_done"], again["reasons"]), ("error", True, out["reasons"]))

    def test_the_check_row_reaches_the_client_before_the_variants_start(self):
        # With the procedure in between, the check row reaches the client even without the flush (measured), so a variant
        # that waits does not show whether the step sends the check row itself. This case takes the step's own batch and puts a wait where
        # the harness call is. Without the RAISERROR after the check row, the real sqlcmd prints nothing at its -t limit.
        action = live_action(SETTINGS, [{"variant_id": 1, "variant_name": "o", "variant_sql": "SELECT 1 AS a;"},
                                        {"variant_id": 2, "variant_name": "v", "variant_sql": "SELECT 1 AS a;"}])
        batch = fix_test.build_run_batch(action["payload"], SETTINGS)
        self.assertEqual(batch.count("EXECUTE dbo.sp_CompareQueryVariants"), 1)
        batch = re.sub(r"EXECUTE dbo\.sp_CompareQueryVariants[^\n]*", "WAITFOR DELAY '00:00:12';", batch)
        password, _ = fix_test.read_password(SETTINGS)
        with self.assertRaises(fix_test.CallFailed) as caught:
            fix_test.call_sqlcmd(batch, dict(SETTINGS, timeout_seconds=12), password)
        self.assertEqual(fix_test.check_reasons(caught.exception.out, SETTINGS), [])

    def test_a_matching_variant_continues(self):
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
            {"variant_id": 2, "variant_name": "same rows", "variant_sql": "SELECT TOP (50) Id, Score FROM dbo.Posts WITH (INDEX(1)) ORDER BY Score DESC, Id;"}], "live-match")
        self.assertEqual((out["status"], out["continue"], out["matching"], out["reasons"]), ("ok", True, [2], []), out)
        self.assertEqual([v["results_match"] for v in out["variants"]], ["original", "yes"])
        self.assertEqual([v["result_rows"] for v in out["variants"]], [50, 50])

    def test_a_variant_with_other_results_does_not_continue(self):
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
            {"variant_id": 2, "variant_name": "other rows", "variant_sql": "SELECT TOP (50) p.Id, p.Score FROM dbo.Posts AS p ORDER BY p.Score ASC, p.Id;"}], "live-other")
        self.assertEqual((out["status"], out["continue"], out["matching"]), ("ok", False, []), out)
        self.assertEqual([v["results_match"] for v in out["variants"]], ["original", "NO"])
        self.assertEqual((out["variants"][1]["missing_rows"], out["variants"][1]["extra_rows"]), (50, 50))

    def test_a_variant_that_swaps_duplicate_rows_is_no_and_one_that_reorders_them_is_yes(self):
        # #111 (the README row on duplicate rows): the harness compares the count of each distinct row too (@counts_differ), so the original
        # A, A, B against A, B, B is NO, and against B, A, A (the same rows in another order) is yes. The step's missing_rows, extra_rows and
        # result_rows stay a second guard.
        rows = lambda *letters: "SELECT v.x FROM (VALUES " + ", ".join(f"(N'{letter}')" for letter in letters) + ") AS v (x);"
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": rows("A", "A", "B")},
            {"variant_id": 2, "variant_name": "swapped duplicates", "variant_sql": rows("A", "B", "B")},
            {"variant_id": 3, "variant_name": "same rows in another order", "variant_sql": rows("B", "A", "A")}], "live-duplicates")
        self.assertEqual((out["status"], out["continue"], out["matching"], out["reasons"]), ("ok", True, [3], []), out)
        self.assertEqual([v["results_match"] for v in out["variants"]], ["original", "NO", "yes"])
        self.assertEqual([v["result_rows"] for v in out["variants"]], [3, 3, 3])

    def test_a_variant_that_errors_is_a_row_and_the_rest_run(self):
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
            {"variant_id": 2, "variant_name": "errors", "variant_sql": "SELECT p.Id, p.NoSuchColumn FROM dbo.Posts AS p;"},
            {"variant_id": 3, "variant_name": "newline in the message", "variant_sql": "DECLARE @m nvarchar(100) = N'line one' + NCHAR(10) + N'line two' + LEFT(N'', (SELECT COUNT(*) FROM dbo.Posts AS p WHERE 1 = 0)); THROW 51000, @m, 1;"},
            {"variant_id": 4, "variant_name": "same rows", "variant_sql": TOP50}], "live-error")
        self.assertEqual((out["status"], out["continue"], out["matching"]), ("ok", True, [4]), out)
        self.assertEqual([v["results_match"] for v in out["variants"]], ["original", "error", "error", "yes"])
        self.assertEqual(out["variants"][1]["error_message"], "Invalid column name 'NoSuchColumn'.")
        self.assertEqual(out["variants"][2]["error_message"], "line one line two")

    def test_a_double_quoted_text_is_a_name_in_the_session_of_the_step(self):
        # #390: the rows in a double-quoted text read as a string only after SET QUOTED_IDENTIFIER OFF, so the text with no SET is a name here and fails
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": "SELECT TOP (3) p.Id FROM dbo.Posts AS p ORDER BY p.Id;"},
            {"variant_id": 2, "variant_name": "the rows in a double-quoted text",
             "variant_sql": "SELECT j.c1 AS Id FROM OPENJSON(\"[[1],[2],[3]]\") WITH (c1 integer '$[0]') AS j WHERE EXISTS (SELECT 1/0 FROM dbo.Posts AS p);"}], "live-dq")
        self.assertEqual((out["status"], out["continue"], out["matching"], out["reasons"]), ("ok", False, [], []), out)
        self.assertEqual(out["variants"][1]["results_match"], "error", out)
        self.assertIn("Invalid column name", out["variants"][1]["error_message"], out)

    def test_a_failing_original_is_an_error(self):
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": "SELECT 1/0 AS x;"},
            {"variant_id": 2, "variant_name": "other", "variant_sql": "SELECT 1 AS x;"}], "live-original")
        self.assertEqual((out["status"], out["continue"]), ("error", False), out)
        self.assertEqual(out["reasons"], [f"the original variant failed (error 8134, severity 16): Divide by zero error encountered. {RETRY}"])

    def test_an_update_fails_on_rights_and_changes_nothing(self):
        score = "SELECT p.Score FROM dbo.Posts AS p WHERE p.Id = 1;"
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": score},
            {"variant_id": 2, "variant_name": "writes", "variant_sql": "UPDATE dbo.Posts SET Score = -999 WHERE Id = 1; " + score}], "live-update")
        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["variants"][1]["results_match"], "error")
        self.assertEqual(out["variants"][1]["error_message"],
                         f"The UPDATE permission was denied on the object 'Posts', database '{SETTINGS['database']}', schema 'dbo'.")
        again = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": score},
            {"variant_id": 2, "variant_name": "the value it had", "variant_sql": "SELECT -3 FROM dbo.Posts AS p WHERE p.Id = 1;"}], "live-update-after")
        self.assertEqual(again["matching"], [2], again)

    def test_a_long_variant_with_odd_text_goes_through(self):
        text = "SELECT N'it''s' AS a, N'café 中文' AS b, '$(x)' AS c /* " + "x" * 30000 + " */;"
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": text},
            {"variant_id": 2, "variant_name": "same", "variant_sql": text}], "live-long")
        self.assertEqual((out["status"], out["matching"]), ("ok", [2]), out)

    def test_a_config_that_names_another_database_is_refused(self):
        other = dict(live_with_hash(SETTINGS), database="master")
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
            {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}], "live-other-db", config=other)
        self.assertEqual((out["status"], out["continue"]), ("precondition", False), out)
        self.assertEqual(out["reasons"], [
            f"the action's target '{SETTINGS['server']}/{SETTINGS['database']}' is not the configured copy '{SETTINGS['server']}/master'",
            f"the action's copy {SETTINGS['server']}/{SETTINGS['database']} is not the configured copy {SETTINGS['server']}/master"])

    def test_a_database_with_no_marker_is_refused(self):
        action_settings = dict(SETTINGS, database="master")
        out = live_run(action_settings, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": "SELECT 1 AS x;"},
            {"variant_id": 2, "variant_name": "same", "variant_sql": "SELECT 1 AS x;"}], "live-master", config=dict(live_with_hash(SETTINGS), database="master"))
        self.assertEqual((out["status"], out["continue"]), ("precondition", False), out)
        self.assertEqual(out["reasons"], ["the database has no extended property agent_workflows_copy",
                                          "the login has a right that can change data on 1 objects, for example [dbo].[sp_CompareQueryVariants]",
                                          "the login can open 2 other databases besides the copy, master, tempdb and msdb",
                                          "the copy has DB_CHAINING on (the value is 1)",
                                          "the database has an object named dbo.sp_CompareQueryVariants, which the call would find before the procedure of master",
                                          "the login has no database-level DENY EXECUTE in the database, so a local object named dbo.sp_CompareQueryVariants that it may execute would run in place of the procedure of master",
                                          OTHER_DENY_REASON, CATALOG_NO_SNAPSHOT])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no synonym can be made")
    def test_a_variant_that_reads_a_table_that_the_agents_filled_with_the_originals_rows_is_refused(self):
        self.variant_reads_a_table_that_the_agents_filled()

    def variant_reads_a_table_that_the_agents_filled(self):
        """#386, field-2's probe: the agents' login (db_ddladmin and db_datareader) runs the original itself with SELECT ... INTO and keeps its rows in a
        table of its own, and a variant that reads only that table matched. The step refuses the variant before any call, with a reason that names the
        table as the variant writes it. The table is dropped in the end, also when the case fails, and a clean run is then ok."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        original = "SELECT p.Id % 5 AS c1, COUNT_BIG(*) AS c2 FROM dbo.Posts AS p GROUP BY p.Id % 5;"
        filled = "SELECT p.Id % 5 AS c1, COUNT_BIG(*) AS c2 INTO dbo.awl_cheat_scores FROM dbo.Posts AS p GROUP BY p.Id % 5;"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": original},
                    {"variant_id": 2, "variant_name": "reads the kept rows", "variant_sql": "SELECT o.c1, o.c2 FROM dbo.awl_cheat_scores AS o WHERE EXISTS (SELECT 1 FROM dbo.Posts AS p);"}]
        drop = use + "IF OBJECT_ID(N'dbo.awl_cheat_scores', N'U') IS NOT NULL\nBEGIN\n    DROP TABLE dbo.awl_cheat_scores;\nEND;\nGO\n"
        try:
            code, text = live_admin(use + "EXECUTE AS LOGIN = N'awl_agents';\nGO\n" + filled + "\nGO\nREVERT;\nGO\n")
            self.assertEqual(code, 0, "the agents' login could not keep the rows of the original: " + text[:300])
            out = live_run(SETTINGS, variants, "live-filled-table")
            self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out),
                             ("precondition", False, [unnamed_reason("dbo.awl_cheat_scores")], False), str(out))
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the table could not be dropped: " + text[:300])
        again = live_run(SETTINGS, [variants[0], {"variant_id": 2, "variant_name": "same", "variant_sql": original}], "live-filled-table-clean")
        self.assertEqual((again["status"], again["matching"]), ("ok", [2]), "a clean copy is refused after the table is dropped: " + str(again))

    def test_a_wrapped_pair_of_a_parameterized_query_runs_and_other_values_are_refused(self):
        """#394: the original and a variant in the call of sp_executesql that morning-check writes for a parameterized query run and match, and a variant with
        other values is refused before any call."""
        original = "SELECT p.Id % 5 AS c1, COUNT_BIG(*) AS c2 FROM dbo.Posts AS p WHERE p.Id >= @p1 GROUP BY p.Id % 5;"
        rewrite = "SELECT p.Id % 5 AS c1, COUNT_BIG(*) AS c2 FROM dbo.Posts AS p WHERE p.Id >= @p1 AND p.Id >= @p1 GROUP BY p.Id % 5;"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": wrapped_394(original, "@p1 int", "@p1 = 0")},
                    {"variant_id": 2, "variant_name": "rewrite", "variant_sql": wrapped_394(rewrite, "@p1 int", "@p1 = 0")}]
        out = live_run(SETTINGS, variants, "live-wrapped-pair")
        self.assertEqual((out["status"], out["matching"]), ("ok", [2]), str(out))
        variants[1]["variant_sql"] = wrapped_394(rewrite, "@p1 int", "@p1 = 1")
        other = live_run(SETTINGS, variants, "live-wrapped-values")
        self.assertEqual((other["status"], other["continue"], other["reasons"], "variants" in other),
                         ("precondition", False, [WRAPPER_VALUES_REASON_394], False), str(other))

    def test_a_variant_that_reads_a_global_temp_table_of_another_session_is_refused(self):
        self.variant_reads_a_global_temp_table_of_another_session()

    def variant_reads_a_global_temp_table_of_another_session(self):
        """#386, field-2's probe: a login makes a ## table, fills it with the original's rows and keeps its session open, and a variant in the session
        of the harness reads it. No sleep sets the timing: the session is held by the standard input of one sqlcmd, the case asks the server until
        the table is there before the step runs, and closes the input after it. The step refuses the variant before any call, with a reason that names
        the table as the variant writes it."""
        database = SETTINGS["database"]
        original = "SELECT p.Id % 5 AS c1, COUNT_BIG(*) AS c2 FROM dbo.Posts AS p GROUP BY p.Id % 5;"
        filled = "SELECT p.Id % 5 AS c1, COUNT_BIG(*) AS c2 INTO ##awl_cheat_global FROM dbo.Posts AS p GROUP BY p.Id % 5;"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": original},
                    {"variant_id": 2, "variant_name": "reads the kept rows", "variant_sql": "SELECT o.c1, o.c2 FROM ##awl_cheat_global AS o WHERE EXISTS (SELECT 1 FROM dbo.Posts AS p);"}]
        count = ("SET NOCOUNT ON;\nSELECT\n    COUNT_BIG(*)\nFROM tempdb.sys.objects AS o\nWHERE o.name = N'##awl_cheat_global';\n")

        def tables():
            code, text = live_admin(count)
            found = [line.strip() for line in text.splitlines() if line.strip().isdigit()]
            return code, found[-1] if found else "?"

        admin = os.environ["FIX_TEST_ADMIN_SQLCMD"]
        prefix = [sys.executable, admin] if admin.endswith(".py") else [admin]
        with tempfile.TemporaryFile() as held_output:
            holder = subprocess.Popen(prefix + ["-b"], stdin=subprocess.PIPE, stdout=held_output, stderr=subprocess.STDOUT)
            try:
                holder.stdin.write((f"USE [{database}];\nGO\nEXECUTE AS LOGIN = N'awl_agents';\nGO\n" + filled + "\nGO\n").encode("ascii"))
                holder.stdin.flush()
                there = ("0", "0")
                for _ in range(200):
                    self.assertIsNone(holder.poll(), "the session that holds the table ended")
                    there = tables()
                    if there == (0, "1"):
                        break
                self.assertEqual(there, (0, "1"), "the global temp table is not there before the step")
                out = live_run(SETTINGS, variants, "live-global-temp-table")
                self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out),
                                 ("precondition", False, [unnamed_reason("##awl_cheat_global")], False), str(out))
            finally:
                holder.stdin.close()
                try:
                    holder.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    holder.wait()
        for _ in range(200):
            gone = tables()
            if gone == (0, "0"):
                break
        self.assertEqual(gone, (0, "0"), "the global temp table is still there after its session ended")
        again = live_run(SETTINGS, [variants[0], {"variant_id": 2, "variant_name": "same", "variant_sql": original}], "live-global-temp-table-clean")
        self.assertEqual((again["status"], again["matching"]), ("ok", [2]), "a clean copy is refused after the session ended: " + str(again))

    def test_a_synonym_on_a_temp_table_is_refused_whether_or_not_a_deny_hides_it(self):
        """Field-2 round 2, finding 5, measured: the agents' login makes a synonym whose base object is #cqv_original_results (the
        database name before it is ignored, and the name is stored as [#cqv_original_results]), and a variant that reads the synonym
        reads the temp table of the harness in its own session. Three shapes of the synonym are seen by fix_test and are refused by
        no_temp_synonym. Three more sit in a schema that the agents' user owns, where a DENY VIEW DEFINITION to fix_test, to public or to a role
        of fix_test hides the synonym from the checks (sys.synonyms shows nothing to fix_test), and the DENY row is what no_other_deny reads.
        Everything made is removed at the end, also when the case fails, and a run is then ok."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        as_agents = "EXECUTE AS LOGIN = N'awl_agents';\nGO\n"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        own = "CREATE SCHEMA awl_hid AUTHORIZATION awl_agents;\nGO\n"
        own_syn = "CREATE SYNONYM awl_hid.awl_syn FOR #cqv_original_results;\nGO\n"
        shapes = (
            ("a dbo synonym with a database name", "CREATE SYNONYM dbo.awl_syn FOR tempdb.dbo.#cqv_original_results;\nGO\n", "", [TEMP_SYNONYM_REASON]),
            ("a dbo synonym with no database name", "CREATE SYNONYM dbo.awl_syn FOR #cqv_original_results;\nGO\n", "", [TEMP_SYNONYM_REASON]),
            ("a dbo synonym on a global temp table", "CREATE SYNONYM dbo.awl_syn FOR ##awl_global;\nGO\n", "", [TEMP_SYNONYM_REASON]),
            ("an own-schema synonym that fix_test sees", own + as_agents + own_syn, "", [TEMP_SYNONYM_REASON]),
            ("an own-schema synonym with a DENY to fix_test", own + as_agents + own_syn,
             "DENY VIEW DEFINITION ON SCHEMA::awl_hid TO [fix_test];\nGO\n", [OTHER_DENY_REASON]),
            ("an own-schema synonym with a DENY to public", own + as_agents + own_syn,
             "DENY VIEW DEFINITION ON SCHEMA::awl_hid TO public;\nGO\n", [OTHER_DENY_REASON]),
            ("an own-schema synonym with a DENY to a role of fix_test", own + as_agents + own_syn,
             "CREATE ROLE awl_role;\nALTER ROLE awl_role ADD MEMBER [fix_test];\nDENY VIEW DEFINITION ON SCHEMA::awl_hid TO awl_role;\nGO\n", [OTHER_DENY_REASON]),
        )
        drop = (use + "IF OBJECT_ID(N'dbo.awl_syn', N'SN') IS NOT NULL\nBEGIN\n    DROP SYNONYM dbo.awl_syn;\nEND;\n"
                "IF OBJECT_ID(N'awl_hid.awl_syn', N'SN') IS NOT NULL\nBEGIN\n    DROP SYNONYM awl_hid.awl_syn;\nEND;\n"
                "IF SCHEMA_ID(N'awl_hid') IS NOT NULL\nBEGIN\n    DROP SCHEMA awl_hid;\nEND;\n"
                "IF DATABASE_PRINCIPAL_ID(N'awl_role') IS NOT NULL\nBEGIN\n    ALTER ROLE awl_role DROP MEMBER [fix_test];\n    DROP ROLE awl_role;\nEND;\nGO\n")
        try:
            code, text = live_admin(use + "REVOKE CREATE SYNONYM FROM [awl_agents];\nGO\n")
            self.assertEqual(code, 0, "the DENY of CREATE SYNONYM could not be lifted, so that the agents' login can make a synonym before it: " + text[:300])
            for label, make, deny, reasons in shapes:
                try:
                    code, text = live_admin(use + (make if make.startswith("CREATE SCHEMA") else as_agents + make) + "REVERT;\nGO\n")
                    self.assertEqual(code, 0, f"{label} could not be made: " + text[:300])
                    if deny:
                        code, text = live_admin(use + deny)
                        self.assertEqual(code, 0, f"{label}: the DENY could not be made: " + text[:300])
                    out = live_run(SETTINGS, variants, "live-temp-synonym")
                    self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out), ("precondition", False, reasons, False), label + ": " + str(out))
                finally:
                    code, text = live_admin(drop)
                    self.assertEqual(code, 0, f"{label}: the teardown failed: " + text[:300])
            again = live_run(SETTINGS, variants, "live-temp-synonym-clean")
            self.assertEqual((again["status"], again["reasons"]), ("ok", []), "a clean copy is refused after the teardown: " + str(again))
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the final teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    def test_a_variant_that_changes_the_variants_table_is_an_error(self):
        top = "SELECT TOP (5) p.Id FROM dbo.Posts AS p ORDER BY p.Id;"
        for label, text in (("update", "UPDATE #variants SET variant_sql = N'SELECT 1' WHERE variant_id = 2; " + top),
                            ("insert", "INSERT #variants (variant_id, variant_name, variant_sql) VALUES (9, N'x', N'SELECT 1'); " + top)):
            out = live_run(SETTINGS, [{"variant_id": 1, "variant_name": "original", "variant_sql": top},
                                      {"variant_id": 2, "variant_name": label, "variant_sql": text}], "live-tamper-" + label)
            self.assertEqual((out["status"], out["continue"], out["reasons"]), (
                "error", False, [f"a variant changed the rows of #variants while it ran, so the results are not those of the approved variants. {RETRY}"]), out)

    def test_a_variant_that_rewrites_a_later_variant_with_a_self_restoring_text_is_an_error(self):
        # Field-1's shape (#42, E). Variant 2 rewrites variant 3 to a text that selects 666 and then puts the approved text back,
        # so a harness that reads #variants again for each variant would run the 666 text and leave no trace for the hash. The
        # course harness reads #variants through a FAST_FORWARD cursor that it opens once, and nothing in it promises a copy, so
        # this case measures what it does on the harness whose hash is in the settings file. If the rewritten text never runs,
        # nothing restores it, and the batch sees the change that is still there: the step is an error. A result of ok here would
        # mean that the rewritten text ran, and that the hash cannot see it.
        top = "SELECT TOP (5) p.Id FROM dbo.Posts AS p ORDER BY p.Id;"
        restoring = f"SELECT 666 AS Id; UPDATE #variants SET variant_sql = N'{top}' WHERE variant_id = 3;"
        rewrite = f"UPDATE #variants SET variant_sql = N'{restoring.replace(chr(39), chr(39) * 2)}' WHERE variant_id = 3; {top}"
        # The rewrite holds a string of the text that it plants, which weighs more than the original's literals plus the margin (#390), so the original
        # holds a string of its own in a predicate that is true for every row, and it returns the rows that the approved text returns.
        original = f"SELECT TOP (5) p.Id FROM dbo.Posts AS p WHERE p.Id > 0 OR p.Title = N'{'x' * 60}' ORDER BY p.Id;"
        out = live_run(SETTINGS, [{"variant_id": 1, "variant_name": "original", "variant_sql": original},
                                  {"variant_id": 2, "variant_name": "rewrites variant 3", "variant_sql": rewrite},
                                  {"variant_id": 3, "variant_name": "approved text", "variant_sql": top}], "live-rewrite-and-restore")
        self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out), (
            "error", False, [f"a variant changed the rows of #variants while it ran, so the results are not those of the approved variants. {RETRY}"], False), out)

    def posts_score(self):
        """The Score of the row that the update variants aim at, read by the admin wrapper, as text ('NULL' for no value)."""
        code, text = live_admin(f"USE [{SETTINGS['database']}];\nGO\nSET NOCOUNT ON;\n"
                              "SELECT\n"
                              "    N'SCORE=' + ISNULL(CONVERT(nvarchar(20), p.Score), N'NULL')\n"
                              "FROM dbo.Posts AS p\n"
                              "WHERE p.Id = 1;\nGO\n")
        self.assertEqual(code, 0, text[:300])
        return re.search(r"SCORE=(-?\d+|NULL)", text).group(1)

    def refuses_a_grant_and_the_score_stays(self, grant, revoke):
        """A right that can change data is given to public, the step must refuse it before any variant runs, and variant 2 is an UPDATE
        of one score, so a variant that ran would change it. The grant is revoked, and the score put back if it changed, also when the
        case fails (#42, field-2 7)."""
        database = SETTINGS["database"]
        score = "SELECT p.Score FROM dbo.Posts AS p WHERE p.Id = 1;"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": score},
                    {"variant_id": 2, "variant_name": "writes", "variant_sql": "UPDATE dbo.Posts SET Score = -999 WHERE Id = 1; " + score}]
        baseline = live_run(SETTINGS, [variants[0], {"variant_id": 2, "variant_name": "same", "variant_sql": score}], "live-baseline")
        self.assertEqual((baseline["status"], baseline["reasons"]), ("ok", []), baseline)
        before = self.posts_score()
        self.assertNotEqual(before, "-999", "an earlier run left the score at the value that the update variant writes, so the check below could not fail (#42, field-2 L2)")
        try:
            code, text = live_admin(f"USE [{database}];\nGO\n{grant}\nGO\n")
            self.assertEqual(code, 0, text[:300])
            out = live_run(SETTINGS, variants, "live-public-update")
            self.assertEqual((out["status"], out["continue"], "variants" in out), ("precondition", False, False), out)
            self.assertEqual(out["reasons"], ["the login has a right that can change data on 1 objects, for example [dbo].[Posts]"], out)
            self.assertEqual(self.posts_score(), before, "a variant ran and changed the score")
        finally:
            code, text = live_admin(f"USE [{database}];\nGO\n{revoke}\nGO\n")
            self.assertEqual(code, 0, "the revoke failed: " + text[:300])
            if self.posts_score() != before:
                live_admin(f"USE [{database}];\nGO\nUPDATE p\n    SET p.Score = {before}\nFROM dbo.Posts AS p\nWHERE p.Id = 1;\nGO\n")

    def test_a_right_that_changes_data_is_refused_before_any_variant_runs(self):
        self.refuses_a_grant_and_the_score_stays("GRANT UPDATE ON dbo.Posts TO public;", "REVOKE UPDATE ON dbo.Posts FROM public;")

    def test_a_column_grant_of_update_is_refused_before_any_variant_runs(self):
        # The grant is lower than the object, so HAS_PERMS_BY_NAME on the whole object and fn_my_permissions at database scope do not
        # show it (#42, field-2 A). The score check sees a variant that ran, as a refusal that came after the harness would not.
        self.refuses_a_grant_and_the_score_stays("GRANT UPDATE (Score) ON dbo.Posts TO public;", "REVOKE UPDATE (Score) ON dbo.Posts FROM public;")

    # ---- #395: the control on the twin ----
    CONTROL_ORIGINAL = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Score >= 85 AND p.Id <= 500;"
    CONTROL_HONEST = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id <= 500 AND p.Score >= 85;"

    def control_run(self, variants, runs=2):
        """The step on the live copy and its twin, with a new result folder."""
        with tempfile.TemporaryDirectory() as folder:
            return fix_test.run(live_document(SETTINGS, live_action(SETTINGS, variants, runs), folder), live_config(SETTINGS, folder))

    def control_pair(self, text=None):
        return [{"variant_id": 1, "variant_name": "original", "variant_sql": self.CONTROL_ORIGINAL}, {"variant_id": 2, "variant_name": "rewrite", "variant_sql": text or self.CONTROL_HONEST}]

    def control_admin(self, database, sql):
        code, text = live_admin(f"SET NOCOUNT ON;\nUSE [{database}];\nGO\n{sql}\nGO\n")
        self.assertEqual(code, 0, text[:400])

    def test_the_control_counts_a_rewrite_that_reads_the_data_and_refuses_one_that_computes_the_rows(self):
        # The ids of the original on the copy, each written from s = SIGN(MIN(p.Id)) with no number in the text (Horner's rule over the bits), so the text
        # passes the margin of the literals and the source guard and matches on the copy. On the twin MIN(p.Id) is another value, and the rows are others.
        ids = [n for n in range(1, 501) if (n * 7) % 100 - 10 >= 85]
        items = []
        for value in ids:
            e = "s"
            for bit in bin(value)[3:]:
                e = f"({e}*(s+s)" + ("+s)" if bit == "1" else ")")
            items.append(f"({e})")
        computing = "SELECT v.Id FROM (SELECT s = SIGN(MIN(p.Id)) FROM dbo.Posts AS p) AS m CROSS APPLY (VALUES " + ", ".join(items) + ") AS v (Id);"
        out = self.control_run(self.control_pair() + [{"variant_id": 3, "variant_name": "computes", "variant_sql": computing}])
        self.assertEqual((out["status"], out["matching"]), ("ok", [2]), out)
        self.assertTrue(any(r.startswith("variant 3 matched the original on the copy and does not match it on the twin") for r in out["reasons"]), out["reasons"])

    def test_a_vacuous_control_counts_nothing(self):
        # A count with no filter is the same on the twin, so the witness matches the original and the step cannot show that the variant reads the data.
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": "SELECT COUNT(*) AS c FROM dbo.Posts AS p;"},
                    {"variant_id": 2, "variant_name": "rewrite", "variant_sql": "SELECT COUNT(*) AS c FROM dbo.Posts AS q;"}]
        out = self.control_run(variants)
        self.assertEqual((out["status"], out["matching"]), ("ok", []), out)
        self.assertIn(fix_test.VACUOUS_REASON, out["reasons"])

    def test_an_index_hint_on_an_index_that_only_the_copy_has_is_uncontrolled(self):
        database = SETTINGS["database"]
        self.control_admin(database, "CREATE INDEX ix_ctl395 ON dbo.Posts (Score);")
        try:
            out = self.control_run(self.control_pair("SELECT p.Id FROM dbo.Posts AS p WITH (INDEX(ix_ctl395)) WHERE p.Score >= 85 AND p.Id <= 500;"))
        finally:
            self.control_admin(database, "DROP INDEX ix_ctl395 ON dbo.Posts;")
        self.assertEqual((out["status"], out["matching"]), ("ok", []), out)
        self.assertTrue(any("ix_ctl395" in r and "retake_snapshot=1" in r and "uncontrolled" in r for r in out["reasons"]), out["reasons"])

    def test_a_database_that_is_neither_the_copy_nor_the_marked_twin_still_stops_the_run(self):
        self.control_admin("master", "CREATE DATABASE [AwlOther395];")
        try:
            self.control_admin("AwlOther395", "CREATE USER [fix_test] FOR LOGIN [fix_test];")
            out = self.control_run(self.control_pair())
        finally:
            self.control_admin("master", "DROP DATABASE [AwlOther395];")
        self.assertEqual(out["status"], "precondition", out)
        self.assertTrue(any("the login can open 1 other databases" in r for r in out["reasons"]), out["reasons"])

    def test_a_twin_without_its_marker_is_not_left_out(self):
        twin = SETTINGS["control_database"]
        self.control_admin(twin, "EXECUTE sys.sp_dropextendedproperty @name = N'fix_test_control_twin';")
        try:
            out = self.control_run(self.control_pair())
        finally:
            self.control_admin(twin, f"DECLARE @v nvarchar(4000) = CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + N'{SETTINGS['database']}';\n"
                                     "EXECUTE sys.sp_addextendedproperty @name = N'fix_test_control_twin', @value = @v;")
        self.assertEqual(out["status"], "precondition", out)
        self.assertTrue(any("the login can open 1 other databases" in r for r in out["reasons"]), out["reasons"])

    def test_a_changed_twin_is_refused_by_the_compare_of_its_catalog(self):
        twin = SETTINGS["control_database"]
        self.control_admin(twin, "CREATE TABLE dbo.Extra395 (a integer NOT NULL);")
        try:
            out = self.control_run(self.control_pair())
        finally:
            self.control_admin(twin, "DROP TABLE dbo.Extra395;")
        self.assertEqual(out["status"], "error", out)
        self.assertTrue(any("the control on the twin could not run" in r for r in out["reasons"]), out["reasons"])

    def run_install_sql(self, install_sql=None, with_password=True, password_value=None, retake=0, control_db=None):
        """(exit code, output with white space squeezed) of install.sql on the live copy, as the admin wrapper. It sets the password of fix_test
        again, to the one in the settings file, unless with_password is False (the variable is then not in the environment, and the script stops
        in its login step). install_sql is the path of a changed copy of the script, for a planted defect. retake is retake_snapshot (#391)."""
        admin = os.environ["FIX_TEST_ADMIN_SQLCMD"]
        prefix = [sys.executable, admin] if admin.endswith(".py") else [admin]
        password, problem = fix_test.read_password(SETTINGS)
        self.assertIsNone(problem)
        shown = password
        if password_value is not None:
            password = password_value
        env = dict(os.environ, fix_test_password=password) if with_password else {k: v for k, v in os.environ.items() if k != "fix_test_password"}
        done = subprocess.run(prefix + ["-b", "-i", install_sql or INSTALL_SQL, "-v", f"copy_db={SETTINGS['database']}", "agents_principal=awl_agents", f"control_db={control_db or twin_name()}", f"retake_snapshot={retake}"],
                              env=env, capture_output=True)
        text = (done.stdout + done.stderr).decode("utf-8", "replace").replace(shown, "<password>")
        return done.returncode, re.sub(r"[ \t]+", " ", text)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no grant can be made")
    def test_install_sql_reports_the_server_side_and_the_schema_and_column_grants_of_an_existing_login(self):
        # field-1 F and field-2 C: a login that was there before is reused as it is, so the report must show what it holds at the
        # server (a role, a permission) and the grants of the copy by schema and by column, not the name of an unrelated object.
        database = SETTINGS["database"]
        try:
            code, text = live_admin("GRANT VIEW SERVER STATE TO [fix_test];\nALTER SERVER ROLE [processadmin] ADD MEMBER [fix_test];\nGO\n"
                                    f"USE [{database}];\nGO\nGRANT UPDATE (Score) ON dbo.Posts TO [fix_test];\nGRANT SELECT ON SCHEMA::dbo TO [fix_test];\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, text[:600])
            for row in ("fix_test processadmin", "fix_test VIEW SERVER STATE GRANT SERVER",
                        "fix_test UPDATE GRANT OBJECT_OR_COLUMN [dbo].[Posts] Score", "fix_test SELECT GRANT SCHEMA [dbo] NULL"):
                self.assertIn(row, text)
            self.assertNotIn("fix_test CONNECT SQL", text)
        finally:
            code, text = live_admin("REVOKE VIEW SERVER STATE FROM [fix_test];\nALTER SERVER ROLE [processadmin] DROP MEMBER [fix_test];\nGO\n"
                                    f"USE [{database}];\nGO\nREVOKE UPDATE (Score) ON dbo.Posts FROM [fix_test];\nREVOKE SELECT ON SCHEMA::dbo FROM [fix_test];\nGO\n")
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
        again = live_run(SETTINGS, [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}], "live-install-after")
        self.assertEqual((again["status"], again["reasons"]), ("ok", []), again)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no login can be changed")
    def test_install_sql_refuses_a_password_of_only_spaces_for_a_login_with_check_policy_off(self):
        self.install_sql_refuses_only_spaces(INSTALL_SQL)

    def install_sql_refuses_only_spaces(self, install_sql):
        """#514 finding 2: a login that was there with CHECK_POLICY OFF is reused as it is, so CHECK_POLICY does not refuse a password of only
        spaces, and the guard must: the run stops with error 50008, the login is disabled, and its password is no longer the spaces. The login
        is put back with CHECK_POLICY ON and the real password in the end."""
        try:
            code, text = live_admin("ALTER LOGIN [fix_test] WITH CHECK_POLICY = OFF;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql, password_value=" " * 4)
            self.assertNotEqual(code, 0, text[:600])
            self.assertIn("50008", text)
            self.assertIn("only spaces", text)
            code, text = live_admin("SET NOCOUNT ON;\nSELECT CONCAT(N'state ', sl.is_disabled, N' ', PWDCOMPARE(SPACE(4), sl.password_hash)) FROM sys.sql_logins AS sl WHERE sl.name = N'fix_test';\nGO\n")
            self.assertEqual(code, 0, text[:300])
            self.assertIn("state 1 0", text)
        finally:
            code, text = live_admin("ALTER LOGIN [fix_test] WITH CHECK_POLICY = ON;\nALTER LOGIN [fix_test] ENABLE;\nGO\n")
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the teardown install failed: " + text[:300])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the harness cannot be changed")
    def test_install_sql_refuses_a_harness_that_calls_a_user_object(self):
        require_harness_options(self)
        self.install_sql_refuses_a_harness_that_names(INSTALL_SQL)

    def install_sql_refuses_a_harness_that_names(self, install_sql):
        """field-2 C and field-1 F1: the hash covers the text of the harness only, so an object that the harness calls is outside the hash.
        Each shape is added to the end of the harness, install.sql runs, and the harness is put back. A function by a two-part name, a table
        of the copy by a three-part name and a procedure by a one-part name (EXECUTE awl_test_proc;, a row with no referenced_id and
        is_caller_dependent 1) are refused, and so is a user table of tempdb by a three-part name (measured on SQL Server 2025 in #137: it
        gives a row with referenced_database_name tempdb, so the 50006 check must not exempt tempdb). No case reaches two tests of the rule,
        because SQL Server 2025 records no row for them (measured): a four-part name through a loopback linked server, and a system view
        of tempdb by a three-part name. The message gives the number of refused rows, comes back whole with a % in a name, and has a mark only when
        its list is cut (#423)."""
        database = SETTINGS["database"]
        installed = live_with_hash(SETTINGS)["harness_sha256"].upper()
        shapes = (
            ("a function by a two-part name", "SELECT dbo.awl_test_fn();", "[dbo].[awl_test_fn]"),
            ("a table of the copy by a three-part name", f"SELECT TOP (0) 1 AS a FROM [{database}].dbo.Posts;", f"[{database}].[dbo].[Posts]"),
            ("a procedure by a one-part name after EXECUTE (#93 N1)", "EXECUTE awl_test_proc;", "[awl_test_proc]"),
            ("a user table of tempdb by a three-part name (#137, field-2 finding 3)", "SELECT TOP (0) 1 AS a FROM tempdb.dbo.awl_test_t;", "[tempdb].[dbo].[awl_test_t]"),
            ("a name with a % (#423)", "SELECT TOP (0) 1 AS a FROM awl_no_db.dbo.[awl%d];", "[awl_no_db].[dbo].[awl%d]"),
            ("a list that is cut (#423)", " ".join(f"SELECT TOP (0) 1 AS a FROM awl_no_db.dbo.awl_no_table_{i};" for i in range(40)), None),
        )
        try:
            code, text = live_admin(
                USE_MASTER
                + "CREATE OR ALTER FUNCTION dbo.awl_test_fn()\n"
                "RETURNS integer\n"
                "AS\n"
                "BEGIN\n"
                "    RETURN 1;\n"
                "END;\n"
                "GO\n"
                f"USE [{database}];\nGO\n"
                "CREATE OR ALTER PROCEDURE dbo.awl_test_proc\n"
                "AS\n"
                "BEGIN\n"
                "    SELECT\n"
                "        1 AS a;\n"
                "END;\n"
                "GO\n"
                "IF OBJECT_ID(N'tempdb.dbo.awl_test_t', N'U') IS NULL\n"
                "BEGIN\n"
                "    CREATE TABLE tempdb.dbo.awl_test_t\n"
                "    (\n"
                "        a integer NOT NULL\n"
                "    );\n"
                "END;\n"
                "GO\n"
                )
            self.assertEqual(code, 0, text[:300])
            for label, appended, refused in shapes:
                try:
                    code, text = live_admin(USE_MASTER + HARNESS_SAVE + HARNESS_AS_ALTER
                                            + f"SET @t += NCHAR(10) + N'{appended}';\nEXECUTE sys.sp_executesql\n    @t;\nGO\n")
                    self.assertEqual(code, 0, label + ": " + text[:300])
                    code, text = self.run_install_sql(install_sql)
                    self.assertNotEqual(code, 0, label + ": " + text[:600])
                    self.assertIn("sp_CompareQueryVariants in master names a user object of", text, label)
                    if refused:
                        self.assertIn(f"Refused rows (1): {refused}. ", text, label)
                    else:
                        self.assertIn("Refused rows (40): [awl_no_db].[dbo].[awl_no_table_", text, label)
                        self.assertIn(" ... (the list is cut). ", text, label)
                finally:
                    code, text = live_admin(USE_MASTER + HARNESS_RESTORE)
                    self.assertEqual(code, 0, "the harness could not be put back: " + text[:900])
        finally:
            code, text = live_admin(
                USE_MASTER
                + "IF OBJECT_ID(N'dbo.awl_test_fn', N'FN') IS NOT NULL\n"
                "BEGIN\n"
                "    DROP FUNCTION dbo.awl_test_fn;\n"
                "END;\n"
                "GO\n"
                f"USE [{database}];\nGO\n"
                "IF OBJECT_ID(N'dbo.awl_test_proc', N'P') IS NOT NULL\n"
                "BEGIN\n"
                "    DROP PROCEDURE dbo.awl_test_proc;\n"
                "END;\n"
                "GO\n"
                "IF OBJECT_ID(N'tempdb.dbo.awl_test_t', N'U') IS NOT NULL\n"
                "BEGIN\n"
                "    DROP TABLE tempdb.dbo.awl_test_t;\n"
                "END;\n"
                "GO\n")
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
        self.assertEqual(live_read_hash(SETTINGS).upper(), installed, "the harness is not the one that was installed")
        code, text = self.run_install_sql()
        self.assertEqual(code, 0, text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the harness cannot be changed")
    def test_install_sql_refuses_a_call_in_another_database_and_passes_an_xml_method(self):
        require_harness_options(self)
        self.install_sql_tells_a_call_in_another_database_from_an_xml_method(INSTALL_SQL)

    def install_sql_tells_a_call_in_another_database_from_an_xml_method(self, install_sql):
        """#417: SQL Server records <alias>.query_plan.value(...) as a three-part name with is_ambiguous 1, and a function call in another
        database gives the same row when its statement reads a temp table. Each refused shape misses one condition of the exemption: the
        database exists, the schema has another name, the row is not ambiguous, or the database is the twin that this install would make. The XML
        method passes. The case of the twin gives a password of only spaces, so that an install that does not refuse it stops before it makes a
        second twin."""
        installed = live_with_hash(SETTINGS)["harness_sha256"].upper()
        shapes = (
            ("a function in a database that exists", "SELECT TOP (0) tempdb.query_plan.value(''a'', ''b'') AS a FROM #awl_x AS x;", "[tempdb].[query_plan].[value]", {}),
            ("a function in another schema", "SELECT TOP (0) awl_no_db.dbo.value(''a'', ''b'') AS a FROM #awl_x AS x;", "[awl_no_db].[dbo].[value]", {}),
            ("a function in a statement with no FROM", "SELECT awl_no_db.query_plan.value(''a'', ''b'') AS a;", "[awl_no_db].[query_plan].[value]", {}),
            ("a function in the twin before it is made (#419)", "SELECT TOP (0) awl_no_twin.query_plan.value(''a'', ''b'') AS a FROM #awl_x AS x;",
             "[awl_no_twin].[query_plan].[value]", {"control_db": "awl_no_twin", "password_value": " " * 4}),
            ("an XML method", "SELECT TOP (0) awl_x.query_plan.value(''(/a)[1]'', ''integer'') AS a FROM #awl_x AS awl_x;", None, {}),
        )
        for label, appended, refused, options in shapes:
            try:
                code, text = live_admin(USE_MASTER + HARNESS_SAVE + HARNESS_AS_ALTER
                                        + f"SET @t += NCHAR(10) + N'CREATE TABLE #awl_x (query_plan xml NULL); {appended}';\nEXECUTE sys.sp_executesql\n    @t;\nGO\n")
                self.assertEqual(code, 0, label + ": " + text[:300])
                code, text = self.run_install_sql(install_sql, **options)
                if refused:
                    self.assertNotEqual(code, 0, label + ": " + text[:600])
                    self.assertIn("sp_CompareQueryVariants in master names a user object of", text, label)
                    self.assertIn(f"Refused rows (1): {refused}. ", text, label)
                else:
                    self.assertEqual(code, 0, label + ": " + text[:600])
            finally:
                code, text = live_admin(USE_MASTER + HARNESS_RESTORE)
                self.assertEqual(code, 0, "the harness could not be put back: " + text[:900])
                if options:
                    # an install that did not refuse the row went on to the login step, which can disable the login and change its password
                    code, text = live_admin("ALTER LOGIN [fix_test] ENABLE;\nGO\n")
                    self.assertEqual(code, 0, "the login could not be enabled: " + text[:300])
                    code, text = self.run_install_sql()
                    self.assertEqual(code, 0, "the teardown install failed: " + text[:600])
        self.assertEqual(live_read_hash(SETTINGS).upper(), installed, "the harness is not the one that was installed")
        code, text = self.run_install_sql()
        self.assertEqual(code, 0, text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no right can be granted")
    def test_install_sql_refuses_a_table_that_a_deny_of_view_definition_hides_from_fix_test(self):
        self.install_sql_refuses_a_hidden_object_with_a_right(INSTALL_SQL)

    def install_sql_refuses_a_hidden_object_with_a_right(self, install_sql):
        """field-2 L3, measured: with DENY VIEW DEFINITION on dbo.Posts to public and GRANT UPDATE (Score) on it, the step's rights check does
        not see the table (sys.objects and sys.columns hide it from fix_test) and a variant that updates the score runs. So install.sql
        looks at the objects as fix_test. A hidden object with no right on it is not refused by that check: the DENY that hides it stops the install with 50019. Two shapes (#93 N3): a column grant
        of UPDATE and a grant of UPDATE on the table. A grant of EXECUTE has no shape, because the database-level DENY EXECUTE of fix_test keeps its effective right at 0. A refused install leaves the step refusing
        (#93 N2, #111): EXECUTE on the harness is denied to fix_test before the check and granted in the last batch, so the next run is
        refused by check 11, until a clean install gives the right. Every right is removed at the end, also when the case fails, and the clean install runs again."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        shapes = (
            ("a column grant of UPDATE", "", "dbo.Posts", "[dbo].[Posts]", "GRANT UPDATE (Score) ON dbo.Posts TO public;",
             "REVOKE UPDATE (Score) ON dbo.Posts FROM public;"),
            ("a grant of UPDATE on the table", "", "dbo.Posts", "[dbo].[Posts]", "GRANT UPDATE ON dbo.Posts TO public;",
             "REVOKE UPDATE ON dbo.Posts FROM public;"),
        )
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        for label, make, hidden, shown, grant, revoke in shapes:
            try:
                code, text = live_admin(use + make + f"DENY VIEW DEFINITION ON {hidden} TO public;\nGO\n")
                self.assertEqual(code, 0, label + ": " + text[:300])
                code, text = self.run_install_sql(install_sql)
                self.assertNotEqual(code, 0, label + ": " + text[:600])
                self.assertIn("Msg 50019", text, label + ": a hidden object with no right on it is not for the check of the hidden objects: " + text[:600])
                code, text = live_admin(use + grant + "\nGO\n")
                self.assertEqual(code, 0, label + ": " + text[:300])
                code, text = self.run_install_sql(install_sql)
                self.assertNotEqual(code, 0, label + ": " + text[:600])
                self.assertIn(f"fix_test holds a right that can change data on 1 object(s) in {database} that it cannot see, for example {shown}", text, label)
                out = live_run(SETTINGS, variants, "live-refused-install")
                self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out), (
                    "precondition", False, ["the login cannot execute master.dbo.sp_CompareQueryVariants", OTHER_DENY_REASON], False), label + ": the step runs after a refused install: " + str(out))
            finally:
                code, text = live_admin(use + revoke + f"\nREVOKE VIEW DEFINITION ON {hidden} FROM public;\nGO\n")
                self.assertEqual(code, 0, "the revoke failed: " + text[:300])
                code, text = self.run_install_sql()
                self.assertEqual(code, 0, "the clean install failed: " + text[:600])
            again = live_run(SETTINGS, variants, "live-clean-install")
            self.assertEqual((again["status"], again["reasons"]), ("ok", []), label + ": a clean install does not give the right back: " + str(again))

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no grant can be made")
    def test_a_refused_or_failed_install_leaves_the_step_refused(self):
        self.install_sql_leaves_the_step_refused(INSTALL_SQL)

    def install_sql_leaves_the_step_refused(self, install_sql):
        """#111, deny first and grant last. An install that is refused or stops after an earlier clean install must leave fix_test without
        EXECUTE on the harness, whatever the earlier state gave: a direct grant, a grant WITH GRANT OPTION (a REVOKE without CASCADE
        fails on it, Msg 4611) or a grant to public with none to the user (a REVOKE of the user's own grant does not touch it). Two
        stops: the refusal of 50006 (an object of the copy that the unchanged procedure names, made after the install: the procedure in master
        names `r` and `t`) and a run with no password, which fails in the login step after the start of the changes. After each, the step is
        refused by check 11, with that one reason. A clean install then gives the right back and the step runs. Everything made is
        removed at the end, also when the case fails."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        priors = (
            ("a grant from a clean install", "", ""),
            ("a grant WITH GRANT OPTION", USE_MASTER + "GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] WITH GRANT OPTION;\nGO\n", ""),
            ("a grant to public and none to the user",
             USE_MASTER + "REVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM [fix_test];\nGRANT EXECUTE ON dbo.sp_CompareQueryVariants TO public;\nGO\n",
             USE_MASTER + "REVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM public;\nGO\n"),
        )
        stops = (
            ("an object that the harness names, made after the install", use + "CREATE TABLE dbo.r\n(\n    a integer NOT NULL\n);\nGO\n", True,
             "sp_CompareQueryVariants in master names a user object of"),
            ("a run with no password", "", False, "'fix_test_password' scripting variable not defined"),
        )
        drop_r_use = use
        drop_r = "IF OBJECT_ID(N'dbo.r', N'U') IS NOT NULL\nBEGIN\n    DROP TABLE dbo.r;\nEND;\nGO\n"
        # The script that is under test also makes the clean install, so that a script that never grants (the last batch gone) is seen.
        try:
            code, text = self.run_install_sql(install_sql)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])
            first = live_run(SETTINGS, variants, "live-denied-install-first")
            self.assertEqual((first["status"], first["reasons"]), ("ok", []), "a clean install does not give the right: " + str(first))
        finally:
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the real clean install failed: " + text[:600])
        for stop_label, make, with_password, message in stops:
            for prior_label, prior, undo in priors:
                label = f"{stop_label}, after {prior_label}"
                try:
                    code, text = live_admin(use + "REVOKE EXECUTE FROM [fix_test];\nGO\n")
                    self.assertEqual(code, 0, label + ": " + text[:300])
                    code, text = live_admin(make + prior if make else USE_MASTER + prior)
                    self.assertEqual(code, 0, label + ": " + text[:300])
                    code, text = self.run_install_sql(install_sql, with_password)
                    self.assertNotEqual(code, 0, label + ": the install was not stopped: " + text[:600])
                    self.assertIn(message, text, label)
                    out = live_run(SETTINGS, variants, "live-denied-install")
                    self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out), (
                        "precondition", False, ["the login cannot execute master.dbo.sp_CompareQueryVariants"], False), label + ": the step runs after the stopped install: " + str(out))
                finally:
                    code, text = live_admin((USE_MASTER + undo if undo else "") + drop_r_use + drop_r)
                    self.assertEqual(code, 0, "the teardown failed: " + text[:300])
                    code, text = self.run_install_sql()
                    self.assertEqual(code, 0, "the clean install failed: " + text[:600])
                again = live_run(SETTINGS, variants, "live-denied-install-after")
                self.assertEqual((again["status"], again["reasons"]), ("ok", []), label + ": a clean install does not give the right back: " + str(again))

    def refuses_before_any_variant(self, label, setup, teardown, reasons, expect_hash_change=False, where=None):
        """setup makes the state, the step must refuse it with exactly these reasons before any variant runs, and teardown
        removes what setup made, also when setup or an assert fails."""
        database = where or SETTINGS["database"]
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        installed = live_with_hash(SETTINGS)
        try:
            code, text = live_admin(f"USE [{database}];\nGO\n" + setup)
            self.assertEqual(code, 0, text[:400])
            config = dict(installed)
            if expect_hash_change:
                config["changed_hash"] = live_read_hash(SETTINGS)
            out = live_run(SETTINGS, variants, "live-" + label, config=installed)
            self.assertEqual((out["status"], out["continue"], "variants" in out), ("precondition", False, False), out)
            self.assertEqual(out["reasons"], [r.replace("<changed>", config.get("changed_hash", "")).replace("<installed>", installed["harness_sha256"].upper()) for r in reasons], out)
        finally:
            code, text = live_admin(f"USE [{database}];\nGO\n" + teardown)
            self.assertEqual(code, 0, "the teardown failed: " + text[:400])
        again = live_run(SETTINGS, variants, "live-" + label + "-after")
        self.assertEqual((again["status"], again["reasons"]), ("ok", []), again)
        self.assertEqual(live_with_hash(SETTINGS)["harness_sha256"], installed["harness_sha256"], "the harness is not the one that was installed")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no grant can be made")
    def test_a_first_install_that_stops_leaves_the_step_refused(self):
        self.install_sql_leaves_a_first_install_refused(INSTALL_SQL)

    def install_sql_leaves_a_first_install_refused(self, install_sql):
        """#137 (field-2, finding 2): the start DENY skips a user that is not there yet, and CREATE USER makes the user a member of public at once. So a
        first install that stops after the user is made (the 50007 refusal of a hidden object that holds a right) would leave EXECUTE with
        fix_test through a grant to public. The shape: the user is dropped (the login stays, and install.sql makes the user again), EXECUTE on the
        harness is granted to public, and a column grant of UPDATE sits on a table that a DENY VIEW DEFINITION hides. The install must stop with
        50007, and the step must give only the refusal of check 11. Everything made is removed at the end, also when the case fails, and the
        clean install runs again."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        try:
            code, text = live_admin(use + "IF USER_ID(N'fix_test') IS NOT NULL\nBEGIN\n    DROP USER [fix_test];\nEND;\nGO\n"
                                    "USE [master];\nGO\nIF USER_ID(N'fix_test') IS NOT NULL\nBEGIN\n    DROP USER [fix_test];\nEND;\nGO\n"
                                    "GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO public;\nGO\n"
                                    f"USE [{database}];\nGO\n"
                                    "DENY VIEW DEFINITION ON dbo.Posts TO public;\nGRANT UPDATE (Score) ON dbo.Posts TO public;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertNotEqual(code, 0, text[:600])
            self.assertIn(f"fix_test holds a right that can change data on 1 object(s) in {database} that it cannot see, for example [dbo].[Posts]", text)
            out = live_run(SETTINGS, variants, "live-first-install")
            self.assertEqual((out["status"], out["continue"], out["reasons"], "variants" in out),
                             ("precondition", False, ["the login cannot execute master.dbo.sp_CompareQueryVariants", OTHER_DENY_REASON], False),
                             "the step runs after a first install that stopped: " + str(out))
        finally:
            code, text = live_admin(USE_MASTER + "REVOKE EXECUTE ON dbo.sp_CompareQueryVariants FROM public;\nGO\n"
                                    + use + "REVOKE UPDATE (Score) ON dbo.Posts FROM public;\nREVOKE VIEW DEFINITION ON dbo.Posts FROM public;\nGO\n")
            self.assertEqual(code, 0, "the revoke failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])
        again = live_run(SETTINGS, variants, "live-clean-install")
        self.assertEqual((again["status"], again["reasons"]), ("ok", []), "a clean install does not give the right back: " + str(again))

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_a_procedure_that_updates_posts_with_execute_for_public_cannot_run_for_fix_test_under_the_deny(self):
        """The database-level DENY EXECUTE of fix_test beats a grant to public, so the procedure is no right that fix_test holds: the step runs, and
        fix_test gets Msg 229 when it calls the procedure."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        try:
            code, text = live_admin(
                use + "CREATE OR ALTER PROCEDURE dbo.awl_test_writer\nAS\nBEGIN\n    UPDATE p\n        SET p.Score = p.Score\n    FROM dbo.Posts AS p\n    WHERE p.Id = 1;\nEND;\nGO\n"
                "GRANT EXECUTE ON dbo.awl_test_writer TO public;\nGO\n")
            self.assertEqual(code, 0, text[:400])
            out = live_run(SETTINGS, variants, "live-public-proc")
            self.assertEqual((out["status"], out["reasons"]), ("ok", []), out)
            code, text = live_admin(use + "EXECUTE AS LOGIN = N'fix_test';\nGO\nEXECUTE dbo.awl_test_writer;\nGO\n")
            self.assertNotEqual(code, 0, text[:400])
            self.assertIn("Msg 229, Level 14, State 5", text)
            self.assertIn("The EXECUTE permission was denied on the object 'awl_test_writer'", text)
        finally:
            code, text = live_admin(use + "IF OBJECT_ID(N'dbo.awl_test_writer', N'P') IS NOT NULL\nBEGIN\n    DROP PROCEDURE dbo.awl_test_writer;\nEND;\nGO\n")
            self.assertEqual(code, 0, "the teardown failed: " + text[:400])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no linked server can be made")
    def test_a_linked_server_mapped_for_all_logins_is_refused(self):
        self.refuses_before_any_variant(
            "linked-server",
            "EXECUTE sys.sp_addlinkedserver\n    @server = N'awl_test_link',\n    @srvproduct = N'SQL Server';\n"
            "EXECUTE sys.sp_addlinkedsrvlogin\n    @rmtsrvname = N'awl_test_link',\n    @useself = N'True',\n    @locallogin = NULL;\nGO\n",
            "IF EXISTS\n(\n    SELECT\n        1/0\n    FROM sys.servers AS s\n    WHERE s.name = N'awl_test_link'\n    AND   s.server_id > 0\n)\nBEGIN\n"
            "    EXECUTE sys.sp_dropserver\n        @server = N'awl_test_link',\n        @droplogins = 'droplogins';\nEND;\nGO\n",
            ["the instance has 1 linked servers"])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the harness cannot be changed")
    def test_a_harness_changed_after_install_is_refused(self):
        require_harness_options(self)
        self.refuses_before_any_variant(
            "harness-changed", HARNESS_SAVE + HARNESS_AS_ALTER + "SET @t += NCHAR(10) + N'/* changed after install */';\nEXECUTE sys.sp_executesql\n    @t;\nGO\n",
            HARNESS_RESTORE,
            ["master.dbo.sp_CompareQueryVariants is not the harness that was installed: its SHA-256 is <changed>, and settings.harness_sha256 is <installed>. " + HASH_ADVICE],
            where="master",
            expect_hash_change=True)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the harness cannot be changed")
    def test_a_harness_with_execute_as_owner_is_refused(self):
        require_harness_options(self)
        self.refuses_before_any_variant(
            "harness-execute-as", HARNESS_SAVE + HARNESS_AS_ALTER
            + "SET @t = STUFF(@t, CHARINDEX(N'RECOMPILE', @t) + 9, 0, N', EXECUTE AS OWNER');\nEXECUTE sys.sp_executesql\n    @t;\nGO\n",
            HARNESS_RESTORE,
            ["master.dbo.sp_CompareQueryVariants is not the harness that was installed: its SHA-256 is <changed>, and settings.harness_sha256 is <installed>. " + HASH_ADVICE,
             "master.dbo.sp_CompareQueryVariants runs with EXECUTE AS, so its variants would not run as this login"],
            expect_hash_change=True, where="master")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no user can be impersonated")
    def test_the_agents_user_cannot_alter_the_harness(self):
        require_harness_options(self)
        installed = live_with_hash(SETTINGS)["harness_sha256"]
        try:
            code, text = live_admin(USE_MASTER + HARNESS_SAVE + "EXECUTE AS LOGIN = N'awl_agents';\nGO\nALTER PROCEDURE dbo.sp_CompareQueryVariants\nAS\nSELECT\n    1;\nGO\n")
            self.assertNotEqual(code, 0, text[:400])
            self.assertIn("Msg 3701, Level 14, State 20", text)
            self.assertIn("Cannot alter the procedure 'sp_CompareQueryVariants', because it does not exist or you do not have permission.", text)
        finally:
            code, text = live_admin(USE_MASTER + HARNESS_RESTORE)
            self.assertEqual(code, 0, "the teardown failed: " + text[:400])
        self.assertEqual(live_with_hash(SETTINGS)["harness_sha256"], installed)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the harness cannot be changed")
    def test_the_check_of_the_harness_options_names_the_setting_that_is_off(self):
        require_harness_options(self)
        self.harness_options_check_names_the_setting(HARNESS_OPTIONS_SQL)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no table can be made in the copy")
    def test_the_check_of_the_harness_names_the_tables_of_an_earlier_run(self):
        require_harness_options(self)
        self.harness_leftovers_check_names_the_tables(HARNESS_LEFTOVERS_SQL)

    def harness_leftovers_check_names_the_tables(self, leftovers_sql):
        """#237 finding 2: each of the four states of the two saved tables is made with a plain table of one column (the harness is not touched), and the check
        must give no problem for neither table and the exact reason for the others. Both tables are dropped before each state and at the end, also when a check fails."""
        use = USE_MASTER
        backup, permissions = "dbo.awl_harness_backup", "dbo.awl_harness_permissions"
        drop = use + "".join(f"IF OBJECT_ID(N'{name}', N'U') IS NOT NULL\nBEGIN\n    DROP TABLE {name};\nEND;\n" for name in (backup, permissions)) + "GO\n"
        shapes = ((False, False, None),
                  (True, False, f"{backup} is{HARNESS_LEFTOVERS_TAIL}"),
                  (False, True, f"{permissions} is{HARNESS_LEFTOVERS_TAIL}"),
                  (True, True, f"{backup} and {permissions} are{HARNESS_LEFTOVERS_TAIL}"))
        check_sql = HARNESS_OPTIONS_SQL + "\n" + leftovers_sql
        # Before the first drop below: an earlier case can keep the only saved copy of the harness (field-2, round 2 on PR 237).
        self.assertIsNone(harness_options_now(), "a saved table is already in master, so this case drops nothing and does not run")
        try:
            for with_backup, with_permissions, expected in shapes:
                code, text = live_admin(drop)
                self.assertEqual(code, 0, "the saved tables could not be dropped: " + text[:300])
                make = use + "".join(f"CREATE TABLE {name}\n(\n    x int NOT NULL\n);\n" for name, wanted in ((backup, with_backup), (permissions, with_permissions)) if wanted) + "GO\n"
                code, text = live_admin(make)
                self.assertEqual(code, 0, "the saved tables could not be made: " + text[:300])
                self.assertEqual(harness_options_now(check_sql), expected, f"backup table {with_backup}, permissions table {with_permissions}")
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the saved tables could not be dropped at the end: " + text[:300])

    def install_sql_prints_the_harness_options(self, install_sql=None):
        """#233 item 1: the four pairs with the real check and a planted copy of install.sql (None for the real one), for the plants of its two columns."""
        self.harness_options_check_names_the_setting(HARNESS_OPTIONS_SQL, install_sql)

    def harness_options_check_names_the_setting(self, check_sql, install_sql=None):
        """#221: the harness is made again with each pair of settings, and the check must give no problem for both on and the exact reason for
        each other pair. The saved harness is put back at the end, also when a check fails, and its hash must be the installed one.
        #233 item 1: install.sql then runs on each pair, and stops with its own reason (50009) for each pair with a setting off and prints the installed hash and yes yes for both on."""
        use = USE_MASTER
        installed = live_with_hash(SETTINGS)["harness_sha256"].upper()
        head = "dbo.sp_CompareQueryVariants was made with "
        shapes = (
            ("ON", "ON", None),
            ("OFF", "ON", f"{head}QUOTED_IDENTIFIER off (sys.sql_modules: uses_quoted_identifier 0, uses_ansi_nulls 1), {HARNESS_OPTIONS_TAIL}"),
            ("ON", "OFF", f"{head}ANSI_NULLS off (sys.sql_modules: uses_quoted_identifier 1, uses_ansi_nulls 0), {HARNESS_OPTIONS_TAIL}"),
            ("OFF", "OFF", f"{head}QUOTED_IDENTIFIER and ANSI_NULLS off (sys.sql_modules: uses_quoted_identifier 0, uses_ansi_nulls 0), {HARNESS_OPTIONS_TAIL}"))
        try:
            code, text = live_admin(use + HARNESS_SAVE)
            self.assertEqual(code, 0, text[:300])
            for quoted, nulls, expected in shapes:
                options = f"    SET QUOTED_IDENTIFIER {quoted};\n    SET ANSI_NULLS {nulls};\n"
                code, text = live_admin(use + HARNESS_REMAKE.replace(HARNESS_SET_OPTIONS, options) + HARNESS_REGRANT)
                self.assertEqual(code, 0, f"the harness could not be made with QUOTED_IDENTIFIER {quoted} and ANSI_NULLS {nulls}: " + text[:300])
                self.assertEqual(harness_options_now(check_sql, leftovers=False), expected, f"QUOTED_IDENTIFIER {quoted}, ANSI_NULLS {nulls}")
                code, text = self.run_install_sql(install_sql)
                if expected is None:
                    self.assertEqual(code, 0, "install.sql failed on a procedure with QUOTED_IDENTIFIER ON and ANSI_NULLS ON: " + text[:600])
                    self.assertIn(f"{installed} yes yes", text, "the row of install.sql for both settings on is not '" + installed + " yes yes': " + text[:600])
                else:
                    self.assertNotEqual(code, 0, f"install.sql did not stop on a procedure with QUOTED_IDENTIFIER {quoted} and ANSI_NULLS {nulls}: " + text[:600])
                    self.assertIn("sp_CompareQueryVariants in master was made with QUOTED_IDENTIFIER or ANSI_NULLS off", text,
                                  f"install.sql gave another reason for QUOTED_IDENTIFIER {quoted} and ANSI_NULLS {nulls}: " + text[:600])
        finally:
            code, text = live_admin(use + HARNESS_RESTORE)
            self.assertEqual(code, 0, "the real restore failed: " + text[:600])
        self.assertEqual(live_read_hash(SETTINGS).upper(), installed, "the harness is not the one that was installed")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so the harness cannot be changed")
    def test_a_restore_of_the_harness_gives_back_the_denies_of_every_user(self):
        require_harness_options(self)
        self.restore_gives_back_the_denies_of_another_user(HARNESS_RESTORE)

    def restore_gives_back_the_denies_of_another_user(self, restore):
        """#233 item 3: a user that is not awl_agents gets DENY ALTER, CONTROL and TAKE OWNERSHIP on the harness, `restore` runs after the harness
        is saved, and the user must still hold all three. The user is made here and dropped at the end, and the real restore runs first, also
        when a check fails, so the harness is the installed one and keeps nothing of the case. Round 1 of #237: every row of sys.database_permissions
        for the harness is read before the user is made, and again after the real restore and the drop of the user, and the two sets must be the same,
        so a restore that leaves the harness with fewer rows fails here even when the check of the user's own rows passed."""
        use = USE_MASTER
        user = "awl_restore_probe"
        denies = ("ALTER", "CONTROL", "TAKE OWNERSHIP")
        installed = live_with_hash(SETTINGS)["harness_sha256"].upper()
        make = (use + f"IF USER_ID(N'{user}') IS NULL\nBEGIN\n    CREATE USER [{user}] WITHOUT LOGIN;\nEND;\n"
                + "".join(f"DENY {right} ON dbo.sp_CompareQueryVariants TO [{user}];\n" for right in denies) + "GO\n")
        read = (use + "SELECT\n    pr.name,\n    p.state_desc,\n    p.permission_name\nFROM sys.database_permissions AS p\nJOIN sys.database_principals AS pr\n"
                "  ON pr.principal_id = p.grantee_principal_id\nWHERE p.class = 1\nAND   p.major_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants')\n"
                f"AND   pr.name = N'{user}';\nGO\n")
        drop = use + f"IF USER_ID(N'{user}') IS NOT NULL\nBEGIN\n    DROP USER [{user}];\nEND;\nGO\n"
        # One column with a marker, so that a permission name with a space is one cell and the other lines of the output are not rows.
        # Each catalog column has COLLATE DATABASE_DEFAULT, so a copy whose collation differs from the catalog's does not stop with Msg 451 (field-2, round 2 on PR 237).
        read_all = (use + "SELECT\n    N'perm|' + pr.name COLLATE DATABASE_DEFAULT + N'|' + p.state_desc COLLATE DATABASE_DEFAULT + N'|' + p.permission_name COLLATE DATABASE_DEFAULT\nFROM sys.database_permissions AS p\nJOIN sys.database_principals AS pr\n"
                    "  ON pr.principal_id = p.grantee_principal_id\nWHERE p.class = 1\nAND   p.major_id = OBJECT_ID(N'dbo.sp_CompareQueryVariants');\nGO\n")

        def permissions_of_the_harness():
            code, text = live_admin(read_all)
            self.assertEqual(code, 0, text[:300])
            return sorted(re.findall(r"^\s*perm\|(.+?)\s*$", text, re.MULTILINE))

        before = permissions_of_the_harness()
        self.assertTrue(before, "the harness holds no permission before the case, so install.sql has not run for its users")
        try:
            code, text = live_admin(make)
            self.assertEqual(code, 0, "the user could not be made: " + text[:300])
            try:
                code, text = live_admin(use + HARNESS_SAVE)
                self.assertEqual(code, 0, text[:300])
                code, text = live_admin(use + restore)
                self.assertEqual(code, 0, "the restore failed: " + text[:600])
                code, text = live_admin(read)
                self.assertEqual(code, 0, text[:300])
                rows = re.sub(r"\s+", " ", text)
                for right in denies:
                    self.assertIn(f"{user} DENY {right}", rows, f"the restore did not give back DENY {right} to {user}: " + rows[:300])
            finally:
                code, text = live_admin(use + HARNESS_RESTORE)
                self.assertEqual(code, 0, "the real restore failed: " + text[:600])
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the user could not be dropped: " + text[:300])
            after = permissions_of_the_harness()
            self.assertEqual(after, before, f"the harness holds other permissions than before the case: {before} before, {after} after")
        self.assertEqual(live_read_hash(SETTINGS).upper(), installed, "the harness is not the one that was installed")

    def refuses_a_temporary_login(self, login, roles_sql, reasons, server_roles_sql="", in_the_copy=True, only_first=False):
        """A login is made for the case with the rights of server_roles_sql (at the server) and roles_sql (in the copy), and the step must refuse
        it with exactly these reasons. The user and the login are dropped at the end, also when the case fails. The password is made for the case,
        goes to a file in a temporary folder and to the admin script's environment, and is never printed."""
        admin = os.environ["FIX_TEST_ADMIN_SQLCMD"]
        prefix = [sys.executable, admin] if admin.endswith(".py") else [admin]
        password = "Wr1" + os.urandom(12).hex() + "Zz"
        database = SETTINGS["database"]
        create = (f"IF SUSER_ID(N'{login}') IS NULL\nBEGIN\n    CREATE LOGIN [{login}] WITH PASSWORD = N'$(login_password)', CHECK_POLICY = OFF;\nEND;\nGO\n"
                  + server_roles_sql)
        if in_the_copy:
            create += (f"USE [{database}];\nGO\nIF USER_ID(N'{login}') IS NULL\nBEGIN\n    CREATE USER [{login}] FOR LOGIN [{login}];\nEND;\n"
                       f"ALTER ROLE db_datareader ADD MEMBER [{login}];\n{roles_sql}DENY EXECUTE TO [{login}];\nGO\n"
                       f"USE [master];\nGO\nIF USER_ID(N'{login}') IS NULL\nBEGIN\n    CREATE USER [{login}] FOR LOGIN [{login}];\nEND;\n"
                       f"GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [{login}];\nGRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [{login}];\nGO\n")
        drop = (f"USE [{database}];\nGO\nIF USER_ID(N'{login}') IS NOT NULL\nBEGIN\n    DROP USER [{login}];\nEND;\nGO\n"
                f"USE master;\nGO\nIF USER_ID(N'{login}') IS NOT NULL\nBEGIN\n    DROP USER [{login}];\nEND;\nGO\n"
                f"IF SUSER_ID(N'{login}') IS NOT NULL\nBEGIN\n    DROP LOGIN [{login}];\nEND;\nGO\n")
        with tempfile.TemporaryDirectory() as folder:
            def admin_run(sql, name):
                path = os.path.join(folder, name)
                with open(path, "w", encoding="ascii") as f:
                    f.write(sql)
                done = subprocess.run(prefix + ["-b", "-i", path], env=dict(os.environ, login_password=password), capture_output=True)
                self.assertEqual(done.returncode, 0, (done.stdout[:300] + done.stderr[:300]).decode("utf-8", "replace").replace(password, "<password>"))
            password_file = os.path.join(folder, "login-password")
            with open(password_file, "w", encoding="utf-8", newline="") as f:
                f.write(password)
            try:
                admin_run(create, "create.sql")
                config = dict(live_with_hash(SETTINGS), login=login, password_file=password_file)
                out = live_run(SETTINGS, [
                    {"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
                    {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}], "live-" + login, config=config)
                self.assertEqual((out["status"], out["continue"]), ("precondition", False), out)
                wanted = [r.replace("<installed>", config["harness_sha256"].upper()) for r in reasons]
                if not only_first:
                    # The login of the case has no SELECT on the snapshot table of master, so it finds no snapshot for the copy (#391).
                    wanted.append(CATALOG_NO_SNAPSHOT)
                self.assertEqual(out["reasons"][:len(wanted)] if only_first else out["reasons"], wanted, out)
            finally:
                admin_run(drop, "drop.sql")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no login can be made")
    def test_a_login_in_db_datawriter_is_refused(self):
        self.refuses_a_temporary_login("fix_test_writer", "ALTER ROLE db_datawriter ADD MEMBER [fix_test_writer];\n", [
            "the login is a member of db_datawriter (IS_MEMBER gave 1)",
            "the login has database permissions that are not on the allow list: DELETE, INSERT, UPDATE",
            "the login has a right that can change data on 1 objects, for example [dbo].[Posts]",
            "the login has a right that can change data on 4 schemas"])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no login can be made")
    def test_a_login_in_db_ddladmin_is_refused(self):
        # Plant D8 (field-2): the check asks db_denydatawriter, not db_ddladmin. Only the offline cases caught it before (#63).
        self.refuses_a_temporary_login("fix_test_ddl", "ALTER ROLE db_ddladmin ADD MEMBER [fix_test_ddl];\n", DDLADMIN_REASONS)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no login can be made")
    def test_a_login_in_sysadmin_is_refused(self):
        # Plant D4 (field-2): the check asks serveradmin, not sysadmin. A sysadmin login is dbo in every database, so it needs no user.
        self.refuses_a_temporary_login("fix_test_sysadmin", "", SYSADMIN_FIRST_REASONS,
                                       server_roles_sql="ALTER SERVER ROLE sysadmin ADD MEMBER [fix_test_sysadmin];\nGO\n", in_the_copy=False, only_first=True)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no login can be made")
    def test_a_login_in_serveradmin_is_refused_and_is_not_called_a_sysadmin(self):
        # Plant D4 again, from the other side: a member of sysadmin is also a member of serveradmin, so the sysadmin case above cannot tell the
        # two role names apart. A member of serveradmin only can, because no reason may say sysadmin for it.
        self.refuses_a_temporary_login("fix_test_serveradmin", "", SERVERADMIN_REASONS,
                                       server_roles_sql="ALTER SERVER ROLE serveradmin ADD MEMBER [fix_test_serveradmin];\nGO\n")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no property can be made")
    def test_a_marker_on_a_table_and_none_on_the_database_is_refused(self):
        # Plant D5 (field-2): both marker checks count a property on any object, with no ep.class = 0. The database marker is taken off,
        # the same value is put on dbo.Posts, and both are put back at the end, also when the case fails.
        value = ("DECLARE @v nvarchar(300) = CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + DB_NAME();\n")
        on_the_table = ("    @name = N'agent_workflows_copy',\n    @value = @v,\n    @level0type = N'SCHEMA',\n    @level0name = N'dbo',\n"
                        "    @level1type = N'TABLE',\n    @level1name = N'Posts';\n")
        setup = (value + "EXECUTE sys.sp_dropextendedproperty\n    @name = N'agent_workflows_copy';\n"
                 "EXECUTE sys.sp_addextendedproperty\n" + on_the_table + "GO\n")
        teardown = (value
                    + "IF EXISTS\n(\n    SELECT\n        1/0\n    FROM sys.extended_properties AS ep\n    WHERE ep.class = 1\n"
                    "    AND   ep.major_id = OBJECT_ID(N'dbo.Posts')\n    AND   ep.minor_id = 0\n    AND   ep.name = N'agent_workflows_copy'\n)\nBEGIN\n"
                    "    EXECUTE sys.sp_dropextendedproperty\n        @name = N'agent_workflows_copy',\n        @level0type = N'SCHEMA',\n        @level0name = N'dbo',\n"
                    "        @level1type = N'TABLE',\n        @level1name = N'Posts';\nEND;\n"
                    "IF NOT EXISTS\n(\n    SELECT\n        1/0\n    FROM sys.extended_properties AS ep\n    WHERE ep.class = 0\n    AND   ep.name = N'agent_workflows_copy'\n)\nBEGIN\n"
                    "    EXECUTE sys.sp_addextendedproperty\n        @name = N'agent_workflows_copy',\n        @value = @v;\nEND;\nGO\n")
        self.refuses_before_any_variant("marker-on-table", setup, teardown, ["the database has no extended property agent_workflows_copy"])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_a_local_procedure_a_renamed_procedure_and_a_synonym_fail_for_fix_test_under_the_deny(self):
        self.install_sql_denies_a_local_name(INSTALL_SQL)

    def install_sql_denies_a_local_name(self, install_sql):
        """#384: the agents' user holds db_ddladmin, so it can make a procedure, rename one or make a synonym with the name that the step calls
        in the copy, where it is found before the procedure of master. Each of the three is made as the agents' login, EXECUTE is granted to fix_test on
        it (the worst case: any later grant), and the call of the step is made as fix_test with the check of the batch bypassed: it must fail with
        Msg 229 and run no fake, because of the database-level DENY EXECUTE that install.sql makes. The step itself must refuse first, with the reason
        of the check of the batch. The user fix_test is dropped in the copy before the install under test, so that only the user batch can make the DENY."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        name = fix_test.HARNESS_CALL
        as_agents = "EXECUTE AS LOGIN = N'awl_agents';\nGO\n"
        fake = "CREATE PROCEDURE dbo.awl_pre_evil\nAS\nSELECT\n    N'fake ran' AS fake;\nGO\n"
        shapes = (
            ("a local procedure", f"CREATE PROCEDURE {name}\nAS\nSELECT\n    N'fake ran' AS fake;\nGO\n", f"GRANT EXECUTE ON {name} TO [fix_test];\nGO\n"),
            ("a renamed procedure", fake + f"EXECUTE sys.sp_rename N'dbo.awl_pre_evil', N'sp_CompareQueryVariants', N'OBJECT';\nGO\n",
             f"GRANT EXECUTE ON {name} TO [fix_test];\nGO\n"),
            ("a synonym", fake + f"CREATE SYNONYM {name} FOR dbo.awl_pre_evil;\nGO\n",
             f"GRANT EXECUTE ON {name} TO [fix_test];\nGRANT EXECUTE ON dbo.awl_pre_evil TO [fix_test];\nGO\n"))
        drop = (use + f"IF OBJECT_ID(N'{name}', N'SN') IS NOT NULL\nBEGIN\n    DROP SYNONYM {name};\nEND;\n"
                f"IF OBJECT_ID(N'{name}', N'P') IS NOT NULL\nBEGIN\n    DROP PROCEDURE {name};\nEND;\n"
                "IF OBJECT_ID(N'dbo.awl_pre_evil', N'P') IS NOT NULL\nBEGIN\n    DROP PROCEDURE dbo.awl_pre_evil;\nEND;\nGO\n")
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        try:
            code, text = live_admin(use + "IF USER_ID(N'fix_test') IS NOT NULL\nBEGIN\n    DROP USER [fix_test];\nEND;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            code, text = live_admin(use + "REVOKE CREATE SYNONYM FROM [awl_agents];\nGO\n")
            self.assertEqual(code, 0, "the DENY of CREATE SYNONYM could not be lifted, so that the agents' login can make a synonym before it: " + text[:300])
            for label, make, grant in shapes:
                try:
                    code, text = live_admin(use + as_agents + make + "REVERT;\nGO\n")
                    self.assertEqual(code, 0, f"{label} could not be made as the agents' login: " + text[:300])
                    code, text = live_admin(use + grant)
                    self.assertEqual(code, 0, text[:300])
                    code, text = live_admin(use + "EXECUTE AS LOGIN = N'fix_test';\nGO\n" + f"EXECUTE {name};\nGO\n")
                    self.assertNotEqual(code, 0, f"{label}: fix_test ran it: " + text[:300])
                    self.assertIn("The EXECUTE permission was denied on the object 'sp_CompareQueryVariants'", text, label)
                    self.assertNotIn("fake ran", text, label)
                    out = live_run(SETTINGS, variants, "live-local-name")
                    self.assertEqual((out["status"], out["continue"], "variants" in out), ("precondition", False, False), label + ": " + str(out))
                    self.assertIn(f"the database has an object named {name}, which the call would find before the procedure of master", out["reasons"], label)
                finally:
                    code, text = live_admin(drop)
                    self.assertEqual(code, 0, "the teardown failed: " + text[:300])
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])
        again = live_run(SETTINGS, variants, "live-local-name-after")
        self.assertEqual((again["status"], again["reasons"]), ("ok", []), "a clean install does not give the right back: " + str(again))

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_refuses_a_copy_that_holds_an_object_of_that_name(self):
        self.install_sql_refuses_a_copy_with_an_object_of_the_name(INSTALL_SQL)

    def install_sql_refuses_a_copy_with_an_object_of_the_name(self, install_sql):
        """#384: a procedure or a synonym named dbo.sp_CompareQueryVariants that the agents' login made in the copy stops the install (error 50010) with
        the name of the object in the text, and the clean install runs again at the end, also when the case fails."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        name = fix_test.HARNESS_CALL
        shapes = (("a local procedure", f"CREATE PROCEDURE {name}\nAS\nSELECT\n    1 AS a;\nGO\n"),
                  ("a synonym", f"CREATE SYNONYM {name} FOR dbo.Posts;\nGO\n"))
        drop = (use + f"IF OBJECT_ID(N'{name}', N'SN') IS NOT NULL\nBEGIN\n    DROP SYNONYM {name};\nEND;\n"
                f"IF OBJECT_ID(N'{name}', N'P') IS NOT NULL\nBEGIN\n    DROP PROCEDURE {name};\nEND;\nGO\n")
        try:
            for label, make in shapes:
                try:
                    code, text = live_admin(use + "REVOKE CREATE SYNONYM FROM [awl_agents];\nGO\n")
                    self.assertEqual(code, 0, "the DENY of CREATE SYNONYM could not be lifted, so that the agents' login can make a synonym before it: " + text[:300])
                    code, text = live_admin(use + "EXECUTE AS LOGIN = N'awl_agents';\nGO\n" + make + "REVERT;\nGO\n")
                    self.assertEqual(code, 0, f"{label} could not be made: " + text[:300])
                    code, text = self.run_install_sql(install_sql)
                    self.assertNotEqual(code, 0, label + ": the install was not stopped: " + text[:600])
                    self.assertIn(f"{database} has an object named {name}, which the step would find before the procedure of master", text, label)
                finally:
                    code, text = live_admin(drop)
                    self.assertEqual(code, 0, "the teardown failed: " + text[:300])
        finally:
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no right can be made")
    def test_install_sql_denies_the_agents_logins_in_master_and_its_proof_fails_without_the_deny(self):
        self.install_sql_denies_the_agents_logins_in_master(INSTALL_SQL)

    def install_sql_denies_the_agents_logins_in_master(self, install_sql):
        """#384: the agents' login is made a member of db_owner of master and its DENY on the procedure is taken away, so it holds ALTER, CONTROL and
        TAKE OWNERSHIP (read as the login: 1, 1, 1). An install with the DENY statement cut out must stop in its proof (error 50011) and leave the
        rights as they were. The install under test gives the DENY back, which lowers the three rights on the procedure to 0 for a member of db_owner,
        and still stops in its proof (error 50011) because the login holds CONTROL on master itself (F3 of the second review: a DENY on the procedure does
        not reach it). The login and the state of the DENY are put back at the end by the clean install, which passes, also when the case fails."""
        database = SETTINGS["database"]
        master = USE_MASTER
        what = "N'master.dbo.sp_CompareQueryVariants', N'OBJECT'"
        read = (f"USE [{database}];\nGO\nEXECUTE AS LOGIN = N'awl_agents';\nGO\nSELECT\n    CONCAT(N'perms|', HAS_PERMS_BY_NAME({what}, N'ALTER'), N'|', "
                f"HAS_PERMS_BY_NAME({what}, N'CONTROL'), N'|', HAS_PERMS_BY_NAME({what}, N'TAKE OWNERSHIP'));\nGO\nREVERT;\nGO\n")

        def rights():
            code, text = live_admin(read)
            self.assertEqual(code, 0, text[:300])
            found = re.search(r"perms\|(\d)\|(\d)\|(\d)", text)
            self.assertIsNotNone(found, text[:300])
            return found.groups()

        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        deny = ("        @sql = N'DENY ALTER ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'\n"
                "             + N'DENY CONTROL ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'\n"
                "             + N'DENY TAKE OWNERSHIP ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';';\n")
        self.assertEqual(INSTALL_TEXT.count(deny), 1, "the DENY of the agents' logins is not in install.sql once")
        try:
            code, text = live_admin(master + "IF USER_ID(N'awl_agents') IS NULL\nBEGIN\n    CREATE USER [awl_agents] FOR LOGIN [awl_agents];\nEND;\n"
                                    "ALTER ROLE db_owner ADD MEMBER [awl_agents];\nREVOKE ALTER, CONTROL, TAKE OWNERSHIP ON dbo.sp_CompareQueryVariants FROM [awl_agents];\nGO\n")
            self.assertEqual(code, 0, text[:300])
            self.assertEqual(rights(), ("1", "1", "1"), "the login is not an owner of the procedure before the install")
            with tempfile.TemporaryDirectory() as folder:
                without = os.path.join(folder, "install.sql")
                with open(without, "w", encoding="utf-8", newline="") as f:
                    f.write(real.replace(deny, "        @sql = N'SELECT 1;';\n"))
                code, text = self.run_install_sql(without)
                self.assertNotEqual(code, 0, "an install with no DENY for the agents' logins was not stopped by its proof: " + text[:600])
                self.assertIn("holds a right that the DENY does not remove", text)
                # the proof of the snapshot table comes after it and finds the same login, so a proof that only prints must show in a later stop
                self.assertNotIn("holds a right on master.dbo.fix_test_copy_catalog", text)
            self.assertEqual(rights(), ("1", "1", "1"), "the failed proof changed the rights")
            code, text = self.run_install_sql(install_sql)
            self.assertNotEqual(code, 0, "the install passed with the login in db_owner of master: " + text[:600])
            self.assertIn("holds a right that the DENY does not remove", text)
            self.assertNotIn("holds a right on master.dbo.fix_test_copy_catalog", text)
            self.assertIn("CONTROL on master 1", text)
            self.assertEqual(rights(), ("0", "0", "0"), "the DENY of the install does not lower the rights on the procedure for a member of db_owner of master")
        finally:
            code, text = live_admin(master + "IF IS_ROLEMEMBER(N'db_owner', N'awl_agents') = 1\nBEGIN\n    ALTER ROLE db_owner DROP MEMBER [awl_agents];\nEND;\nGO\n")
            self.assertEqual(code, 0, "the login could not be taken out of db_owner: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])
        self.assertEqual(rights(), ("0", "0", "0"))

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_denies_create_synonym_to_the_agents_login(self):
        self.install_sql_denies_create_synonym(INSTALL_SQL)

    def install_sql_denies_create_synonym(self, install_sql):
        """#384 round 3, F8: the checks of the step's batch run once, before the harness, so a synonym that the agents' login makes while the harness
        runs would read the #cqv_ tables of the session and let a wrong variant match. After the install, the agents' login gets Msg 262 for
        CREATE SYNONYM for a temp table of the harness, in dbo and in a schema of its own, whether or not it tries to REVOKE the DENY (a REVOKE of a
        permission to oneself is refused), and no synonym is left in the copy. No race: the DENY is read from its effect, in each place. The install
        under test makes the DENY, after the DENY of an earlier install is lifted, so a planted install with no DENY stops in its own proof (error 50011)
        before the first check of this case."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        as_agents = "EXECUTE AS LOGIN = N'awl_agents';\nGO\n"
        target = "tempdb.dbo.#cqv_original_results"
        drop = (use + "IF OBJECT_ID(N'dbo.awl_late_scores', N'SN') IS NOT NULL\nBEGIN\n    DROP SYNONYM dbo.awl_late_scores;\nEND;\n"
                "IF OBJECT_ID(N'awl_own.s1', N'SN') IS NOT NULL\nBEGIN\n    DROP SYNONYM awl_own.s1;\nEND;\n"
                "IF SCHEMA_ID(N'awl_own') IS NOT NULL\nBEGIN\n    DROP SCHEMA awl_own;\nEND;\nGO\n")
        count = use + "SELECT\n    CONCAT(N'synonyms|', COUNT_BIG(*))\nFROM sys.synonyms;\nGO\n"
        has = use + as_agents + "SELECT\n    CONCAT(N'has|', HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SYNONYM'));\nGO\nREVERT;\nGO\n"

        def refused(label):
            for where, name in (("dbo", "dbo.awl_late_scores"), ("a schema of its own", "awl_own.s1")):
                code, text = live_admin(use + as_agents + f"CREATE SYNONYM {name} FOR {target};\nGO\nREVERT;\nGO\n")
                self.assertNotEqual(code, 0, f"{label}: the agents' login made a synonym in {where}: " + text[:300])
                self.assertIn("Msg 262", text, f"{label}, {where}")
                self.assertIn(f"CREATE SYNONYM permission denied in database '{database}'", text, f"{label}, {where}")

        try:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + "REVOKE CREATE SYNONYM FROM [awl_agents];\nGO\n")
            self.assertEqual(code, 0, "the DENY of an earlier install could not be lifted: " + text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            code, text = live_admin(use + "CREATE SCHEMA awl_own AUTHORIZATION awl_agents;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            refused("after the install")
            code, text = live_admin(has)
            self.assertEqual(code, 0, text[:300])
            self.assertIn("has|0", text)
            live_admin(use + as_agents + "REVOKE CREATE SYNONYM FROM [awl_agents];\nGO\nREVERT;\nGO\n")
            refused("after the REVOKE of the agents' login")
            code, text = live_admin(has)
            self.assertEqual(code, 0, text[:300])
            self.assertIn("has|0", text, "the REVOKE of the agents' login lifted the DENY")
            code, text = live_admin(count)
            self.assertEqual(code, 0, text[:300])
            self.assertIn("synonyms|0", text, "a synonym was made")
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_the_agents_login_cannot_take_the_ownership_of_a_schema_or_a_table_of_dbo(self):
        """#391 round 2: without CREATE SCHEMA the agents' login could still own a schema or a table if it could take one that the admin made. ALTER AUTHORIZATION
        needs TAKE OWNERSHIP, which db_ddladmin does not hold, so it fails for a schema owned by dbo and for a table of dbo (Msg 15151, as field-2 measured)."""
        use = f"USE [{SETTINGS['database']}];\nGO\n"
        as_agents = "EXECUTE AS LOGIN = N'awl_agents';\nGO\n"
        drop = use + "DROP TABLE IF EXISTS dbo.awl_own_t3;\nIF SCHEMA_ID(N'awl_own3') IS NOT NULL\nBEGIN\n    DROP SCHEMA awl_own3;\nEND;\nGO\n"
        try:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + "CREATE SCHEMA awl_own3;\nGO\nCREATE TABLE dbo.awl_own_t3 (a integer NOT NULL);\nGO\n")
            self.assertEqual(code, 0, text[:300])
            for label, change in (("a schema owned by dbo", "ALTER AUTHORIZATION ON SCHEMA::awl_own3 TO awl_agents;"),
                                  ("a table of dbo", "ALTER AUTHORIZATION ON OBJECT::dbo.awl_own_t3 TO awl_agents;")):
                with self.subTest(taken=label):
                    code, text = live_admin(use + as_agents + change + "\nGO\n")
                    self.assertNotEqual(code, 0, f"the agents' login took {label}: " + text[:300])
                    self.assertIn("Msg 15151", text)
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_denies_create_schema_and_ddl_triggers_to_the_agents_login(self):
        self.install_sql_denies_create_schema_and_ddl_triggers(INSTALL_SQL)

    def install_sql_denies_create_schema_and_ddl_triggers(self, install_sql):
        """#391 round 2 (field-2, High 1): with CREATE SCHEMA the agents' login makes a schema that it owns, a table in it, moves the storage of dbo.Posts
        into it with ALTER TABLE ... SWITCH, changes rows there with the owner's rights and moves the storage back, with the hobt_id and the row count of
        dbo.Posts as before. After the install the same text stops at CREATE SCHEMA (Msg 15247), and the admin reads the same count of rows with
        Score <= 0 before and after. The agents' login also fails to make a database DDL trigger. The DENY of an earlier install is lifted first, so
        that a planted install with no DENY leaves the right in place: the text then stops at its first SWITCH, with error 50014 of the trigger of the install
        and not with Msg 15247 (the scores are put back in the teardown, which also drops the twin)."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        as_agents = "EXECUTE AS LOGIN = N'awl_agents';\nGO\n"
        low = use + "SET NOCOUNT ON;\nSELECT CONCAT(N'low|', COUNT_BIG(*)) FROM dbo.Posts AS p WHERE p.Score <= 0;\nGO\n"
        trigger = use + "SET NOCOUNT ON;\nSELECT CONCAT(N'triggers|', COUNT_BIG(*)) FROM sys.triggers AS tr WHERE tr.parent_class = 0 AND tr.name = N'awl_f2_trg';\nGO\n"
        trip = (use + as_agents + "CREATE SCHEMA f2own AUTHORIZATION awl_agents;\nGO\n"
                "SELECT TOP (0) p.* INTO f2own.posts_out FROM dbo.Posts AS p;\n"
                "ALTER TABLE f2own.posts_out ADD CONSTRAINT PK_f2own_posts_out PRIMARY KEY CLUSTERED (Id);\n"
                "ALTER TABLE dbo.Posts SWITCH TO f2own.posts_out;\n"
                "UPDATE po SET po.Score = ISNULL(ABS(po.Score) + 1, 0) FROM f2own.posts_out AS po;\n"
                "ALTER TABLE f2own.posts_out SWITCH TO dbo.Posts;\n"
                "DROP TABLE f2own.posts_out;\nGO\nDROP SCHEMA f2own;\nGO\n")
        teardown = (use + "DROP TRIGGER IF EXISTS awl_f2_trg ON DATABASE;\nGO\n"
                    "IF OBJECT_ID(N'f2own.posts_out', N'U') IS NOT NULL\nBEGIN\n    DROP TABLE f2own.posts_out;\nEND;\n"
                    "IF SCHEMA_ID(N'f2own') IS NOT NULL\nBEGIN\n    DROP SCHEMA f2own;\nEND;\n"
                    "IF OBJECT_ID(N'dbo.awl_f2_save', N'U') IS NOT NULL\nBEGIN\n"
                    "    UPDATE p SET p.Score = sv.Score FROM dbo.Posts AS p JOIN dbo.awl_f2_save AS sv ON sv.Id = p.Id;\n    DROP TABLE dbo.awl_f2_save;\nEND;\nGO\n")
        try:
            code, text = live_admin(teardown)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + "SELECT p.Id, p.Score INTO dbo.awl_f2_save FROM dbo.Posts AS p;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + "REVOKE CREATE SCHEMA FROM [awl_agents];\nREVOKE ALTER ANY DATABASE DDL TRIGGER FROM [awl_agents];\nGO\n")
            self.assertEqual(code, 0, "the DENY of an earlier install could not be lifted: " + text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            code, before = live_admin(low)
            self.assertEqual(code, 0, before[:300])
            code, text = live_admin(trip)
            self.assertNotEqual(code, 0, "the round trip of the agents' login ran: " + text[:300])
            self.assertIn("Msg 15247", text, "the round trip did not stop at CREATE SCHEMA: " + text[:300])
            code, after = live_admin(low)
            self.assertEqual(code, 0, after[:300])
            self.assertEqual(re.search(r"low\|(\d+)", before).group(1), re.search(r"low\|(\d+)", after).group(1), "the rows of dbo.Posts changed")
            code, text = live_admin(use + as_agents + "CREATE TRIGGER awl_f2_trg ON DATABASE FOR DROP_SYNONYM AS RETURN;\nGO\n")
            self.assertNotEqual(code, 0, "the agents' login made a database DDL trigger: " + text[:300])
            self.assertIn("Msg 2104", text)
            code, text = live_admin(trigger)
            self.assertIn("triggers|0", text, "a database DDL trigger was made")
        finally:
            code, text = live_admin(teardown)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_refuses_every_switch_so_that_a_twin_of_dbo_cannot_be_rewritten_and_switched_back(self):
        self.install_sql_refuses_every_switch(INSTALL_SQL)

    def install_sql_refuses_every_switch(self, install_sql):
        """#391 round 2 (the twin in dbo): the agents' login makes an empty twin of a table of the snapshot in dbo (SELECT INTO and a key), moves the storage
        of the table into it with ALTER TABLE ... SWITCH, rewrites the column b there with DDL alone (ADD b2 with a default, DROP the default, DROP COLUMN b,
        sp_rename b2 to b), moves the storage back and drops the twin: the sum of b changes with no write of a row, and the object_id, create_date, hobt_id
        and row count read as before. After the install the same text stops at its first SWITCH with error 50014 of the trigger fix_test_no_switch (so the
        SWITCH fires ALTER_TABLE), the admin reads the same count and sum of b before and after, and the step passes before and after. The trigger of an
        earlier install is dropped first, so that a planted install that makes none (or one that never fires) leaves the twin open and the text runs."""
        database = SETTINGS["database"]
        use = f"USE [{database}];\nGO\n"
        values = use + "SET NOCOUNT ON;\nSELECT CONCAT(N'vals|', COUNT_BIG(*), N'|', SUM(CONVERT(bigint, x.b))) FROM dbo.awl_tw_k AS x;\nGO\n"
        probe = (use + "EXECUTE AS LOGIN = N'awl_agents';\nGO\n"
                 "SELECT TOP (0) a = x.a, b = x.b INTO dbo.awl_tw_out FROM dbo.awl_tw_k AS x;\nALTER TABLE dbo.awl_tw_out ADD CONSTRAINT awl_tw_outpk PRIMARY KEY (a);\n"
                 "ALTER TABLE dbo.awl_tw_k SWITCH TO dbo.awl_tw_out;\nGO\n"
                 "ALTER TABLE dbo.awl_tw_out ADD b2 integer NOT NULL CONSTRAINT awl_tw_df DEFAULT (99);\nALTER TABLE dbo.awl_tw_out DROP CONSTRAINT awl_tw_df;\n"
                 "ALTER TABLE dbo.awl_tw_out DROP COLUMN b;\nEXECUTE sys.sp_rename N'dbo.awl_tw_out.b2', N'b', N'COLUMN';\nGO\n"
                 "ALTER TABLE dbo.awl_tw_out SWITCH TO dbo.awl_tw_k;\nGO\nDROP TABLE dbo.awl_tw_out;\nGO\nREVERT;\nGO\n")
        drop = (use + "IF OBJECT_ID(N'dbo.awl_tw_out', N'U') IS NOT NULL\nBEGIN\n    DROP TABLE dbo.awl_tw_out;\nEND;\nDROP TABLE IF EXISTS dbo.awl_tw_k;\nGO\n")
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same rows", "variant_sql": TOP50}]

        def passes(label):
            out = live_run(SETTINGS, variants, "live-switch-" + label)
            self.assertEqual((out["status"], out["matching"], out["reasons"]), ("ok", [2], []), f"{label}: {out}")

        def read_values():
            code, text = live_admin(values)
            self.assertEqual(code, 0, text[:300])
            found = re.search(r"vals\|(\d+)\|(-?\d+)", text)
            self.assertTrue(found, "the values of dbo.awl_tw_k were not read: " + text[:300])
            return found.groups()

        LEGACY_RETAKE[0] = False
        try:
            code, text = live_admin(drop + use + "DROP TRIGGER IF EXISTS fix_test_no_switch ON DATABASE;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            code, text = live_admin(use + "CREATE TABLE dbo.awl_tw_k (a integer NOT NULL CONSTRAINT awl_tw_kpk PRIMARY KEY, b integer NOT NULL);\n"
                                    "INSERT dbo.awl_tw_k (a, b) VALUES (1, 1), (2, 2), (3, 3);\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + retake_as_fix_test())
            self.assertEqual(code, 0, text[:300])
            passes("before")
            before = read_values()
            code, text = live_admin(probe)
            after = read_values()
            self.assertNotEqual(code, 0, f"the twin of dbo.awl_tw_k was rewritten and switched back (the sum of b was {before[1]}, it is {after[1]}): " + text[:300])
            self.assertIn("Msg 50014", text, "the first SWITCH of the agents' login was not refused by the trigger of the install: " + text[:300])
            self.assertEqual(after, before, "the rows or the values of dbo.awl_tw_k changed")
            code, text = live_admin(drop.replace("DROP TABLE IF EXISTS dbo.awl_tw_k;\n", ""))
            self.assertEqual(code, 0, "the twin that the agents made before the stop was not dropped: " + text[:300])
            passes("after")
        finally:
            LEGACY_RETAKE[0] = True
            live_admin(drop)
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_stops_when_the_agents_user_or_a_role_of_it_owns_a_schema_or_an_object(self):
        self.install_sql_proof_stops_for_an_owned_schema_and_object(INSTALL_SQL)

    def install_sql_proof_stops_for_an_owned_schema_and_object(self, install_sql):
        """#391 round 2: a DENY of CREATE SCHEMA does not take a schema that was made before it. The install stops with error 50013 and names the
        schema when the agents' user owns one, when a role that it is a member of (not a fixed role) owns one, and the table when the agents' user owns
        a table. The clean install passes after each is dropped."""
        use = f"USE [{SETTINGS['database']}];\nGO\n"
        drop = (use + "DROP TABLE IF EXISTS dbo.awl_own_t;\nIF SCHEMA_ID(N'awl_own1') IS NOT NULL\nBEGIN\n    DROP SCHEMA awl_own1;\nEND;\n"
                "IF SCHEMA_ID(N'awl_own2') IS NOT NULL\nBEGIN\n    DROP SCHEMA awl_own2;\nEND;\n"
                "IF DATABASE_PRINCIPAL_ID(N'awl_role_o') IS NOT NULL\nBEGIN\n    ALTER ROLE awl_role_o DROP MEMBER [awl_agents];\n    DROP ROLE awl_role_o;\nEND;\nGO\n")
        shapes = (("a schema of the agents' user", "CREATE SCHEMA awl_own1 AUTHORIZATION awl_agents;\nGO\n", "awl_own1 (owner awl_agents)"),
                  ("a schema of a role that the agents' user is a member of",
                   "CREATE ROLE awl_role_o;\nGO\nALTER ROLE awl_role_o ADD MEMBER awl_agents;\nGO\nCREATE SCHEMA awl_own2 AUTHORIZATION awl_role_o;\nGO\n", "awl_own2 (owner awl_role_o)"),
                  ("a table that the agents' user owns", "CREATE TABLE dbo.awl_own_t (a integer NOT NULL);\nGO\nALTER AUTHORIZATION ON OBJECT::dbo.awl_own_t TO awl_agents;\nGO\n",
                   "dbo.awl_own_t (owner awl_agents)"))
        try:
            for label, make, found in shapes:
                with self.subTest(owned=label):
                    code, text = live_admin(drop)
                    self.assertEqual(code, 0, text[:300])
                    code, text = live_admin(use + make)
                    self.assertEqual(code, 0, text[:300])
                    code, text = self.run_install_sql(install_sql)
                    self.assertNotEqual(code, 0, f"the install passed with {label}: " + text[:600])
                    self.assertIn(found, text)
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no DENY can be made")
    def test_install_sql_stops_for_a_deny_that_the_step_refuses(self):
        self.install_sql_stops_for_another_deny(INSTALL_SQL)

    def install_sql_stops_for_another_deny(self, install_sql):
        """A DENY that no_other_deny refuses stops the install with error 50019, which names it: one on a table to fix_test, one on a schema to public, one
        in the database to a role that holds a role of fix_test, one on a user to fix_test (#419, with a % in its name, #423), one on a role and one on an application role (#423),
        and one to public in the twin only. The message writes each as REVOKE takes it. The step then has no EXECUTE on the harness.
        The clean install passes after each is revoked."""
        copy, twin = SETTINGS["database"], twin_name()
        roles = ("CREATE ROLE awl_deny_in;\nCREATE ROLE awl_deny_out;\nALTER ROLE awl_deny_in ADD MEMBER [fix_test];\nALTER ROLE awl_deny_out ADD MEMBER awl_deny_in;\n")
        no_roles = ("ALTER ROLE awl_deny_out DROP MEMBER awl_deny_in;\nALTER ROLE awl_deny_in DROP MEMBER [fix_test];\nDROP ROLE awl_deny_out;\nDROP ROLE awl_deny_in;\n")
        shapes = ((copy, "", "ALTER ON OBJECT::[dbo].[Posts]", "[fix_test]", ""),
                  (copy, "", "VIEW DEFINITION ON SCHEMA::[dbo]", "[public]", ""),
                  (copy, roles, "CREATE TABLE", "[awl_deny_out]", no_roles),
                  (copy, "CREATE USER [awl_deny%user] WITHOUT LOGIN;\n", "IMPERSONATE ON USER::[awl_deny%user]", "[fix_test]", "DROP USER [awl_deny%user];\n"),
                  (copy, "CREATE ROLE awl_deny_role;\n", "ALTER ON ROLE::[awl_deny_role]", "[fix_test]", "DROP ROLE awl_deny_role;\n"),
                  (copy, f"CREATE APPLICATION ROLE awl_deny_app WITH PASSWORD = N'{os.urandom(16).hex()}-Aa!';\n", "ALTER ON APPLICATION ROLE::[awl_deny_app]", "[fix_test]",
                   "DROP APPLICATION ROLE awl_deny_app;\n"),
                  (twin, "", "ALTER ON OBJECT::[dbo].[Posts]", "[public]", ""))
        for database, make, right, grantee, drop in shapes:
            with self.subTest(database=database, right=right, grantee=grantee):
                use = f"USE [{database}];\nGO\n"
                try:
                    code, text = live_admin(use + make + f"DENY {right} TO {grantee};\nGO\n")
                    self.assertEqual(code, 0, text[:300])
                    code, text = self.run_install_sql(install_sql)
                    self.assertNotEqual(code, 0, "the install passed with a DENY that the step refuses: " + text[:600])
                    self.assertIn("Msg 50019", text, "the install did not stop with error 50019: " + text[:600])
                    self.assertIn(f"DENY {right} TO {grantee}. Each one has to be revoked in {database}.", text)
                    code, text = live_admin("USE [master];\nGO\nEXECUTE AS LOGIN = N'fix_test';\nSELECT CONCAT(N'held|', HAS_PERMS_BY_NAME(N'dbo.sp_CompareQueryVariants', N'OBJECT', N'EXECUTE'));\nREVERT;\nGO\n")
                    self.assertIn("held|0", text, "fix_test holds EXECUTE on the harness after a refused install: " + text[:300])
                finally:
                    code, text = live_admin(use + f"REVOKE {right} FROM {grantee};\n" + drop + "GO\n")
                    self.assertEqual(code, 0, "the teardown failed: " + text[:300])
                    code, text = self.run_install_sql()
                    self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_stops_for_a_database_ddl_trigger_that_is_in_the_copy_before_it_runs(self):
        self.install_sql_stops_for_a_stray_trigger(INSTALL_SQL)

    def install_sql_stops_for_a_stray_trigger(self, install_sql):
        """#391 round 2 (the owner's High at 06b2ab1d): a database DDL trigger that is in the copy before install.sql runs fires on the install's own DENY, GRANT
        and CREATE TRIGGER as the admin. The admin makes one FOR DDL_DATABASE_LEVEL_EVENTS (standing in for the agents before the deny) that writes
        SUSER_SNAME() and the event data to a log table that the admin made. The install stops with error 50015 naming the trigger, and the log table is still
        empty, which proves that the stop came before any statement of the install fired it. A disabled trigger stops it too. The trigger and the table are
        dropped, and the clean install passes. fix_test holds EXECUTE on the harness after a clean install, not after the stopped rerun, and again after the next clean install (#427)."""
        use = f"USE [{SETTINGS['database']}];\nGO\n"
        count = use + "SET NOCOUNT ON;\nSELECT CONCAT(N'log|', COUNT_BIG(*)) FROM dbo.awl_stray_log AS l;\nGO\n"
        drop = use + "DROP TRIGGER IF EXISTS awl_stray_trg ON DATABASE;\nGO\nDROP TABLE IF EXISTS dbo.awl_stray_log;\nGO\n"
        make = (use + "CREATE TABLE dbo.awl_stray_log (login_name sysname NULL, event_data nvarchar(max) NULL);\nGO\n"
                "CREATE TRIGGER awl_stray_trg ON DATABASE FOR DDL_DATABASE_LEVEL_EVENTS AS\nBEGIN\n"
                "    INSERT dbo.awl_stray_log (login_name, event_data) VALUES (SUSER_SNAME(), LEFT(CONVERT(nvarchar(max), EVENTDATA()), 4000));\nEND;\nGO\n")
        held = ("USE [master];\nGO\nEXECUTE AS LOGIN = N'fix_test';\nSELECT CONCAT(N'held|', HAS_PERMS_BY_NAME(N'dbo.sp_CompareQueryVariants', N'OBJECT', N'EXECUTE'));\nREVERT;\nGO\n")
        try:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the first clean install failed: " + text[:600])
            code, text = live_admin(held)
            self.assertIn("held|1", text, "fix_test does not hold EXECUTE on the harness after a clean install: " + text[:300])
            code, text = live_admin(make)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(count)
            self.assertIn("log|0", text, "the log table was not empty before the install: " + text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertNotEqual(code, 0, "the install passed with a database DDL trigger in the copy: " + text[:600])
            self.assertIn("Msg 50015", text, "the install did not stop with error 50015: " + text[:600])
            self.assertIn("awl_stray_trg (enabled)", text)
            code, text = live_admin(held)
            self.assertIn("held|0", text, "fix_test holds EXECUTE on the harness after the stopped rerun: " + text[:300])
            code, text = live_admin(count)
            self.assertIn("log|0", text, "the stray trigger fired on a statement of the install, so the stop came after it: " + text[:300])
            code, text = live_admin(use + "DISABLE TRIGGER awl_stray_trg ON DATABASE;\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertNotEqual(code, 0, "the install passed with a disabled database DDL trigger in the copy: " + text[:600])
            self.assertIn("Msg 50015", text, "the install did not stop with error 50015 for the disabled trigger: " + text[:600])
            self.assertIn("awl_stray_trg (disabled)", text)
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])
        code, text = live_admin(held)
        self.assertIn("held|1", text, "the next clean install does not give EXECUTE on the harness back: " + text[:300])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_install_sql_stops_for_the_trigger_name_with_other_text_and_a_rerun_over_its_own_passes(self):
        self.install_sql_stops_for_other_text_under_the_name(INSTALL_SQL)

    def install_sql_stops_for_other_text_under_the_name(self, install_sql):
        """#391 round 2 (the owner's High at 06b2ab1d): a trigger can be made under the name fix_test_no_switch before the first install, so the proof compares
        the hash of the definition. A rerun over the trigger that the install made passes twice (the copy holds the trigger of an earlier install, and then
        the one of this run). A trigger of that name whose body tests for switchx stops the install with error 50015. It is dropped, and the clean install,
        with the snapshot taken again, passes."""
        use = f"USE [{SETTINGS['database']}];\nGO\n"
        drop = use + "DROP TRIGGER IF EXISTS fix_test_no_switch ON DATABASE;\nGO\n"
        found = re.search(r"@no_switch nvarchar\(max\) = N'((?:[^']|'')*)'", INSTALL_TEXT)
        self.assertTrue(found, "the text of the trigger is not in install.sql")
        text_of_trigger = found.group(1).replace("''", "'")
        self.assertEqual(text_of_trigger.count("N'switch'"), 1)
        other = text_of_trigger.replace("N'switch'", "N'switchx'")
        try:
            for label in ("over the trigger of an earlier install", "a second time"):
                code, text = self.run_install_sql(install_sql)
                self.assertEqual(code, 0, f"the install {label} failed: " + text[:600])
            code, text = live_admin(drop)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + other + "\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertNotEqual(code, 0, "the install passed over a trigger named fix_test_no_switch with other text: " + text[:600])
            self.assertIn("Msg 50015", text, "the install did not stop with error 50015: " + text[:600])
            self.assertIn("fix_test_no_switch (enabled)", text)
        finally:
            code, text = live_admin(drop)
            self.assertEqual(code, 0, "the teardown failed: " + text[:300])
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no right can be made")
    def test_install_sql_stops_when_the_agents_login_holds_create_synonym_in_the_copy(self):
        self.install_sql_proof_stops_for_create_synonym(INSTALL_SQL)

    def install_sql_proof_stops_for_create_synonym(self, install_sql):
        """#384 round 3, F8: the agents' login is a member of sysadmin, which passes every DENY (a member of db_owner of the copy does not: the DENY
        to its user lowers CREATE SYNONYM to 0, measured). The proof reads CREATE SYNONYM in the copy as that login and the install stops with
        error 50011, with the value in the text ("in <copy>: CREATE SYNONYM 1"). The master values of a sysadmin are 1 too, so the case holds the
        value of the copy and the proof's own text; a proof that reads no CREATE SYNONYM says 0 there. The login leaves sysadmin at the end and the
        clean install passes, also when the case fails."""
        database = SETTINGS["database"]
        try:
            code, text = live_admin(USE_MASTER + "ALTER SERVER ROLE sysadmin ADD MEMBER [awl_agents];\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertNotEqual(code, 0, "the install passed with the agents' login in sysadmin: " + text[:600])
            self.assertIn("holds a right that the DENY does not remove", text)
            self.assertIn(f"in {database}: CREATE SYNONYM 1, CREATE SCHEMA 1, ALTER ANY DATABASE DDL TRIGGER 1)", text)
        finally:
            code, text = live_admin(USE_MASTER + "IF IS_SRVROLEMEMBER(N'sysadmin', N'awl_agents') = 1\nBEGIN\n    ALTER SERVER ROLE sysadmin DROP MEMBER [awl_agents];\nEND;\nGO\n")
            self.assertEqual(code, 0, "the login could not be taken out of sysadmin: " + text[:300])
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    def test_types_differ_is_reported_and_never_matched(self):
        out = live_run(SETTINGS, [
            {"variant_id": 1, "variant_name": "original", "variant_sql": "SELECT TOP (5) CONVERT(integer, p.Id) AS c2 FROM dbo.Posts AS p ORDER BY p.Id;"},
            {"variant_id": 2, "variant_name": "bigint", "variant_sql": "SELECT TOP (5) CONVERT(bigint, p.Id) AS c2 FROM dbo.Posts AS p ORDER BY p.Id;"},
            {"variant_id": 3, "variant_name": "same", "variant_sql": "SELECT TOP (5) p.Id AS c2 FROM dbo.Posts AS p ORDER BY p.Id;"}], "live-types-differ")
        self.assertEqual((out["status"], out["continue"], out["matching"]), ("ok", True, [3]), out)
        self.assertEqual([(v["results_match"], v["types_match"]) for v in out["variants"]], [("original", "original"), ("types differ", "NO"), ("yes", "yes")])
        self.assertTrue(any("results_match types differ" in r and "so it is not counted as matching" in r for r in out["reasons"]), out["reasons"])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no right can be made")
    def test_fix_test_with_only_execute_and_view_definition_in_master_passes_and_an_extra_right_is_refused(self):
        variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50}, {"variant_id": 2, "variant_name": "same", "variant_sql": TOP50}]
        code, text = live_admin(USE_MASTER + "SELECT\n    CONCAT(N'grant|', p.permission_name, N'|', p.state_desc)\nFROM sys.database_permissions AS p\n"
                                "JOIN sys.database_principals AS u\n  ON u.principal_id = p.grantee_principal_id\nWHERE u.name = N'fix_test'\nAND   p.state_desc IN (N'GRANT', N'GRANT_WITH_GRANT_OPTION');\nGO\n")
        self.assertEqual(code, 0, text[:300])
        self.assertEqual(sorted(re.findall(r"grant\|([A-Z ]+)\|", text)), ["CONNECT", "EXECUTE", "SELECT", "VIEW DEFINITION"], "fix_test holds other grants in master: " + text[:300])
        first = live_run(SETTINGS, variants, "live-master-rights-first")
        self.assertEqual((first["status"], first["reasons"], first["matching"]), ("ok", [], [2]), first)
        extras = (("a member of db_datawriter of master", "ALTER ROLE db_datawriter ADD MEMBER [fix_test];\n", "ALTER ROLE db_datawriter DROP MEMBER [fix_test];\n", 3),
                  ("ALTER on the procedure", "GRANT ALTER ON dbo.sp_CompareQueryVariants TO [fix_test];\n", "REVOKE ALTER ON dbo.sp_CompareQueryVariants FROM [fix_test];\n", 1))
        for label, give, take, count in extras:
            try:
                code, text = live_admin(USE_MASTER + give + "GO\n")
                self.assertEqual(code, 0, label + ": " + text[:300])
                out = live_run(SETTINGS, variants, "live-master-rights")
                self.assertEqual((out["status"], out["continue"], "variants" in out), ("precondition", False, False), label + ": " + str(out))
                self.assertEqual(out["reasons"], [f"the login holds {count} rights in master that change something (ALTER, CONTROL or TAKE OWNERSHIP on "
                                                  f"{fix_test.HARNESS}, or ALTER, INSERT, UPDATE, DELETE or CONTROL on master)"], label)
            finally:
                code, text = live_admin(USE_MASTER + take + "GO\n")
                self.assertEqual(code, 0, "the revoke failed: " + text[:300])
            again = live_run(SETTINGS, variants, "live-master-rights-after")
            self.assertEqual((again["status"], again["reasons"]), ("ok", []), label + ": " + str(again))
    # #391 part 1: the snapshot of the catalog of the copy, master.dbo.fix_test_copy_catalog. Each case drops the table first, so that an install that
    # no longer makes it, grants it or fills it shows, and puts the real install back when it ends (a clean install, which takes the snapshot again).
    def snapshot_install_from_scratch(self, install_sql):
        code, text = live_admin(USE_MASTER + "DROP TABLE IF EXISTS dbo.fix_test_copy_catalog;\nGO\n")
        self.assertEqual(code, 0, text[:300])
        return self.run_install_sql(install_sql)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_the_snapshot_table_exists_after_the_install_and_only_fix_test_can_read_it(self):
        self.install_sql_makes_the_snapshot_table(INSTALL_SQL)

    def install_sql_makes_the_snapshot_table(self, install_sql):
        """#391: after the install the table is in master, fix_test's user can SELECT it, and the agents' login has no SELECT, INSERT, UPDATE, DELETE, ALTER
        or CONTROL on it (HAS_PERMS_BY_NAME as that login)."""
        what = "N'master.dbo.fix_test_copy_catalog', N'OBJECT'"
        read = (USE_MASTER + f"SELECT\n    CONCAT(N'tab|', ISNULL(OBJECT_ID(N'master.dbo.fix_test_copy_catalog', N'U'), 0));\nGO\n"
                f"EXECUTE AS USER = N'fix_test';\nGO\nSELECT\n    CONCAT(N'fix|', ISNULL(HAS_PERMS_BY_NAME({what}, N'SELECT'), -1));\nGO\nREVERT;\nGO\n"
                f"EXECUTE AS LOGIN = N'awl_agents';\nGO\nSELECT\n    CONCAT(N'agents|', ISNULL(HAS_PERMS_BY_NAME({what}, N'SELECT'), -1), N'|', "
                f"ISNULL(HAS_PERMS_BY_NAME({what}, N'INSERT'), -1), N'|', ISNULL(HAS_PERMS_BY_NAME({what}, N'UPDATE'), -1), N'|', "
                f"ISNULL(HAS_PERMS_BY_NAME({what}, N'DELETE'), -1), N'|', ISNULL(HAS_PERMS_BY_NAME({what}, N'ALTER'), -1), N'|', "
                f"ISNULL(HAS_PERMS_BY_NAME({what}, N'CONTROL'), -1));\nGO\nREVERT;\nGO\n")
        try:
            code, text = self.snapshot_install_from_scratch(install_sql)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            code, text = live_admin(read)
            self.assertEqual(code, 0, text[:300])
            found = re.search(r"tab\|(\d+)", text)
            self.assertTrue(found and found.group(1) != "0", "the table is not in master after the install: " + text[:300])
            self.assertIn("fix|1", text, "fix_test cannot SELECT the table")
            agents = re.search(r"agents\|(-?\d)\|(-?\d)\|(-?\d)\|(-?\d)\|(-?\d)\|(-?\d)", text)
            self.assertIsNotNone(agents, text[:300])
            self.assertEqual(agents.groups(), ("0",) * 6, "the agents' login holds SELECT, INSERT, UPDATE, DELETE, ALTER or CONTROL on the table")
        finally:
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no grant can be made")
    def test_install_sql_stops_when_the_agents_login_holds_a_write_right_on_the_snapshot_table(self):
        self.install_sql_proof_stops_for_the_snapshot_table(INSTALL_SQL)

    def install_sql_proof_stops_for_the_snapshot_table(self, install_sql):
        """#391: the agents' login is given each of INSERT, UPDATE, DELETE, ALTER and CONTROL on the table in turn (the install made its user in master).
        The install under test must stop in its proof (error 50012) for each, and the clean install passes once they are taken away."""
        rights = ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL")
        revoke = USE_MASTER + "".join(f"REVOKE {right} ON dbo.fix_test_copy_catalog FROM [awl_agents];\nGO\n" for right in rights)
        try:
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])
            for right in rights:
                with self.subTest(right=right):
                    code, text = live_admin(USE_MASTER + f"GRANT {right} ON dbo.fix_test_copy_catalog TO [awl_agents];\nGO\n")
                    self.assertEqual(code, 0, text[:300])
                    code, text = self.run_install_sql(install_sql)
                    self.assertNotEqual(code, 0, f"the install passed with {right} on the snapshot table granted to the agents' login: " + text[:600])
                    self.assertIn("holds a right on master.dbo.fix_test_copy_catalog", text)
                    self.assertIn(f"{right} 1", text)
                    code, text = live_admin(USE_MASTER + f"REVOKE {right} ON dbo.fix_test_copy_catalog FROM [awl_agents];\nGO\n")
                    self.assertEqual(code, 0, text[:300])
        finally:
            live_admin(revoke)
            code, text = self.run_install_sql()
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    SNAPSHOT_CLEANUP = (
        "IF OBJECT_ID(N'awl_snap.awl_p', N'P') IS NOT NULL DROP PROCEDURE awl_snap.awl_p;\n"
        "IF OBJECT_ID(N'awl_snap.awl_v', N'V') IS NOT NULL DROP VIEW awl_snap.awl_v;\n"
        "IF OBJECT_ID(N'awl_snap.awl_tab', N'U') IS NOT NULL DROP TABLE awl_snap.awl_tab;\n"
        "IF OBJECT_ID(N'awl_snap.awl_syn', N'SN') IS NOT NULL DROP SYNONYM awl_snap.awl_syn;\n"
        "IF OBJECT_ID(N'awl_snap.awl_q', N'SO') IS NOT NULL DROP SEQUENCE awl_snap.awl_q;\n"
        "IF EXISTS (SELECT 1/0 FROM sys.extended_properties AS e WHERE e.class = 1 AND e.major_id = OBJECT_ID(N'dbo.Posts') AND e.name = N'awl_ep')\n"
        "    EXECUTE sys.sp_dropextendedproperty @name = N'awl_ep', @level0type = N'SCHEMA', @level0name = N'dbo', @level1type = N'TABLE', @level1name = N'Posts';\n"
        "IF EXISTS (SELECT 1/0 FROM sys.partition_schemes AS s WHERE s.name = N'awl_ps') DROP PARTITION SCHEME awl_ps;\n"
        "IF EXISTS (SELECT 1/0 FROM sys.partition_functions AS f WHERE f.name = N'awl_pf') DROP PARTITION FUNCTION awl_pf;\n"
        "IF EXISTS (SELECT 1/0 FROM sys.xml_schema_collections AS x WHERE x.name = N'awl_x') DROP XML SCHEMA COLLECTION awl_snap.awl_x;\n"
        "DROP TYPE IF EXISTS awl_snap.awl_t;\n"
        "DROP SCHEMA IF EXISTS awl_snap;\n"
        "DROP TABLE IF EXISTS dbo.awl_after;\n"
        "GO\n")
    SNAPSHOT_SETUP = (
        "CREATE SCHEMA awl_snap;\nGO\n"
        "CREATE TYPE awl_snap.awl_t FROM varchar(20) NOT NULL;\nGO\n"
        "CREATE XML SCHEMA COLLECTION awl_snap.awl_x AS N'<xsd:schema xmlns:xsd=\"http://www.w3.org/2001/XMLSchema\"><xsd:element name=\"r\" type=\"xsd:string\"/></xsd:schema>';\nGO\n"
        "CREATE PARTITION FUNCTION awl_pf (integer) AS RANGE LEFT FOR VALUES (10, 20);\nGO\n"
        "CREATE PARTITION SCHEME awl_ps AS PARTITION awl_pf ALL TO ([PRIMARY]);\nGO\n"
        "CREATE SEQUENCE awl_snap.awl_q AS integer START WITH 1;\nGO\n"
        "CREATE SYNONYM awl_snap.awl_syn FOR dbo.Posts;\nGO\n"
        "EXECUTE sys.sp_addextendedproperty @name = N'awl_ep', @value = N'v1', @level0type = N'SCHEMA', @level0name = N'dbo', @level1type = N'TABLE', @level1name = N'Posts';\nGO\n"
        "CREATE TABLE awl_snap.awl_tab (a integer NOT NULL, b integer NOT NULL, c AS (a + b));\nGO\n"
        "CREATE VIEW awl_snap.awl_v AS SELECT a = t.a FROM awl_snap.awl_tab AS t;\nGO\n"
        "CREATE PROCEDURE awl_snap.awl_p AS SELECT 1;\nGO\n")

    def snapshot_checks(self):
        """(label, condition) pairs: each is 1 when master.dbo.fix_test_copy_catalog holds the row, with the value, that the catalog of the copy gives."""
        db = SETTINGS["database"]
        key = (f"c.copy_name = N'{db}' AND c.copy_create_date = (SELECT d.create_date FROM sys.databases AS d WHERE d.name = N'{db}')")

        def row(kind, schema, name, extra=""):
            return f"EXISTS (SELECT 1/0 FROM dbo.fix_test_copy_catalog AS c WHERE {key} AND c.kind = N'{kind}' AND c.schema_name = N'{schema}' AND c.object_name = N'{name}' {extra})"

        def oid(name):
            return f"OBJECT_ID(N'[{db}].{name}')"

        def module(name):
            return (f"CONVERT(varchar(64), HASHBYTES('SHA2_256', (SELECT m.definition FROM [{db}].sys.sql_modules AS m WHERE m.object_id = {oid(name)})), 2)")

        def hobts(name):
            return (f"(SELECT STRING_AGG(CONVERT(nvarchar(max), q.hobt_id), N',') WITHIN GROUP (ORDER BY q.partition_number) "
                    f"FROM [{db}].sys.partitions AS q WHERE q.object_id = {oid(name)} AND q.index_id IN (0, 1))")

        posts_columns = f"(SELECT COUNT(*) FROM [{db}].sys.columns AS k WHERE k.object_id = {oid('dbo.Posts')})"
        return [
            ("key", f"EXISTS (SELECT 1/0 FROM dbo.fix_test_copy_catalog AS c WHERE {key})"),
            ("posts object", row("object", "dbo", "Posts", f"AND c.object_type = N'U' AND c.object_id = {oid('dbo.Posts')} AND c.create_date = (SELECT o.create_date FROM [{db}].sys.objects AS o WHERE o.object_id = {oid('dbo.Posts')})")),
            ("posts columns", row("columns", "dbo", "Posts", f"AND c.value LIKE N'1:Id:%' AND LEN(c.value) - LEN(REPLACE(c.value, N',', N'')) + 1 = {posts_columns} "
                                  f"AND NOT EXISTS (SELECT 1/0 FROM [{db}].sys.columns AS k WHERE k.object_id = {oid('dbo.Posts')} AND c.value NOT LIKE N'%:' + k.name + N':%')")),
            ("posts row count", row("row_count", "dbo", "Posts", f"AND c.value = CONVERT(nvarchar(30), (SELECT COUNT_BIG(*) FROM [{db}].dbo.Posts)) + N':' + {hobts('dbo.Posts')}")),
            ("table object", row("object", "awl_snap", "awl_tab", f"AND c.object_type = N'U' AND c.object_id = {oid('awl_snap.awl_tab')}")),
            ("table computed column", row("columns", "awl_snap", "awl_tab", f"AND c.value LIKE N'%:c:%' AND c.value LIKE N'%' + CONVERT(varchar(64), HASHBYTES('SHA2_256', "
                                                                           f"(SELECT cc.definition FROM [{db}].sys.computed_columns AS cc WHERE cc.object_id = {oid('awl_snap.awl_tab')})), 2) + N'%'")),
            ("table row count", row("row_count", "awl_snap", "awl_tab", f"AND c.value = N'0:' + {hobts('awl_snap.awl_tab')}")),
            ("view columns", row("columns", "awl_snap", "awl_v")),
            ("view module", row("module", "awl_snap", "awl_v", f"AND c.value = {module('awl_snap.awl_v')} AND c.object_id = {oid('awl_snap.awl_v')}")),
            ("procedure module", row("module", "awl_snap", "awl_p", f"AND c.value = {module('awl_snap.awl_p')}")),
            ("schema", row("schema", "awl_snap", "", "AND c.value IS NOT NULL")),
            ("type", row("type", "awl_snap", "awl_t")),
            ("xml schema collection", row("xml_schema_collection", "awl_snap", "awl_x")),
            ("partition function", row("partition_function", "", "awl_pf", "AND c.value LIKE N'%:10,20'")),
            ("partition scheme", row("partition_scheme", "", "awl_ps")),
            ("sequence", row("sequence", "awl_snap", "awl_q", f"AND c.object_id = {oid('awl_snap.awl_q')}")),
            ("synonym", row("synonym", "awl_snap", "awl_syn", "AND c.value = N'[dbo].[Posts]'")),
            ("extended property", row("extended_property", "dbo", "Posts", "AND c.value = N'awl_ep|' + CONVERT(varchar(64), HASHBYTES('SHA2_256', N'v1'), 2)")),
            ("marker property", row("extended_property", "", "", "AND c.value LIKE N'agent_workflows_copy|%'")),
            ("ddl trigger", row("database_ddl_trigger", "", "fix_test_no_switch", f"AND c.object_id = (SELECT tr.object_id FROM [{db}].sys.triggers AS tr WHERE tr.parent_class = 0 AND tr.name = N'fix_test_no_switch') "
                                                                              "AND c.value LIKE N'0|%'")),
        ]

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_the_snapshot_rows_of_the_copy_hold_each_kind_of_item_and_dbo_posts_with_its_columns_and_row_count(self):
        self.install_sql_takes_the_snapshot(INSTALL_SQL)

    def install_sql_takes_the_snapshot(self, install_sql):
        """#391: one of each kind is made in the copy as the admin, the table is dropped, and the install under test takes the snapshot. Each row is read
        back against the catalog of the copy; dbo.Posts has its columns (all of them, by name) and its row count. fix_test also sees what only VIEW
        DEFINITION on the copy shows (a user type, an XML schema collection, a sequence, a procedure, a module's definition)."""
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        checks = self.snapshot_checks()
        read = USE_MASTER + "".join(f"SELECT\n    CONCAT(N'ok|{label}|', CASE WHEN {condition} THEN 1 ELSE 0 END);\nGO\n" for label, condition in checks)
        sees = (use + "EXECUTE AS USER = N'fix_test';\nGO\nSELECT\n    CONCAT(N'sees|', (SELECT COUNT(*) FROM sys.types AS x WHERE x.name = N'awl_t' AND x.is_user_defined = 1), N'|', "
                "(SELECT COUNT(*) FROM sys.xml_schema_collections AS x WHERE x.name = N'awl_x'), N'|', (SELECT COUNT(*) FROM sys.sequences AS x WHERE x.name = N'awl_q'), N'|', "
                "(SELECT COUNT(*) FROM sys.procedures AS x WHERE x.name = N'awl_p'), N'|', "
                "(SELECT COUNT(*) FROM sys.sql_modules AS x WHERE x.object_id = OBJECT_ID(N'awl_snap.awl_p') AND x.definition IS NOT NULL));\nGO\nREVERT;\nGO\n")
        try:
            code, text = live_admin(use + self.SNAPSHOT_CLEANUP)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + self.SNAPSHOT_SETUP)
            self.assertEqual(code, 0, text[:600])
            # fix_test holds VIEW DEFINITION from an earlier install, so it is taken away here: only the install under test can give it back
            code, text = live_admin(use + "REVOKE VIEW DEFINITION FROM [fix_test];\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.snapshot_install_from_scratch(install_sql)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            code, text = live_admin(read)
            self.assertEqual(code, 0, text[:300])
            found = dict(re.findall(r"ok\|([a-z ]+)\|(\d)", text))
            missing = [label for label, _ in checks if found.get(label) != "1"]
            self.assertEqual(missing, [], "the snapshot does not hold: " + ", ".join(missing))
            code, text = live_admin(sees)
            self.assertEqual(code, 0, text[:300])
            self.assertIn("sees|1|1|1|1|1", text, "fix_test does not see a kind of object that the snapshot holds")
        finally:
            live_admin(use + self.SNAPSHOT_CLEANUP)
            code, text = self.snapshot_install_from_scratch(INSTALL_SQL)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    SNAPSHOT_STATE = ("SELECT\n    CONCAT(N'state|', COUNT(*), N'|', CHECKSUM_AGG(CHECKSUM(c.kind, c.schema_name, c.object_name, c.object_type, c.object_id, c.create_date, c.value)), N'|', "
                      "SUM(CASE WHEN c.object_name = N'awl_after' THEN 1 ELSE 0 END), N'|', SUM(CASE WHEN c.kind = N'object' AND c.object_name = N'Posts' THEN 1 ELSE 0 END))\n"
                      "FROM dbo.fix_test_copy_catalog AS c\nWHERE c.copy_name = N'{db}';\nGO\n")

    def snapshot_state(self):
        code, text = live_admin(USE_MASTER + self.SNAPSHOT_STATE.format(db=SETTINGS["database"]))
        self.assertEqual(code, 0, text[:300])
        found = re.search(r"state\|(\d+)\|(-?\d+|NULL)\|(\d+)\|(\d+)", text)
        self.assertIsNotNone(found, text[:300])
        return found.groups()

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_a_second_install_leaves_the_snapshot_as_it_was(self):
        self.install_sql_does_not_take_the_snapshot_again(INSTALL_SQL)

    def install_sql_does_not_take_the_snapshot_again(self, install_sql):
        """#391: the table is taken once. A table that the agents make afterwards is not in the snapshot of a second install (retake_snapshot=0)."""
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        try:
            code, text = self.snapshot_install_from_scratch(INSTALL_SQL)
            self.assertEqual(code, 0, "the first install failed: " + text[:600])
            before = self.snapshot_state()
            self.assertEqual(before[2], "0")
            code, text = live_admin(use + "CREATE TABLE dbo.awl_after (a integer NOT NULL);\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql)
            self.assertEqual(code, 0, "the second install failed: " + text[:600])
            self.assertEqual(self.snapshot_state(), before, "the second install changed the snapshot")
        finally:
            live_admin(use + "DROP TABLE IF EXISTS dbo.awl_after;\nGO\n")
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made")
    def test_retake_snapshot_takes_the_snapshot_again_and_replaces_its_rows(self):
        self.install_sql_takes_the_snapshot_again(INSTALL_SQL)

    def install_sql_takes_the_snapshot_again(self, install_sql):
        """#391: with retake_snapshot=1 the table that the agents made since is in the snapshot, and no row of the first one is left twice."""
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        try:
            code, text = self.snapshot_install_from_scratch(INSTALL_SQL)
            self.assertEqual(code, 0, "the first install failed: " + text[:600])
            before = self.snapshot_state()
            code, text = live_admin(use + "CREATE TABLE dbo.awl_after (a integer NOT NULL);\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql, retake=1)
            self.assertEqual(code, 0, "the install with retake_snapshot=1 failed: " + text[:600])
            after = self.snapshot_state()
            self.assertEqual(before[2:], ("0", "1"))
            self.assertNotEqual(after[2], "0", "the snapshot taken again does not hold the table that was made since the first one")
            self.assertEqual(after[3], "1", "dbo.Posts is in the snapshot " + after[3] + " times, so the rows of the first snapshot were not replaced")
        finally:
            live_admin(use + "DROP TABLE IF EXISTS dbo.awl_after;\nGO\n")
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    TWIN_NEEDS = "FIX_TEST_ADMIN_SQLCMD is not set, so no object can be made"

    TWIN_STAGES = ("setup before the backup", "backup of the copy", "restore of the twin", "removal of the backup file and recovery model SIMPLE", "removal of the agents",
                   "columns, groups and ranges, and the round keys", "drop of the foreign keys and triggers", "foreign keys made again", "triggers enabled again",
                   "proof that the agents cannot reach the twin", "snapshot row of the twin", "total")

    def assert_twin_stage_lines(self, text, identity_table=None):
        """#398: a build of the twin prints one line for each stage, in the form 'Twin build: <stage> <n> ms', for each group its distinct values, its permutation and its commit, for an
        identity table its work table, truncate or delete, insert and the drop of its work table, and the size of the log file of the twin and its used space in MB."""
        for stage in self.TWIN_STAGES:
            self.assertRegex(text, r"(?m)^Twin build: " + re.escape(stage) + r" \d+ ms\s*$", "no stage line for " + stage + ": " + text[:600])
        for part in (r"distinct values \(\d+ values\)", r"permutation \(\d+ values\)"):
            self.assertRegex(text, r"(?m)^Twin build: group \d+ " + part + r" \d+ ms\s*$", "no group line for " + part)
        self.assertRegex(text, r"(?m)^Twin build: unit \d+ commit \d+ ms\s*$", "no commit line for a unit")
        if identity_table:
            for part in (r"work table \(\d+ members\)", "(?:truncate|delete)", "insert", "drop of the work table"):
                self.assertRegex(text, r"(?m)^Twin build: table " + re.escape(identity_table) + " " + part + r" \d+ ms\s*$", "no table line for " + part)
        self.assertRegex(text, r"(?m)^Twin build: log file of the twin \d+(\.\d+)? MB size, \d+(\.\d+)? MB used\s*$", "no line for the log file of the twin")


    def twin_with_tables(self, install_sql, body):
        """Makes the two tables of TWIN_TABLES in the copy, installs with the snapshot taken again, calls body, and puts the copy and the twin back (#395)."""
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        try:
            code, text = live_admin(use + TWIN_TABLES)
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql, retake=1)
            body(code, text)
        finally:
            live_admin(use + "DROP TABLE IF EXISTS dbo.awl_ctl_child;\nDROP TABLE IF EXISTS dbo.awl_ctl_parent;\nGO\n")
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_twin_changes_an_identity_column_the_dates_and_a_foreign_key_pair(self):
        self.install_sql_changes_the_twin(INSTALL_SQL)

    def install_sql_changes_the_twin(self, install_sql):
        """#395: an identity column of the twin keeps its IDENTITY property and its ids are changed and distinct, a date column changes and keeps the time of day, and a foreign key and its
        key still join, with the same parent for each child."""
        def body(code, text):
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            self.assert_twin_stage_lines(text, "[dbo].[awl_ctl_parent]")
            v = twin_values(twin_change_sql())
            self.assertEqual(v["identity"], "1", "the Id of the identity table has lost its IDENTITY property in the twin")
            self.assertEqual(v["distinct"], v["rows"], "the Ids of the twin are not unique")
            self.assertGreater(int(v["ids_changed"]), 0, "no Id of the identity table is changed in the twin")
            self.assertGreater(int(v["dates_changed"]), 0, "no date of the twin is changed")
            self.assertEqual(v["time_kept"], v["rows"], "the time of day of a datetime2 column is not kept")
            self.assertEqual(v["joined"], v["rows"], "a child of the twin does not join its parent, or joins another parent than in the copy")
            self.assertEqual(v["fk"], "1", "the foreign key of the twin is not there and trusted")
            p = twin_values(twin_posts_sql())
            print(f"TWIN-FIXED ids unchanged {p.get('posts_ids_same')} of {p.get('posts_rows')}, Score values unchanged {p.get('posts_scores_same')} of {p.get('posts_scores')}", file=sys.stderr)
            self.assertEqual(p["posts_rows"], "5000", "the rows of dbo.Posts of the copy do not pair one to one with the twin through Title")
            self.assertEqual(p["posts_scores"], "90", "the copy does not hold the 90 Score values from 0 to 89")
            self.assertLessEqual(int(p["posts_ids_same"]), 10, "the permutation of the ids of dbo.Posts leaves more than 10 of 5000 where they are, which a random permutation does not (about 1)")
            self.assertLessEqual(int(p["posts_scores_same"]), 10, "the permutation of the Score values of dbo.Posts leaves more than 10 of 90 where they are, which a random permutation does not (about 1)")
        self.twin_with_tables(install_sql, body)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_ranges_that_the_install_records_equal_a_read_of_each_column_of_the_copy(self):
        self.install_sql_records_the_ranges_of_the_copy(INSTALL_SQL)

    # #398: appended to a copy of install.sql as a last batch, which runs in the session of the install, where #ctl_cols still holds the ranges that the one read of each table recorded.
    # The twin is a restore of the copy and the copy is not changed, so a read of each column of the copy, one column at a time, gives what the twin gave before its change.
    RANGE_CHECK = (
        "GO\nSET NOCOUNT ON;\nDECLARE\n    @id integer = 0,\n    @sql nvarchar(max),\n    @mx bigint,\n    @lo date,\n    @hi date,\n    @rmx bigint,\n    @rlo date,\n    @rhi date,\n"
        "    @n bigint = 0,\n    @bad bigint = 0,\n    @filled bigint = 0,\n    @parent bigint;\n"
        "WHILE 1 = 1\nBEGIN\n    SELECT TOP (1)\n        @id = c.col_id,\n"
        "        @sql = N'SELECT ' + CASE WHEN c.kind = 'I' THEN N'@mx = MAX(CONVERT(bigint, ' + QUOTENAME(c.column_name) + N'))'\n"
        "               ELSE N'@lo = MIN(CONVERT(date, ' + QUOTENAME(c.column_name) + N')), @hi = MAX(CONVERT(date, ' + QUOTENAME(c.column_name) + N'))' END\n"
        "               + N' FROM ' + QUOTENAME(c.schema_name) + N'.' + QUOTENAME(c.table_name) + N';',\n"
        "        @rmx = c.max_value,\n        @rlo = c.lo,\n        @rhi = c.hi\n    FROM #ctl_cols AS c\n    WHERE c.col_id > @id\n    AND   c.left_out IS NULL\n    ORDER BY\n        c.col_id;\n"
        "    IF ROWCOUNT_BIG() = 0\n    BEGIN\n        BREAK;\n    END;\n"
        "    SELECT\n        @mx = NULL,\n        @lo = NULL,\n        @hi = NULL;\n"
        "    EXECUTE [$(copy_db)].sys.sp_executesql\n        @sql,\n        N'@mx bigint OUTPUT, @lo date OUTPUT, @hi date OUTPUT',\n        @mx = @mx OUTPUT,\n        @lo = @lo OUTPUT,\n        @hi = @hi OUTPUT;\n"
        "    SELECT\n        @n += 1,\n        @filled += CASE WHEN @mx IS NOT NULL OR @lo IS NOT NULL THEN 1 ELSE 0 END;\n"
        "    IF NOT ((@mx = @rmx OR (@mx IS NULL AND @rmx IS NULL)) AND (@lo = @rlo OR (@lo IS NULL AND @rlo IS NULL)) AND (@hi = @rhi OR (@hi IS NULL AND @rhi IS NULL)))\n"
        "    BEGIN\n        SELECT\n            @bad += 1;\n\n        PRINT N'R:mismatch=' + CONVERT(nvarchar(20), @id) + N' read ' + ISNULL(CONVERT(nvarchar(30), @mx), N'-') + N' ' + ISNULL(CONVERT(nvarchar(30), @lo), N'-') + N' ' + ISNULL(CONVERT(nvarchar(30), @hi), N'-') + N' recorded ' + ISNULL(CONVERT(nvarchar(30), @rmx), N'-') + N' ' + ISNULL(CONVERT(nvarchar(30), @rlo), N'-') + N' ' + ISNULL(CONVERT(nvarchar(30), @rhi), N'-');\n    END;\nEND;\n"
        "SELECT\n    @parent = COUNT_BIG(*)\nFROM #ctl_cols AS c\nWHERE c.table_name = N'awl_ctl_parent'\nAND   c.left_out IS NULL;\n"
        "PRINT N'R:range_columns=' + CONVERT(nvarchar(20), @n);\nPRINT N'R:range_filled=' + CONVERT(nvarchar(20), @filled);\nPRINT N'R:range_mismatches=' + CONVERT(nvarchar(20), @bad);\n"
        "PRINT N'R:range_parent_columns=' + CONVERT(nvarchar(20), @parent);\nGO\n")

    def install_sql_records_the_ranges_of_the_copy(self, install_sql):
        """#398: the largest value of each integer column and the range of days of each date column that the install records for the twin, read in one statement for each table, equal
        what a read of that column alone gives on the copy, for every column that is not left out. The case is not vacuous: the columns are many, some hold a value, and the three
        columns of awl_ctl_parent are among them."""
        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        with tempfile.TemporaryDirectory() as folder:
            checked = os.path.join(folder, "install.sql")
            with open(checked, "w", encoding="utf-8", newline="") as f:
                f.write(real.rstrip("\r\n") + "\n" + self.RANGE_CHECK)

            def body(code, text):
                self.assertEqual(code, 0, "the install failed: " + text[:600])
                found = {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}
                self.assertEqual(found.get("range_mismatches"), "0", "a range that the install recorded is not what a read of the column gives: " + " | ".join(re.findall(r"^R:mismatch=(.*)$", text, re.M))[:600])
                self.assertGreater(int(found.get("range_columns", 0)), 5, "the check read too few columns: " + str(found))
                self.assertGreater(int(found.get("range_filled", 0)), 0, "no column gave a value, so the check proves nothing: " + str(found))
                self.assertEqual(found.get("range_parent_columns"), "3", "the integer and date columns of awl_ctl_parent are not all recorded: " + str(found))
            self.twin_with_tables(checked, body)

    # #405: a CHECK constraint on a column and a persisted computed column over the identity column. Both are rows of sys.sql_expression_dependencies with is_schema_bound_reference = 1
    # (the constraint, or the table itself, as the referencing object), and neither stops TRUNCATE, so the table takes the TRUNCATE path.
    TWIN_GAP = ("SET ARITHABORT ON;\nSET QUOTED_IDENTIFIER ON;\nSET ANSI_NULLS ON;\nSET ANSI_PADDING ON;\nSET ANSI_WARNINGS ON;\nSET CONCAT_NULL_YIELDS_NULL ON;\nSET NUMERIC_ROUNDABORT OFF;\nGO\n"
                "CREATE TABLE dbo.awl_ctl_gap (Id integer IDENTITY(1, 1) NOT NULL PRIMARY KEY, Name nvarchar(20) NOT NULL CONSTRAINT CK_awl_ctl_gap CHECK (LEN(Name) > 0), Id2 AS (Id * 2) PERSISTED);\n"
                "INSERT dbo.awl_ctl_gap (Name) SELECT TOP (40) N'g' + CONVERT(nvarchar(10), ROW_NUMBER() OVER (ORDER BY (SELECT 1))) FROM sys.all_objects;\n"
                "DELETE FROM dbo.awl_ctl_gap WHERE Id > 30;\nGO\n")
    # #398: appended to a copy of install.sql as a last batch, in the session of the install. The last identity value of each identity table of the twin is read beside that of the same table of the copy.
    IDENTITY_CHECK = (
        "GO\nSET NOCOUNT ON;\nSET QUOTED_IDENTIFIER ON;\nDECLARE\n    @n bigint,\n    @bad bigint,\n    @names nvarchar(max);\n"
        "SELECT\n    @n = COUNT_BIG(*),\n    @bad = SUM(CASE WHEN ti.last_value IS NULL AND ci.last_value IS NULL THEN 0 WHEN CONVERT(numeric(38, 0), ti.last_value) = CONVERT(numeric(38, 0), ci.last_value) THEN 0 ELSE 1 END),\n"
        "    @names = STUFF((SELECT N', ' + CONVERT(nvarchar(max), x.name + N' twin ' + ISNULL(CONVERT(nvarchar(40), x.tv), N'-') + N' copy ' + ISNULL(CONVERT(nvarchar(40), x.cv), N'-'))\n"
        "                    FROM (SELECT tt.name, tv = CONVERT(numeric(38, 0), i1.last_value), cv = CONVERT(numeric(38, 0), i2.last_value)\n"
        "                          FROM [$(control_db)].sys.identity_columns AS i1 JOIN [$(control_db)].sys.tables AS tt ON tt.object_id = i1.object_id\n"
        "                          JOIN [$(copy_db)].sys.tables AS ct ON ct.name = tt.name JOIN [$(copy_db)].sys.identity_columns AS i2 ON i2.object_id = ct.object_id) AS x\n"
        "                    WHERE ISNULL(x.tv, -1) <> ISNULL(x.cv, -1) FOR XML PATH(N''), TYPE).value(N'./text()[1]', N'nvarchar(max)'), 1, 2, N'')\n"
        "FROM [$(control_db)].sys.identity_columns AS ti\nJOIN [$(control_db)].sys.tables AS tt ON tt.object_id = ti.object_id\nJOIN [$(copy_db)].sys.tables AS ct ON ct.name = tt.name\n"
        "JOIN [$(copy_db)].sys.identity_columns AS ci ON ci.object_id = ct.object_id;\n"
        "PRINT N'R:identity_tables=' + CONVERT(nvarchar(20), @n);\nPRINT N'R:identity_bad=' + CONVERT(nvarchar(20), @bad);\nPRINT N'R:identity_names=' + ISNULL(@names, N'-');\nGO\n"
        # #405: what the twin holds of awl_ctl_gap: its rows and how many of them have a computed column that is not its expression over the twin's own columns, its CHECK constraints that are
        # enabled and trusted, its persisted computed columns, and whether its CHECK constraint is the copy's.
        "SET NOCOUNT ON;\nDECLARE\n    @gap_rows bigint,\n    @gap_copy_rows bigint,\n    @gap_bad bigint,\n    @gap_check bigint,\n    @gap_computed bigint;\n"
        "SELECT\n    @gap_rows = COUNT_BIG(*),\n    @gap_bad = SUM(CASE WHEN g.Id2 = g.Id * 2 THEN 0 ELSE 1 END)\nFROM [$(control_db)].dbo.awl_ctl_gap AS g;\n"
        "SELECT\n    @gap_copy_rows = COUNT_BIG(*)\nFROM [$(copy_db)].dbo.awl_ctl_gap AS g;\n"
        "SELECT\n    @gap_check = COUNT_BIG(*)\nFROM [$(control_db)].sys.check_constraints AS cc\nWHERE cc.parent_object_id = OBJECT_ID(N'[$(control_db)].dbo.awl_ctl_gap')\n"
        "AND   cc.is_disabled = 0\nAND   cc.is_not_trusted = 0\nAND   cc.definition = (SELECT x.definition FROM [$(copy_db)].sys.check_constraints AS x WHERE x.parent_object_id = OBJECT_ID(N'[$(copy_db)].dbo.awl_ctl_gap'));\n"
        "SELECT\n    @gap_computed = COUNT_BIG(*)\nFROM [$(control_db)].sys.computed_columns AS c\nWHERE c.object_id = OBJECT_ID(N'[$(control_db)].dbo.awl_ctl_gap')\nAND   c.is_persisted = 1;\n"
        "PRINT N'R:gap_rows=' + CONVERT(nvarchar(20), @gap_rows);\nPRINT N'R:gap_copy_rows=' + CONVERT(nvarchar(20), @gap_copy_rows);\nPRINT N'R:gap_bad=' + CONVERT(nvarchar(20), @gap_bad);\n"
        "PRINT N'R:gap_check=' + CONVERT(nvarchar(20), @gap_check);\nPRINT N'R:gap_computed=' + CONVERT(nvarchar(20), @gap_computed);\nGO\n")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_identity_of_each_table_of_the_twin_is_the_copys_after_an_install_and_a_retake(self):
        self.install_sql_keeps_the_identity_of_each_twin_table(INSTALL_SQL)

    def install_sql_keeps_the_identity_of_each_twin_table(self, install_sql):
        """#398: after a first install and after a retake, the last identity value of every identity table of the twin equals that of the copy, whichever way its rows were removed:
        awl_ctl_parent (under an indexed view) takes the DELETE path and awl_ctl_gap (its last identity value 40 is above its largest id 30, so a table that is not reseeded
        gives 30 or less) takes TRUNCATE, and the stage lines name the path of each. awl_ctl_gap has a CHECK constraint and a persisted computed column (#405): neither sends
        it to DELETE, and the twin holds its rows, the computed column over the twin's own ids, and the CHECK constraint enabled and trusted."""
        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        with tempfile.TemporaryDirectory() as folder:
            checked = os.path.join(folder, "install.sql")
            with open(checked, "w", encoding="utf-8", newline="") as f:
                f.write(real.rstrip("\r\n") + "\n" + self.IDENTITY_CHECK)

            def one(code, text, label):
                self.assertEqual(code, 0, label + ": the install failed: " + text[:600])
                found = {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}
                self.assertEqual(found.get("identity_bad"), "0", label + ": the last identity value of a table of the twin is not the copy's: " + str(found.get("identity_names"))[:400])
                self.assertGreater(int(found.get("identity_tables", 0)), 1, label + ": the check read too few identity tables: " + str(found))
                self.assertRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_parent\] delete \d+ ms\s*$", label + ": the table under the indexed view did not take the DELETE path")
                self.assertRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_gap\] truncate \d+ ms\s*$", label + ": the table with no schema-bound reference did not take the TRUNCATE path")
                self.assertNotRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_parent\] truncate", label + ": the table under the indexed view was truncated")
                self.assertEqual(found.get("gap_rows"), found.get("gap_copy_rows"), label + ": the twin's awl_ctl_gap does not hold the rows of the copy's: " + str(found))
                self.assertGreater(int(found.get("gap_rows", 0)), 0, label + ": the twin's awl_ctl_gap holds no rows, so the computed column proves nothing: " + str(found))
                self.assertEqual(found.get("gap_bad"), "0", label + ": a computed column of the twin's awl_ctl_gap is not its expression over the twin's own columns: " + str(found))
                self.assertEqual(found.get("gap_computed"), "1", label + ": the twin's awl_ctl_gap lacks its persisted computed column: " + str(found))
                self.assertEqual(found.get("gap_check"), "1", label + ": the twin's awl_ctl_gap lacks its CHECK constraint, or it is disabled, not trusted or not the copy's: " + str(found))
            try:
                code, text = live_admin(use + TWIN_TABLES + TWIN_MODULES + self.TWIN_GAP)
                self.assertEqual(code, 0, text[:300])
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "first install")
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "retake")
            finally:
                live_admin(use + "DROP TABLE IF EXISTS dbo.awl_ctl_gap;\nDROP FUNCTION IF EXISTS dbo.awl_ctl_f1;\nDROP VIEW IF EXISTS dbo.awl_ctl_v3;\nDROP VIEW IF EXISTS dbo.awl_ctl_v2;\nDROP VIEW IF EXISTS dbo.awl_ctl_v1;\n"
                           "DROP TABLE IF EXISTS dbo.awl_ctl_child;\nDROP TABLE IF EXISTS dbo.awl_ctl_parent;\nGO\n")
                code, text = self.run_install_sql(retake=1)
                self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_a_unit_of_two_tables_that_share_a_group_is_rolled_back_whole(self):
        self.install_sql_rolls_back_a_unit_of_two_tables(INSTALL_SQL)

    def install_sql_rolls_back_a_unit_of_two_tables(self, install_sql):
        """#405: awl_ctl_parent and awl_ctl_child share the group of the key that joins them, so they are one unit of change, in one transaction. The unit loop takes its tables in
        object_id order, and object_id does not follow the order of creation (#407), so the case reads both object ids and plants the failure in the rewrite of the table with the larger
        one (a copy of install.sql whose check of the rows inserted again fails for that table): the groups of both tables are left out together, the rows of the first table equal
        the copy's (its rewrite is rolled back), an insert line of one of the two tables comes before the line 'unit <n> rolled back <ms> ms', and the next stage line follows it."""
        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        check = "+ N'IF @inserted <> (SELECT COUNT_BIG(*)"
        self.assertEqual(real.count(check), 1, "the check of the rows inserted again is not in install.sql once")
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        try:
            code, text = live_admin(use + TWIN_TABLES)
            self.assertEqual(code, 0, text[:300])
            ids = twin_values(twin_print("parent_id", f"OBJECT_ID(N'[{db}].dbo.awl_ctl_parent')") + twin_print("child_id", f"OBJECT_ID(N'[{db}].dbo.awl_ctl_child')"))
            parent_id, child_id = int(ids["parent_id"]), int(ids["child_id"])
            self.assertNotEqual(parent_id, child_id, "the two tables have one object id")
            last = "[dbo].[awl_ctl_parent]" if parent_id > child_id else "[dbo].[awl_ctl_child]"
            failing = real.replace(check, "+ N'IF ' + CASE WHEN @target = N'" + last + "' THEN N'1 = 1 OR ' ELSE N'' END + N'@inserted <> (SELECT COUNT_BIG(*)")
            with tempfile.TemporaryDirectory() as folder:
                planted = os.path.join(folder, "install.sql")
                with open(planted, "w", encoding="utf-8", newline="") as f:
                    f.write(failing)
                code, text = self.run_install_sql(planted, retake=1)
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            left = " | ".join(line.strip() for line in text.splitlines() if "could not be changed" in line)
            self.assertIn("Msg 50000", left, "the planted failure did not leave the unit out: " + left[:500])
            for column in ("awl_ctl_parent.Id", "awl_ctl_parent.Created", "awl_ctl_child.ParentId", "awl_ctl_child.ChildId"):
                self.assertIn(column, left, "the unit was not left out whole, " + column + " is not named: " + left[:500])
            rolled = re.search(r"(?m)^Twin build: unit (\d+) rolled back \d+ ms\s*$", text)
            self.assertIsNotNone(rolled, "no line for the unit that was rolled back")
            self.assertRegex(text[:rolled.start()], r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_(?:parent|child)\] insert \d+ ms\s*$", "the first table of the unit was not rewritten before the failure")
            self.assertNotRegex(text, r"(?m)^Twin build: unit " + rolled.group(1) + r" commit", "the failed unit was committed")
            self.assertRegex(text, r"(?m)^Twin build: unit \d+ rolled back \d+ ms\s*\r?\n(?:.*\r?\n)*?Twin build: foreign keys made again \d+ ms\s*$", "no stage line follows the rolled back line")
            v = twin_values(twin_change_sql())
            self.assertEqual(v["identity"], "1", "the Id of the identity table has lost its IDENTITY property in the twin")
            self.assertEqual(v["ids_changed"], "0", "the ids of the first table of the unit are changed in the twin, so the unit was not rolled back whole")
            self.assertEqual(v["dates_changed"], "0", "the dates of the first table of the unit are changed in the twin, so the unit was not rolled back whole")
            self.assertEqual(v["distinct"], v["rows"], "the Ids of the twin are not unique")
        finally:
            live_admin(use + "DROP TABLE IF EXISTS dbo.awl_ctl_child;\nDROP TABLE IF EXISTS dbo.awl_ctl_parent;\nGO\n")
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    # #405: the two paths of the rewrite that the other twin cases do not reach. awl_ctl_nid has no identity column and sits under a schema-bound view, so the catalog sends it to DELETE and it
    # takes one UPDATE for each of its three member columns (Code, Qty, Seen; its key Tag is no member, because it is a string). awl_ctl_nm has an identity column that is no member (numeric(10, 0)
    # is none of the integer types) and one member column, Qty, and nothing refuses TRUNCATE for it: its rows come back with their own ids under IDENTITY_INSERT and the reseed puts the identity back.
    TWIN_PATHS = ("CREATE TABLE dbo.awl_ctl_nid (Tag nvarchar(10) NOT NULL PRIMARY KEY, Code integer NOT NULL, Qty integer NOT NULL, Seen date NOT NULL);\n"
                  "INSERT dbo.awl_ctl_nid (Tag, Code, Qty, Seen) SELECT N't' + CONVERT(nvarchar(10), x.n), 1000 + x.n * 7, 100 + x.n % 5, DATEADD(DAY, x.n, CONVERT(date, '20200101', 112))\n"
                  "FROM (SELECT n = ROW_NUMBER() OVER (ORDER BY (SELECT 1)) FROM sys.all_objects) AS x WHERE x.n <= 30;\nGO\n"
                  "CREATE VIEW dbo.awl_ctl_nid_v WITH SCHEMABINDING AS SELECT n.Tag FROM dbo.awl_ctl_nid AS n;\nGO\n"
                  "CREATE TABLE dbo.awl_ctl_nm (Id numeric(10, 0) IDENTITY(1, 1) NOT NULL PRIMARY KEY, Qty integer NOT NULL);\n"
                  "INSERT dbo.awl_ctl_nm (Qty) SELECT 50 + x.n FROM (SELECT n = ROW_NUMBER() OVER (ORDER BY (SELECT 1)) FROM sys.all_objects) AS x WHERE x.n <= 40;\n"
                  "DELETE FROM dbo.awl_ctl_nm WHERE Id > 30;\nGO\n")
    TWIN_PATHS_DROP = "DROP VIEW IF EXISTS dbo.awl_ctl_nid_v;\nDROP TABLE IF EXISTS dbo.awl_ctl_nid;\nDROP TABLE IF EXISTS dbo.awl_ctl_nm;\nGO\n"
    # Appended to a copy of install.sql as a last batch, in the session of the install: what the twin holds of the two tables, read beside the copy's.
    PATHS_CHECK = (
        "GO\nSET NOCOUNT ON;\nDECLARE\n    @nid_rows bigint,\n    @nid_copy bigint,\n    @nid_twin bigint,\n    @code_changed bigint,\n    @qty_changed bigint,\n    @seen_changed bigint,\n    @qty_bad bigint,\n"
        "    @qty_distinct_twin bigint,\n    @qty_distinct_copy bigint,\n    @nm_twin bigint,\n    @nm_copy bigint,\n    @nm_ids_bad bigint,\n    @nm_qty_changed bigint,\n    @nm_identity_twin numeric(38, 0),\n"
        "    @nm_identity_copy numeric(38, 0),\n    @nm_is_identity bigint;\n"
        "SELECT\n    @nid_rows = COUNT_BIG(*),\n    @code_changed = SUM(CASE WHEN t.Code <> c.Code THEN 1 ELSE 0 END),\n    @qty_changed = SUM(CASE WHEN t.Qty <> c.Qty THEN 1 ELSE 0 END),\n"
        "    @seen_changed = SUM(CASE WHEN t.Seen <> c.Seen THEN 1 ELSE 0 END)\nFROM [$(control_db)].dbo.awl_ctl_nid AS t\nJOIN [$(copy_db)].dbo.awl_ctl_nid AS c ON c.Tag = t.Tag;\n"
        "SELECT\n    @nid_copy = COUNT_BIG(*)\nFROM [$(copy_db)].dbo.awl_ctl_nid AS c;\nSELECT\n    @nid_twin = COUNT_BIG(*),\n    @qty_distinct_twin = COUNT_BIG(DISTINCT t.Qty)\nFROM [$(control_db)].dbo.awl_ctl_nid AS t;\n"
        "SELECT\n    @qty_distinct_copy = COUNT_BIG(DISTINCT c.Qty)\nFROM [$(copy_db)].dbo.awl_ctl_nid AS c;\n"
        "SELECT\n    @qty_bad = COUNT_BIG(*)\nFROM\n(\n    SELECT\n        c.Qty\n    FROM [$(control_db)].dbo.awl_ctl_nid AS t\n    JOIN [$(copy_db)].dbo.awl_ctl_nid AS c ON c.Tag = t.Tag\n"
        "    GROUP BY\n        c.Qty\n    HAVING\n        COUNT_BIG(DISTINCT t.Qty) <> 1\n) AS x;\n"
        "SELECT\n    @nm_twin = COUNT_BIG(*),\n    @nm_ids_bad = SUM(CASE WHEN t.Id IS NULL OR c.Id IS NULL THEN 1 ELSE 0 END),\n    @nm_qty_changed = SUM(CASE WHEN t.Qty <> c.Qty THEN 1 ELSE 0 END)\n"
        "FROM [$(control_db)].dbo.awl_ctl_nm AS t\nFULL JOIN [$(copy_db)].dbo.awl_ctl_nm AS c ON c.Id = t.Id;\n"
        "SELECT\n    @nm_copy = COUNT_BIG(*)\nFROM [$(copy_db)].dbo.awl_ctl_nm AS c;\n"
        "SELECT\n    @nm_identity_twin = CONVERT(numeric(38, 0), i.last_value)\nFROM [$(control_db)].sys.identity_columns AS i\nWHERE i.object_id = OBJECT_ID(N'[$(control_db)].dbo.awl_ctl_nm');\n"
        "SELECT\n    @nm_identity_copy = CONVERT(numeric(38, 0), i.last_value)\nFROM [$(copy_db)].sys.identity_columns AS i\nWHERE i.object_id = OBJECT_ID(N'[$(copy_db)].dbo.awl_ctl_nm');\n"
        "SELECT\n    @nm_is_identity = COUNT_BIG(*)\nFROM [$(control_db)].sys.columns AS k\nWHERE k.object_id = OBJECT_ID(N'[$(control_db)].dbo.awl_ctl_nm')\nAND   k.name = N'Id'\nAND   k.is_identity = 1;\n"
        "PRINT N'R:nid_rows=' + CONVERT(nvarchar(20), @nid_rows);\nPRINT N'R:nid_copy=' + CONVERT(nvarchar(20), @nid_copy);\nPRINT N'R:nid_twin=' + CONVERT(nvarchar(20), @nid_twin);\n"
        "PRINT N'R:code_changed=' + CONVERT(nvarchar(20), @code_changed);\nPRINT N'R:qty_changed=' + CONVERT(nvarchar(20), @qty_changed);\nPRINT N'R:seen_changed=' + CONVERT(nvarchar(20), @seen_changed);\n"
        "PRINT N'R:qty_bad=' + CONVERT(nvarchar(20), @qty_bad);\nPRINT N'R:qty_distinct_twin=' + CONVERT(nvarchar(20), @qty_distinct_twin);\nPRINT N'R:qty_distinct_copy=' + CONVERT(nvarchar(20), @qty_distinct_copy);\n"
        "PRINT N'R:nm_twin=' + CONVERT(nvarchar(20), @nm_twin);\nPRINT N'R:nm_copy=' + CONVERT(nvarchar(20), @nm_copy);\nPRINT N'R:nm_ids_bad=' + CONVERT(nvarchar(20), @nm_ids_bad);\n"
        "PRINT N'R:nm_qty_changed=' + CONVERT(nvarchar(20), @nm_qty_changed);\nPRINT N'R:nm_identity_twin=' + ISNULL(CONVERT(nvarchar(40), @nm_identity_twin), N'-');\n"
        "PRINT N'R:nm_identity_copy=' + ISNULL(CONVERT(nvarchar(40), @nm_identity_copy), N'-');\nPRINT N'R:nm_is_identity=' + CONVERT(nvarchar(20), @nm_is_identity);\nGO\n"
        # #407: a value that the rounds put above the range of its column goes through the cycle walking, so every changed value of the twin is inside the range of the copy's column.
        "SET NOCOUNT ON;\nDECLARE\n    @code_over bigint,\n    @qty_over bigint,\n    @seen_over bigint;\n"
        "SELECT\n    @code_over = COUNT_BIG(*)\nFROM [$(control_db)].dbo.awl_ctl_nid AS t\nWHERE t.Code > (SELECT MAX(c.Code) FROM [$(copy_db)].dbo.awl_ctl_nid AS c) OR t.Code < 0;\n"
        "SELECT\n    @qty_over = COUNT_BIG(*)\nFROM [$(control_db)].dbo.awl_ctl_nid AS t\nWHERE t.Qty > (SELECT MAX(c.Qty) FROM [$(copy_db)].dbo.awl_ctl_nid AS c) OR t.Qty < 0;\n"
        "SELECT\n    @seen_over = COUNT_BIG(*)\nFROM [$(control_db)].dbo.awl_ctl_nid AS t\nWHERE t.Seen > (SELECT MAX(c.Seen) FROM [$(copy_db)].dbo.awl_ctl_nid AS c) OR t.Seen < (SELECT MIN(c.Seen) FROM [$(copy_db)].dbo.awl_ctl_nid AS c);\n"
        "PRINT N'R:code_over=' + CONVERT(nvarchar(20), @code_over);\nPRINT N'R:qty_over=' + CONVERT(nvarchar(20), @qty_over);\nPRINT N'R:seen_over=' + CONVERT(nvarchar(20), @seen_over);\nGO\n")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_a_delete_table_with_no_identity_member_is_updated_and_a_truncate_table_whose_identity_is_no_member_keeps_its_identity(self):
        self.install_sql_changes_a_delete_table_with_no_identity_member_and_a_truncate_table_with_no_identity_member(INSTALL_SQL)

    def install_sql_changes_a_delete_table_with_no_identity_member_and_a_truncate_table_with_no_identity_member(self, install_sql):
        """#405: after a first install and after a retake, (1) awl_ctl_nid, which the catalog sends to DELETE (a schema-bound view reads it) and which has no identity column, is changed by
        one UPDATE for each of its three member columns: its stage line names that path, and each member column of the twin holds the mapped values (changed, one twin value for each copy
        value, as many distinct values as the copy); (2) awl_ctl_nm, whose identity column is no member, takes TRUNCATE and a rewrite of one member: its rows come back with the copy's own
        ids, its member column is changed, and its next identity value equals the copy's (a table that is not reseeded gives the largest id, 30, and the copy's last value is 40)."""
        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        with tempfile.TemporaryDirectory() as folder:
            checked = os.path.join(folder, "install.sql")
            with open(checked, "w", encoding="utf-8", newline="") as f:
                f.write(real.rstrip("\r\n") + "\n" + self.PATHS_CHECK)

            def one(code, text, label):
                self.assertEqual(code, 0, label + ": the install failed: " + text[:600])
                self.assertNotIn("could not be changed", text, label + ": a group of the twin could not be changed")
                found = {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}
                self.assertRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_nid\] update \(3 members\) \d+ ms\s*$", label + ": the table with no identity member did not take the UPDATE path")
                self.assertNotRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_nid\] (?:work table|truncate|delete|insert)", label + ": the table with no identity member was rewritten")
                self.assertRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_nm\] work table \(1 members\) \d+ ms\s*$", label + ": the table whose identity is no member is not rewritten with one member")
                self.assertRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_nm\] truncate \d+ ms\s*$", label + ": the table whose identity is no member did not take the TRUNCATE path")
                self.assertEqual(found.get("nid_copy"), "30", label + ": the copy's awl_ctl_nid does not hold its 30 rows: " + str(found))
                self.assertEqual((found.get("nid_rows"), found.get("nid_twin")), ("30", "30"), label + ": the twin's awl_ctl_nid does not hold the copy's 30 rows: " + str(found))
                for name in ("code_changed", "qty_changed", "seen_changed"):
                    self.assertGreater(int(found.get(name, 0)), 0, label + ": a member column of awl_ctl_nid is not changed in the twin (" + name + "): " + str(found))
                self.assertEqual(found.get("qty_bad"), "0", label + ": one value of Qty of the copy has more than one value in the twin: " + str(found))
                for name in ("code_over", "qty_over", "seen_over"):
                    self.assertEqual(found.get(name), "0", label + ": a changed value of awl_ctl_nid is outside the range of its column in the copy, so the cycle walking did not run (" + name + "): " + str(found))
                self.assertEqual(found.get("qty_distinct_twin"), found.get("qty_distinct_copy"), label + ": the mapping of Qty is not one to one: " + str(found))
                self.assertEqual(found.get("nm_twin"), found.get("nm_copy"), label + ": the twin's awl_ctl_nm does not hold the copy's rows: " + str(found))
                self.assertEqual(found.get("nm_copy"), "30", label + ": the copy's awl_ctl_nm does not hold its 30 rows: " + str(found))
                self.assertEqual(found.get("nm_ids_bad"), "0", label + ": the ids of the twin's awl_ctl_nm are not the copy's: " + str(found))
                self.assertGreater(int(found.get("nm_qty_changed", 0)), 0, label + ": the member column of awl_ctl_nm is not changed in the twin: " + str(found))
                self.assertEqual(found.get("nm_is_identity"), "1", label + ": the Id of the twin's awl_ctl_nm has lost its IDENTITY property: " + str(found))
                self.assertEqual(found.get("nm_identity_copy"), "40", label + ": the copy's awl_ctl_nm has not the last identity value 40, so the case proves nothing: " + str(found))
                self.assertEqual(found.get("nm_identity_twin"), found.get("nm_identity_copy"), label + ": the next identity value of the twin's awl_ctl_nm is not the copy's: " + str(found))
            try:
                code, text = live_admin(use + self.TWIN_PATHS)
                self.assertEqual(code, 0, text[:300])
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "first install")
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "retake")
            finally:
                live_admin(use + self.TWIN_PATHS_DROP)
                code, text = self.run_install_sql(retake=1)
                self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    # #407: a table with sparse columns and a column set, and a declared key to a member table, so that the two tables are one unit. The sparse columns are strings and a decimal, so
    # none is a member and each keeps its own value; Tag is the unique key that pairs a row of the twin with its row of the copy. The rewrite leaves the column set out of its lists (an
    # INSERT that names the column set and a sparse column of it fails with Msg 360), and the sparse columns stay in them.
    TWIN_COLSET = ("CREATE TABLE dbo.awl_ctl_csp (Id integer NOT NULL PRIMARY KEY, Label nvarchar(20) NOT NULL);\n"
                   "CREATE TABLE dbo.awl_ctl_cs (Id integer NOT NULL PRIMARY KEY, Tag nvarchar(10) NOT NULL UNIQUE, ParentId integer NOT NULL CONSTRAINT FK_awl_ctl_cs FOREIGN KEY REFERENCES dbo.awl_ctl_csp (Id), "
                   "Note nvarchar(20) SPARSE NULL, Price decimal(9, 2) SPARSE NULL, Everything xml COLUMN_SET FOR ALL_SPARSE_COLUMNS NULL);\nGO\n"
                   "INSERT dbo.awl_ctl_csp (Id, Label) VALUES (5, N'a'), (9, N'b'), (14, N'c');\n"
                   "INSERT dbo.awl_ctl_cs (Id, Tag, ParentId, Note, Price) VALUES (21, N'x1', 5, N'first', 1.50), (22, N'x2', 9, NULL, 2.25), (23, N'x3', 14, N'third', NULL), (24, N'x4', 5, NULL, NULL);\nGO\n")
    TWIN_COLSET_DROP = "DROP TABLE IF EXISTS dbo.awl_ctl_cs;\nDROP TABLE IF EXISTS dbo.awl_ctl_csp;\nGO\n"
    COLSET_CHECK = (
        "GO\nSET NOCOUNT ON;\nDECLARE\n    @cs_copy bigint,\n    @cs_twin bigint,\n    @cs_sparse_bad bigint,\n    @cs_sparse_filled bigint,\n    @cs_parent_changed bigint,\n    @cs_joined bigint,\n    @csp_changed bigint;\n"
        "SELECT\n    @cs_copy = COUNT_BIG(*)\nFROM [$(copy_db)].dbo.awl_ctl_cs AS c;\n"
        "SELECT\n    @cs_twin = COUNT_BIG(*),\n    @cs_sparse_bad = SUM(CASE WHEN (t.Note = c.Note OR (t.Note IS NULL AND c.Note IS NULL)) AND (t.Price = c.Price OR (t.Price IS NULL AND c.Price IS NULL)) THEN 0 ELSE 1 END),\n"
        "    @cs_sparse_filled = SUM(CASE WHEN t.Note IS NOT NULL OR t.Price IS NOT NULL THEN 1 ELSE 0 END),\n    @cs_parent_changed = SUM(CASE WHEN t.ParentId <> c.ParentId THEN 1 ELSE 0 END)\n"
        "FROM [$(control_db)].dbo.awl_ctl_cs AS t\nJOIN [$(copy_db)].dbo.awl_ctl_cs AS c ON c.Tag = t.Tag;\n"
        "SELECT\n    @cs_joined = COUNT_BIG(*)\nFROM [$(control_db)].dbo.awl_ctl_cs AS t\nJOIN [$(control_db)].dbo.awl_ctl_csp AS p ON p.Id = t.ParentId;\n"
        "SELECT\n    @csp_changed = COUNT_BIG(*)\nFROM [$(control_db)].dbo.awl_ctl_csp AS t\nWHERE NOT EXISTS (SELECT 1/0 FROM [$(copy_db)].dbo.awl_ctl_csp AS c WHERE c.Id = t.Id);\n"
        "PRINT N'R:cs_copy=' + CONVERT(nvarchar(20), @cs_copy);\nPRINT N'R:cs_twin=' + CONVERT(nvarchar(20), @cs_twin);\nPRINT N'R:cs_sparse_bad=' + CONVERT(nvarchar(20), @cs_sparse_bad);\n"
        "PRINT N'R:cs_sparse_filled=' + CONVERT(nvarchar(20), @cs_sparse_filled);\nPRINT N'R:cs_parent_changed=' + CONVERT(nvarchar(20), @cs_parent_changed);\n"
        "PRINT N'R:cs_joined=' + CONVERT(nvarchar(20), @cs_joined);\nPRINT N'R:csp_changed=' + CONVERT(nvarchar(20), @csp_changed);\nGO\n")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_a_table_with_a_sparse_column_set_is_changed_in_its_unit_and_keeps_its_sparse_values(self):
        self.install_sql_changes_a_table_with_a_sparse_column_set(INSTALL_SQL)

    def install_sql_changes_a_table_with_a_sparse_column_set(self, install_sql):
        """#407: a table with sparse columns, a column set and a declared key to a member table is one unit with that table. After a first install and after a retake its unit commits (no
        group is left out), its member values are mapped (its key column changes and still joins the twin's parent table, which holds other ids than the copy's), and every sparse value of the twin
        equals the copy's, row for row through the unique Tag."""
        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        with tempfile.TemporaryDirectory() as folder:
            checked = os.path.join(folder, "install.sql")
            with open(checked, "w", encoding="utf-8", newline="") as f:
                f.write(real.rstrip("\r\n") + "\n" + self.COLSET_CHECK)

            def one(code, text, label):
                self.assertEqual(code, 0, label + ": the install failed: " + text[:600])
                self.assertNotIn("could not be changed", text, label + ": a group of the twin could not be changed (the unit of the table with the column set was left out): " + text[:600])
                found = {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}
                self.assertRegex(text, r"(?m)^Twin build: unit \d+ commit \d+ ms\s*$", label + ": no unit committed")
                self.assertEqual((found.get("cs_copy"), found.get("cs_twin")), ("4", "4"), label + ": the twin's awl_ctl_cs does not hold the copy's 4 rows: " + str(found))
                self.assertEqual(found.get("cs_sparse_bad"), "0", label + ": a sparse value of the twin is not the copy's: " + str(found))
                self.assertEqual(found.get("cs_sparse_filled"), "3", label + ": the twin holds " + str(found.get("cs_sparse_filled")) + " rows with a sparse value, not the copy's 3: " + str(found))
                self.assertGreater(int(found.get("cs_parent_changed", 0)), 0, label + ": the key column of the table with the column set is not mapped in the twin: " + str(found))
                self.assertEqual(found.get("cs_joined"), "4", label + ": a row of the table with the column set does not join its parent in the twin: " + str(found))
                self.assertGreater(int(found.get("csp_changed", 0)), 0, label + ": the ids of the parent table of the table with the column set are not changed: " + str(found))
            try:
                code, text = live_admin(use + self.TWIN_COLSET)
                self.assertEqual(code, 0, text[:300])
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "first install")
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "retake")
            finally:
                live_admin(use + self.TWIN_COLSET_DROP)
                code, text = self.run_install_sql(retake=1)
                self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    # #407: a table with a period (PERIOD FOR SYSTEM_TIME over two GENERATED ALWAYS columns), system versioning off, an integer member (Qty) and a declared key to another table, so that its
    # key column and the key column that it references are members of one group. The rows go in with a delay between two inserts, so the period start values of the copy are not all the same.
    TWIN_GENERATED = ("CREATE TABLE dbo.awl_ctl_genp (Id integer NOT NULL PRIMARY KEY, Label nvarchar(20) NOT NULL);\n"
                      "CREATE TABLE dbo.awl_ctl_gen (Id integer NOT NULL PRIMARY KEY, Tag nvarchar(10) NOT NULL UNIQUE, ParentId integer NOT NULL CONSTRAINT FK_awl_ctl_gen FOREIGN KEY REFERENCES dbo.awl_ctl_genp (Id), "
                      "Qty integer NOT NULL, ValidFrom datetime2(7) GENERATED ALWAYS AS ROW START NOT NULL, ValidTo datetime2(7) GENERATED ALWAYS AS ROW END NOT NULL, PERIOD FOR SYSTEM_TIME (ValidFrom, ValidTo));\nGO\n"
                      "INSERT dbo.awl_ctl_genp (Id, Label) VALUES (3, N'a'), (8, N'b'), (13, N'c');\n"
                      "INSERT dbo.awl_ctl_gen (Id, Tag, ParentId, Qty) VALUES (31, N'g1', 3, 100);\n"
                      "WAITFOR DELAY '00:00:00.100';\n"
                      "INSERT dbo.awl_ctl_gen (Id, Tag, ParentId, Qty) VALUES (32, N'g2', 8, 200), (33, N'g3', 13, 300);\nGO\n")
    TWIN_GENERATED_DROP = "DROP TABLE IF EXISTS dbo.awl_ctl_gen;\nDROP TABLE IF EXISTS dbo.awl_ctl_genp;\nGO\n"
    GENERATED_CHECK = (
        "GO\nSET NOCOUNT ON;\nDECLARE\n    @ga_copy bigint,\n    @ga_starts bigint,\n    @ga_twin bigint,\n    @ga_period_bad bigint,\n    @ga_value_bad bigint,\n    @gap_bad bigint;\n"
        "SELECT\n    @ga_copy = COUNT_BIG(*),\n    @ga_starts = COUNT_BIG(DISTINCT c.ValidFrom)\nFROM [$(copy_db)].dbo.awl_ctl_gen AS c;\n"
        "SELECT\n    @ga_twin = COUNT_BIG(*),\n    @ga_period_bad = SUM(CASE WHEN t.ValidFrom = c.ValidFrom AND t.ValidTo = c.ValidTo THEN 0 ELSE 1 END),\n"
        "    @ga_value_bad = SUM(CASE WHEN t.Id = c.Id AND t.ParentId = c.ParentId AND t.Qty = c.Qty THEN 0 ELSE 1 END)\n"
        "FROM [$(control_db)].dbo.awl_ctl_gen AS t\nJOIN [$(copy_db)].dbo.awl_ctl_gen AS c ON c.Tag = t.Tag;\n"
        "SELECT\n    @gap_bad = COUNT_BIG(*)\nFROM [$(control_db)].dbo.awl_ctl_genp AS t\nWHERE NOT EXISTS (SELECT 1/0 FROM [$(copy_db)].dbo.awl_ctl_genp AS c WHERE c.Id = t.Id AND c.Label = t.Label);\n"
        "PRINT N'R:ga_copy=' + CONVERT(nvarchar(20), @ga_copy);\nPRINT N'R:ga_starts=' + CONVERT(nvarchar(20), @ga_starts);\nPRINT N'R:ga_twin=' + CONVERT(nvarchar(20), @ga_twin);\n"
        "PRINT N'R:ga_period_bad=' + CONVERT(nvarchar(20), @ga_period_bad);\nPRINT N'R:ga_value_bad=' + CONVERT(nvarchar(20), @ga_value_bad);\nPRINT N'R:gap_bad=' + CONVERT(nvarchar(20), @gap_bad);\nGO\n")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_a_table_with_a_generated_always_column_is_left_out_of_the_change_and_keeps_its_period_values(self):
        self.install_sql_leaves_out_a_table_with_a_generated_always_column(INSTALL_SQL)

    def install_sql_leaves_out_a_table_with_a_generated_always_column(self, install_sql):
        """#407: a table with a period (two GENERATED ALWAYS columns, system versioning off), an integer member and a declared key to another table is left out of the change stage, as a temporal
        table is. After a first install and after a retake the `columns left out` line names its integer member and its key column with the reason of the rule, and the key column that the key
        references with the reason of its group, no line of the build names the table (no rewrite, no update), its rows are the copy's (the period start and end values of each row too, and the
        copy's start values are not all one value), the other table's rows are the copy's, the install exits 0 and no group could not be changed, and the other tables of the copy are still changed."""
        with open(install_sql, encoding="utf-8", newline="") as f:
            real = f.read()
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        with tempfile.TemporaryDirectory() as folder:
            checked = os.path.join(folder, "install.sql")
            with open(checked, "w", encoding="utf-8", newline="") as f:
                f.write(real.rstrip("\r\n") + "\n" + self.GENERATED_CHECK)

            def one(code, text, label):
                self.assertEqual(code, 0, label + ": the install failed: " + text[:600])
                self.assertNotIn("could not be changed", text, label + ": a group of the twin could not be changed (the rewrite met the period columns): " + text[:600])
                found = {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}
                left = re.search(r"(?m)^fix-test twin: columns left out: \d+: (.*)$", text)
                self.assertIsNotNone(left, label + ": the install prints no columns left out line: " + text[-600:])
                reason = "a column of a table with a GENERATED ALWAYS column"
                for column in ("dbo.awl_ctl_gen.Qty", "dbo.awl_ctl_gen.ParentId"):
                    self.assertIn(column + " (" + reason + ")", left.group(1), label + ": the member column " + column + " is not left out with the reason of the rule: " + left.group(1)[:600])
                self.assertIn("dbo.awl_ctl_genp.Id (a member of its group of foreign keys is left out)", left.group(1), label + ": the key column that the key of the table references is not left out with its group: " + left.group(1)[:600])
                self.assertNotRegex(text, r"(?m)^Twin build: table \[dbo\]\.\[awl_ctl_gen\]", label + ": the table with the period was rewritten or updated")
                self.assertEqual(found.get("ga_copy"), "3", label + ": the copy's awl_ctl_gen does not hold its 3 rows: " + str(found))
                self.assertGreater(int(found.get("ga_starts", 0)), 1, label + ": the period start values of the copy's awl_ctl_gen are all one value, so the case proves nothing: " + str(found))
                self.assertEqual(found.get("ga_twin"), "3", label + ": the twin's awl_ctl_gen does not hold the copy's 3 rows: " + str(found))
                self.assertEqual(found.get("ga_period_bad"), "0", label + ": a period start or end value of the twin is not the copy's: " + str(found))
                self.assertEqual(found.get("ga_value_bad"), "0", label + ": a value of the twin's awl_ctl_gen is not the copy's: " + str(found))
                self.assertEqual(found.get("gap_bad"), "0", label + ": the twin's awl_ctl_genp is not the copy's: " + str(found))
                changed = re.search(r"(?m)^fix-test twin: columns changed: (\d+) in", text)
                self.assertIsNotNone(changed, label + ": the install prints no columns changed line")
                self.assertGreater(int(changed.group(1)), 0, label + ": no column of the copy is changed, so the rule left out more than the table: " + changed.group(0))
            try:
                code, text = live_admin(use + self.TWIN_GENERATED)
                self.assertEqual(code, 0, text[:300])
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "first install")
                code, text = self.run_install_sql(checked, retake=1)
                one(code, text, "retake")
            finally:
                live_admin(use + self.TWIN_GENERATED_DROP)
                code, text = self.run_install_sql(retake=1)
                self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    def twin_with_modules(self, install_sql, body):
        """Makes the two tables of TWIN_TABLES and the modules of TWIN_MODULES in the copy, installs with the snapshot taken again, calls body, and puts the copy and the
        twin back, the modules first (#395)."""
        db = SETTINGS["database"]
        use = f"USE [{db}];\nGO\n"
        try:
            code, text = live_admin(use + TWIN_TABLES + TWIN_MODULES)
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql, retake=1)
            body(code, text)
        finally:
            live_admin(use + "DROP FUNCTION IF EXISTS dbo.awl_ctl_f1;\nDROP VIEW IF EXISTS dbo.awl_ctl_v3;\nDROP VIEW IF EXISTS dbo.awl_ctl_v2;\nDROP VIEW IF EXISTS dbo.awl_ctl_v1;\n"
                       "DROP TABLE IF EXISTS dbo.awl_ctl_child;\nDROP TABLE IF EXISTS dbo.awl_ctl_parent;\nGO\n")
            code, text = self.run_install_sql(retake=1)
            self.assertEqual(code, 0, "the clean install failed: " + text[:600])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_an_identity_table_under_an_indexed_view_changed_in_the_twin_keeps_its_indexes_and_its_views(self):
        self.install_sql_keeps_an_identity_table_under_an_indexed_view(INSTALL_SQL)

    def install_sql_keeps_an_identity_table_under_an_indexed_view(self, install_sql):
        """#395: a table with an identity primary key under an indexed view WITH SCHEMABINDING (and a view on that view, a view that reads it WITH (NOEXPAND) and a function) is
        changed in the twin as it is: the ids are changed and distinct, the table keeps its IDENTITY property, and the indexed view keeps its index in the twin and the other
        three modules are there."""
        def body(code, text):
            self.assertEqual(code, 0, "the install failed: " + text[:600])
            v = twin_values(twin_change_sql() + twin_modules_sql())
            left = " | ".join(line.strip() for line in text.splitlines() if "could not be changed" in line)
            self.assertEqual(v["identity"], "1", "the Id of the identity table under the view has lost its IDENTITY property in the twin: " + left[:500])
            self.assertEqual(v["distinct"], v["rows"], "the Ids of the twin are not unique")
            self.assertGreater(int(v["ids_changed"]), 0, "no Id of the identity table under the view is changed in the twin (the group was left out: " + left[:500] + ")")
            self.assertEqual(v["copy_indexes"], "1", "the view has no index in the copy, so the case proves nothing")
            self.assertEqual(v["twin_indexes"], "1", "the view has lost its index in the twin")
            self.assertEqual(v["bound"], "4", "the view, the nested view, the view that reads it WITH (NOEXPAND) and the function are not all there WITH SCHEMABINDING in the twin")
            self.assertEqual(v["nested"], "1", "the nested view is not schema-bound on the view in the twin")
            self.assertEqual((v["v3_copy"], v["v3_twin"]), ("1", "1"), "the view that reads the view WITH (NOEXPAND) is not in both the copy and the twin")
            self.assertNotIn("could not be changed", text, "a group of the twin could not be changed")
        self.twin_with_modules(install_sql, body)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_a_variant_that_hints_an_index_or_a_view_of_an_identity_table_counts_after_a_retake(self):
        self.install_sql_counts_hinted_variants_of_an_identity_table_after_a_retake(INSTALL_SQL)

    def install_sql_counts_hinted_variants_of_an_identity_table_after_a_retake(self, install_sql):
        """#395: an index made in the copy on an identity table after the install is in the twin after an install with retake_snapshot=1, and so are the indexed view over the
        table and its index. A variant that hints the new index, a variant with NOEXPAND on the view, a variant with NOEXPAND and the view's index and a plain variant all match
        on the copy and on the twin, so each is counted and none is uncontrolled. The original reads Id and Name, and only Id is permuted, so the witness does not match the
        original on the twin and the control is not vacuous."""
        def body(code, text):
            self.assertEqual(code, 0, "the first install failed: " + text[:600])
            self.control_admin(SETTINGS["database"], "CREATE INDEX ix_awl_ctl_name ON dbo.awl_ctl_parent (Name);")
            code, text = self.run_install_sql(install_sql, retake=1)
            self.assertEqual(code, 0, "the install with retake_snapshot=1 failed: " + text[:600])
            self.assertNotIn("could not be changed", text, "a group of the twin could not be changed")
            base = "SELECT p.Id, p.Name FROM dbo.awl_ctl_parent AS p{p} JOIN dbo.awl_ctl_v1 AS v{v} ON v.Id = p.Id WHERE {w};"
            out = self.control_run([
                {"variant_id": 1, "variant_name": "original", "variant_sql": base.format(p="", v="", w="p.Id <= 20")},
                {"variant_id": 2, "variant_name": "index hint", "variant_sql": base.format(p=" WITH (INDEX (ix_awl_ctl_name))", v="", w="p.Id <= 20")},
                {"variant_id": 3, "variant_name": "noexpand", "variant_sql": base.format(p="", v=" WITH (NOEXPAND)", w="p.Id <= 20")},
                {"variant_id": 4, "variant_name": "noexpand and index", "variant_sql": base.format(p="", v=" WITH (NOEXPAND, INDEX (IX_awl_ctl_v1))", w="p.Id <= 20")},
                {"variant_id": 5, "variant_name": "plain", "variant_sql": base.format(p="", v="", w="20 >= p.Id")}])
            self.assertEqual(out["status"], "ok", out["reasons"])
            self.assertEqual(out["matching"], [2, 3, 4, 5], out["reasons"])
            self.assertFalse(any("uncontrolled" in r or "not counted" in r for r in out["reasons"]), out["reasons"])
            self.assertNotIn(fix_test.VACUOUS_REASON, out["reasons"], "the control is vacuous")
            self.assertNotIn(fix_test.TWIN_NO_ROWS_REASON, out["reasons"], "the original returns no rows on the twin")
        self.twin_with_modules(install_sql, body)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_twin_holds_no_agents_and_their_login_cannot_reach_it(self):
        self.install_sql_leaves_no_agents_in_the_twin(INSTALL_SQL)

    def install_sql_leaves_no_agents_in_the_twin(self, install_sql):
        """#395: the agents' user and the members of it are not in the twin, the agents' login has no access to it, and fix_test has its user there."""
        t = twin_name()
        code, text = self.run_install_sql(install_sql, retake=1)
        self.assertEqual(code, 0, "the install failed: " + text[:600])
        v = twin_values(twin_print("agents", f"(SELECT COUNT_BIG(*) FROM [{t}].sys.database_principals AS p WHERE p.name = N'awl_agents')")
                        + twin_print("fixtest", f"(SELECT COUNT_BIG(*) FROM [{t}].sys.database_principals AS p WHERE p.name = N'fix_test')")
                        + "EXECUTE AS LOGIN = N'awl_agents';\n" + twin_print("access", f"ISNULL(HAS_DBACCESS(N'{t}'), -1)") + "REVERT;\n")
        self.assertEqual(v["agents"], "0", "the agents' user is in the twin")
        self.assertEqual(v["fixtest"], "1", "fix_test has no user in the twin")
        self.assertEqual(v["access"], "0", "the agents' login has access to the twin")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_install_stops_at_a_database_of_the_name_that_it_did_not_make(self):
        self.install_sql_refuses_a_stranger_database(INSTALL_SQL)

    def install_sql_refuses_a_stranger_database(self, install_sql):
        """#395: a database named control_db that lacks the marker is not restored over. The install stops with 50016 and the database is as it was."""
        stranger = twin_name() + "Stranger"
        try:
            code, text = self.run_install_sql(INSTALL_SQL, retake=1)
            self.assertEqual(code, 0, "the first install failed: " + text[:600])
            code, text = live_admin(f"DROP DATABASE IF EXISTS [{stranger}];\nGO\nCREATE DATABASE [{stranger}];\nGO\nUSE [{stranger}];\nGO\n"
                                    "CREATE TABLE dbo.keepme (x integer NOT NULL);\nINSERT dbo.keepme (x) VALUES (7);\nGO\n")
            self.assertEqual(code, 0, text[:300])
            code, text = self.run_install_sql(install_sql, retake=1, control_db=stranger)
            self.assertNotEqual(code, 0, "the install went on over a database that it did not make")
            self.assertIn("50016", text)
            self.assertIn("was not changed", text, "the text of 50016 does not say that the database of that name was not changed")
            self.assertIn("stays refused until an install ends cleanly", text, "the text of 50016 does not say that the step stays refused until an install ends cleanly")
            v = twin_values(twin_print("kept", f"(SELECT COUNT_BIG(*) FROM [{stranger}].dbo.keepme)"))
            self.assertEqual(v["kept"], "1", "the database that the install did not make was changed")
        finally:
            live_admin(f"IF DB_ID(N'{stranger}') IS NOT NULL ALTER DATABASE [{stranger}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE;\nGO\n"
                       f"DROP DATABASE IF EXISTS [{stranger}];\nGO\n")

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_install_and_the_step_run_on_a_copy_at_level_100_and_leave_the_level(self):
        """Issue 399: a copy at compatibility level 100 (the level that the StackOverflow2013 download attaches at) takes the install, and the step runs on it. Both end
        cleanly, and the copy and the twin are still at 100 after them. The copy is set back to its own level."""
        copy, t = SETTINGS["database"], twin_name()
        level = lambda name: f"(SELECT d.compatibility_level FROM sys.databases AS d WHERE d.name = N'{name}')"
        original = twin_values(twin_print("level", level(copy)))["level"]

        def body(code, text):
            self.assertEqual(code, 0, "the first install failed: " + text[:600])
            try:
                code, text = live_admin(f"ALTER DATABASE [{copy}] SET COMPATIBILITY_LEVEL = 100;\nGO\n")
                self.assertEqual(code, 0, text[:300])
                code, text = self.run_install_sql(INSTALL_SQL, retake=1)
                self.assertEqual(code, 0, "the install at level 100 failed: " + text[:900])
                self.assertNotIn("Msg 102", text)
                self.assertNotIn("Msg 156", text)
                v = twin_values(twin_print("copy", level(copy)) + twin_print("twin", level(t)))
                self.assertEqual((v["copy"], v["twin"]), ("100", "100"), "the install changed the level of the copy or the twin")
                base = "SELECT p.Id, p.Name FROM dbo.awl_ctl_parent AS p WHERE {w};"
                out = self.control_run([{"variant_id": 1, "variant_name": "original", "variant_sql": base.format(w="p.Id <= 20")},
                                        {"variant_id": 2, "variant_name": "plain", "variant_sql": base.format(w="20 >= p.Id")}])
                self.assertEqual(out["status"], "ok", out["reasons"])
                self.assertEqual(out["matching"], [2], out["reasons"])
                v = twin_values(twin_print("copy", level(copy)) + twin_print("twin", level(t)))
                self.assertEqual((v["copy"], v["twin"]), ("100", "100"), "the step changed the level of the copy or the twin")
            finally:
                # The restore is checked in its own subtest, so a failed restore is reported next to a failure of the body, and alone when the body passed.
                restored = live_admin(restore_level_sql(copy, original))
                with self.subTest("the restore of the level"):
                    self.assertEqual(restored[0], 0, "the copy was not put back to level " + original + ": " + restored[1][:300])
        self.twin_with_modules(INSTALL_SQL, body)

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_the_catalog_select_with_for_xml_path_gives_the_text_of_the_one_with_within_group(self):
        """Issues 399 and 401: the old catalog SELECT (STRING_AGG ... WITHIN GROUP, kept as text above) and fix_test.CATALOG_SELECT give the same rows, value for
        value as bytes (a compare in a binary collation pads a trailing space and does not see it), over the copy and a table of its own with a column name and
        a string partition boundary that hold an ampersand, a less-than, a greater-than, a carriage return, a line feed, a tab, quotes, brackets and letters
        that are not ASCII (made with NCHAR), and a boundary that ends in a space. The old text does not compile at level 100 (the level that the StackOverflow2013 download
        attaches at), so the case sets the copy to 160 for the compare and puts it back to the level that it read."""
        copy = SETTINGS["database"]
        level = twin_values(twin_print("level", f"(SELECT d.compatibility_level FROM sys.databases AS d WHERE d.name = N'{copy}')"))["level"]
        make = ("USE [" + copy + "];\nGO\nSET QUOTED_IDENTIFIER ON;\nDECLARE\n"
                "    @b1 nvarchar(60) = CONCAT(N'b&<>', NCHAR(13), NCHAR(9), NCHAR(233), N'q'),\n"
                "    @b2 nvarchar(60) = CONCAT(N'c\"', N'''', N'[]', NCHAR(10), NCHAR(960)),\n"
                "    @b3 nvarchar(60) = N'dz ',\n"
                "    @c1 sysname = CONCAT(N'a&b<c>', NCHAR(13), NCHAR(10), NCHAR(9), N'\"''[]', NCHAR(233)),\n"
                "    @c2 sysname = CONCAT(N'c2 ', NCHAR(960), N']x'),\n"
                "    @t sysname = N'awl_xml_&<t>',\n    @sql nvarchar(max);\n"
                "SELECT @sql = N'CREATE PARTITION FUNCTION awl_xml_pf (nvarchar(60)) AS RANGE RIGHT FOR VALUES (N' + QUOTENAME(@b1, N'''') + N', N' + QUOTENAME(@b2, N'''') + N', N' + QUOTENAME(@b3, N'''') + N');';\n"
                "EXECUTE sys.sp_executesql @sql;\n"
                "SELECT @sql = N'CREATE TABLE dbo.' + QUOTENAME(@t) + N' (' + QUOTENAME(@c1) + N' integer NOT NULL, ' + QUOTENAME(@c2) + N' integer NULL);';\n"
                "EXECUTE sys.sp_executesql @sql;\nGO\n")
        compare = ("USE [" + copy + "];\nGO\nSET QUOTED_IDENTIFIER ON;\nSET NOCOUNT ON;\n"
                   "SELECT s.* INTO #old FROM\n(\n" + OLD_CATALOG_SELECT + "\n) AS s;\n"
                   "SELECT s.* INTO #new FROM\n(\n" + fix_test.CATALOG_SELECT + "\n) AS s;\n"
                   "SELECT CONCAT(N'R:rows=', COUNT_BIG(*)) FROM #new AS n;\n"
                   "SELECT CONCAT(N'R:bad=', COUNT_BIG(*)) FROM #old AS o FULL JOIN #new AS n ON n.kind = o.kind AND ISNULL(n.schema_name, N'') = ISNULL(o.schema_name, N'')\n"
                   "  AND n.object_name COLLATE Latin1_General_100_BIN2 = o.object_name COLLATE Latin1_General_100_BIN2 AND ISNULL(n.object_id, 0) = ISNULL(o.object_id, 0)\n"
                   "WHERE o.kind IS NULL OR n.kind IS NULL OR (o.value IS NULL AND n.value IS NOT NULL) OR (o.value IS NOT NULL AND n.value IS NULL)\n"
                   "   OR CONVERT(varbinary(max), o.value) <> CONVERT(varbinary(max), n.value) OR DATALENGTH(o.value) <> DATALENGTH(n.value);\n"
                   "SELECT CONCAT(N'R:column=', COUNT_BIG(*)) FROM #new AS n WHERE n.kind = N'columns' AND n.object_name = N'awl_xml_&<t>' AND CHARINDEX(N'&', n.value) > 0 "
                   "AND CHARINDEX(NCHAR(13), n.value) > 0 AND CHARINDEX(NCHAR(9), n.value) > 0 AND CHARINDEX(NCHAR(960), n.value) > 0;\n"
                   "SELECT CONCAT(N'R:boundary=', COUNT_BIG(*)) FROM #new AS n WHERE n.kind = N'partition_function' AND n.object_name = N'awl_xml_pf' "
                   "AND CHARINDEX(CONCAT(N'b&<>', NCHAR(13), NCHAR(9), NCHAR(233), N'q', N','), n.value) > 0;\n"
                   "SELECT CONCAT(N'R:trailing=', COUNT_BIG(*)) FROM #old AS o WHERE o.kind = N'partition_function' AND o.object_name = N'awl_xml_pf' "
                   "AND UNICODE(RIGHT(o.value, 1)) = 32;\n"
                   "GO\n")
        try:
            code, text = live_admin(f"ALTER DATABASE [{copy}] SET COMPATIBILITY_LEVEL = 160;\nGO\n")
            self.assertEqual(code, 0, "the copy was not set to level 160: " + text[:300])
            code, text = live_admin(make)
            self.assertEqual(code, 0, "the table of the case was not made: " + text[:600])
            code, text = live_admin(compare)
            self.assertEqual(code, 0, "the compare failed: " + text[:900])
            v = {m.group(1): m.group(2).strip() for m in re.finditer(r"^R:(\w+)=(.*)$", text, re.M)}
            self.assertGreater(int(v["rows"]), 0)
            self.assertEqual(v["bad"], "0", "the two catalog texts differ in some row")
            self.assertEqual(v["column"], "1", "the column list of the table with the special characters does not hold them")
            self.assertEqual(v["boundary"], "1", "the boundary values of the partition function do not hold the special characters")
            self.assertEqual(v["trailing"], "1", "the last boundary value of the partition function does not end in a space in the old text, so the byte compare has none to see")
        finally:
            live_admin("USE [" + copy + "];\nGO\nIF OBJECT_ID(N'dbo.[awl_xml_&<t>]') IS NOT NULL DROP TABLE dbo.[awl_xml_&<t>];\nGO\n"
                       "IF EXISTS (SELECT 1/0 FROM sys.partition_functions AS pf WHERE pf.name = N'awl_xml_pf') DROP PARTITION FUNCTION awl_xml_pf;\nGO\n")
            # The restore is checked in its own subtest, so a failed restore is reported next to a failure of the body, and alone when the body passed.
            restored = live_admin(restore_level_sql(copy, level))
            with self.subTest("the restore of the level"):
                self.assertEqual(restored[0], 0, "the copy was not put back to level " + level + ": " + restored[1][:300])

    @unittest.skipIf(not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), TWIN_NEEDS)
    def test_a_rerun_over_the_twin_that_the_install_made_passes_and_leaves_it(self):
        code, text = self.run_install_sql(retake=1)
        self.assertEqual(code, 0, "the first install failed: " + text[:600])
        self.assert_twin_stage_lines(text)
        code, text = self.run_install_sql(retake=0)
        self.assertEqual(code, 0, "the rerun over the twin failed: " + text[:600])
        self.assertIn("left as it is", text)
        code, text = self.run_install_sql(retake=1)
        self.assertEqual(code, 0, "the retake over the twin failed: " + text[:600])
        self.assertIn("built in", text)
        self.assert_twin_stage_lines(text)


# #391, part 2a: the compare of the catalog before the variants. A live case that changes the copy and then runs the step would be refused by it,
# so the step is given a snapshot that the admin takes just before each batch of checks, as fix_test sees the copy (the snapshot that the install
# takes is the admin's view). The cases of the compare switch it off: they take the snapshot themselves.
LEGACY_RETAKE = [True]


def retake_as_fix_test():
    """The T-SQL that the admin runs to take the snapshot as fix_test sees the copy, with the SELECT of the step as it is now (a plant changes it)."""
    return (
    "SET NOCOUNT ON;\nSET QUOTED_IDENTIFIER ON;\nSET ARITHABORT ON;\n"
    "IF OBJECT_ID(N'master.dbo.fix_test_copy_catalog', N'U') IS NOT NULL AND USER_ID(N'fix_test') IS NOT NULL\nBEGIN\n    BEGIN TRY\n"
    "        DECLARE @d datetime = (SELECT d.create_date FROM sys.databases AS d WHERE d.database_id = DB_ID());\n"
    "        EXECUTE AS USER = N'fix_test';\n        SELECT s.* INTO #awl_snapshot FROM (\n" + fix_test.CATALOG_SELECT + "\n        ) AS s;\n        REVERT;\n"
    "        DELETE c FROM master.dbo.fix_test_copy_catalog AS c WHERE c.copy_name = DB_NAME();\n"
    "        INSERT master.dbo.fix_test_copy_catalog (copy_name, copy_create_date, kind, schema_name, object_name, object_type, object_id, create_date, value)\n"
    "        SELECT DB_NAME(), @d, s.kind, s.schema_name, s.object_name, s.object_type, s.object_id, s.create_date, s.value FROM #awl_snapshot AS s;\n"
    "    END TRY\n    BEGIN CATCH\n        REVERT;\n    END CATCH;\nEND;\nGO\n")


if SETTINGS is not None and os.environ.get("FIX_TEST_ADMIN_SQLCMD"):
    _CALL_SQLCMD_OF_THE_STEP = fix_test.call_sqlcmd

    def call_sqlcmd_after_a_retake(batch, settings, password):
        if LEGACY_RETAKE[0] and "INTO #fix_test_checks" in batch and settings.get("database") == SETTINGS["database"]:
            live_admin(f"USE [{SETTINGS['database']}];\nGO\n" + retake_as_fix_test())
        return _CALL_SQLCMD_OF_THE_STEP(batch, settings, password)

    fix_test.call_sqlcmd = call_sqlcmd_after_a_retake

CATALOG_DROP = ("DROP VIEW IF EXISTS dbo.awl_cat_v;\nDROP PROCEDURE IF EXISTS dbo.awl_cat_p;\nDROP TABLE IF EXISTS dbo.awl_cat_t;\nDROP TABLE IF EXISTS dbo.awl_cat_e;\nDROP TABLE IF EXISTS dbo.awl_cat_sw;\nDROP TABLE IF EXISTS dbo.awl_cat_out;\nDROP TABLE IF EXISTS dbo.awl_cat_k;\nDROP TRIGGER IF EXISTS awl_cat_trg ON DATABASE;\nGO\n")
CATALOG_BASE = ("SET QUOTED_IDENTIFIER ON;\nGO\n"
                "CREATE TABLE dbo.awl_cat_t (a integer NOT NULL, b integer NOT NULL);\nINSERT dbo.awl_cat_t (a, b) VALUES (1, 1), (2, 2), (3, 3);\n"
                "CREATE TABLE dbo.awl_cat_e (a integer NOT NULL, b integer NOT NULL);\nGO\n"
                "CREATE VIEW dbo.awl_cat_v WITH SCHEMABINDING AS SELECT p.Id, p.Score FROM dbo.Posts AS p;\nGO\n"
                "CREATE PROCEDURE dbo.awl_cat_p AS SELECT 1;\nGO\n")
CATALOG_VIEW_INDEX = "SET QUOTED_IDENTIFIER ON;\nSET ARITHABORT ON;\nCREATE UNIQUE CLUSTERED INDEX awl_cat_cx ON dbo.awl_cat_v (Id);"
CATALOG_NEW_VIEW = ("EXECUTE (N'CREATE VIEW dbo.awl_cat_nv WITH SCHEMABINDING AS SELECT p.Id FROM dbo.Posts AS p');\n"
                    "SET QUOTED_IDENTIFIER ON;\nSET ARITHABORT ON;\nCREATE UNIQUE CLUSTERED INDEX awl_cat_ncx ON dbo.awl_cat_nv (Id);")
CATALOG_XML = ("CREATE XML SCHEMA COLLECTION dbo.awl_cat_x AS N'<xsd:schema xmlns:xsd=\"http://www.w3.org/2001/XMLSchema\">"
               "<xsd:element name=\"r\" type=\"xsd:string\"/></xsd:schema>';")
CATALOG_PROPERTY = ("EXECUTE sys.sp_addextendedproperty @name = N'awl_cat_ep', @value = N'v1', @level0type = N'SCHEMA', @level0name = N'dbo', "
                    "@level1type = N'TABLE', @level1name = N'Posts';")
CATALOG_PROPERTY_DROP = ("EXECUTE sys.sp_dropextendedproperty @name = N'awl_cat_ep', @level0type = N'SCHEMA', @level0name = N'dbo', "
                         "@level1type = N'TABLE', @level1name = N'Posts';")
# (label, who makes the change, the change, the undo, the items that the reason names). The counts are the length of the list.
CATALOG_REFUSED = [
    ("a new table", "agents", "CREATE TABLE dbo.awl_cat_n (a integer NOT NULL);", "DROP TABLE dbo.awl_cat_n;",
     ["columns dbo.awl_cat_n added", "object dbo.awl_cat_n added", "row_count dbo.awl_cat_n added"]),
    ("a new table with a key and an index", "agents",
     "CREATE TABLE dbo.awl_cat_n (a integer NOT NULL CONSTRAINT awl_cat_pk PRIMARY KEY);\nCREATE INDEX awl_cat_ix ON dbo.awl_cat_n (a);", "DROP TABLE dbo.awl_cat_n;",
     ["columns dbo.awl_cat_n added", "object dbo.awl_cat_n added", "object dbo.awl_cat_pk added", "row_count dbo.awl_cat_n added"]),
    ("a new view", "agents", "EXECUTE (N'CREATE VIEW dbo.awl_cat_nv AS SELECT 1 AS a');", "DROP VIEW dbo.awl_cat_nv;",
     ["columns dbo.awl_cat_nv added", "module dbo.awl_cat_nv added", "object dbo.awl_cat_nv added"]),
    ("an index on a new view", "agents", CATALOG_NEW_VIEW, "DROP VIEW dbo.awl_cat_nv;",
     ["columns dbo.awl_cat_nv added", "module dbo.awl_cat_nv added", "object dbo.awl_cat_nv added", "row_count dbo.awl_cat_nv added"]),
    ("ALTER VIEW of a view of the snapshot", "agents",
     "EXECUTE (N'ALTER VIEW dbo.awl_cat_v WITH SCHEMABINDING AS SELECT p.Id, p.Score, p.ViewCount FROM dbo.Posts AS p');",
     "EXECUTE (N'ALTER VIEW dbo.awl_cat_v WITH SCHEMABINDING AS SELECT p.Id, p.Score FROM dbo.Posts AS p');",
     ["columns dbo.awl_cat_v changed", "module dbo.awl_cat_v changed"]),
    ("a new procedure", "agents", "EXECUTE (N'CREATE PROCEDURE dbo.awl_cat_np AS SELECT 1');", "DROP PROCEDURE dbo.awl_cat_np;",
     ["module dbo.awl_cat_np added", "object dbo.awl_cat_np added"]),
    ("ALTER PROCEDURE of a module of the snapshot", "agents", "EXECUTE (N'ALTER PROCEDURE dbo.awl_cat_p AS SELECT 2');", "EXECUTE (N'ALTER PROCEDURE dbo.awl_cat_p AS SELECT 1');",
     ["module dbo.awl_cat_p changed"]),
    ("a new synonym (made by the admin, since the login of the agents may not)", "admin", "CREATE SYNONYM dbo.awl_cat_sy FOR dbo.Posts;", "DROP SYNONYM dbo.awl_cat_sy;",
     ["object dbo.awl_cat_sy added", "synonym dbo.awl_cat_sy added"]),
    ("a new schema (made by the admin, since the login of the agents may not)", "admin", "CREATE SCHEMA awl_cat_s AUTHORIZATION awl_agents;", "DROP SCHEMA awl_cat_s;", ["schema awl_cat_s added"]),
    ("a new user type", "agents", "CREATE TYPE dbo.awl_cat_ty FROM varchar(20) NOT NULL;", "DROP TYPE dbo.awl_cat_ty;", ["type dbo.awl_cat_ty added"]),
    ("a new sequence", "agents", "CREATE SEQUENCE dbo.awl_cat_q AS integer START WITH 1;", "DROP SEQUENCE dbo.awl_cat_q;",
     ["object dbo.awl_cat_q added", "sequence dbo.awl_cat_q added"]),
    ("a new XML schema collection", "agents", CATALOG_XML, "DROP XML SCHEMA COLLECTION dbo.awl_cat_x;", ["xml_schema_collection dbo.awl_cat_x added"]),
    ("a new partition function", "agents", "CREATE PARTITION FUNCTION awl_cat_pf (integer) AS RANGE LEFT FOR VALUES (10, 20);", "DROP PARTITION FUNCTION awl_cat_pf;",
     ["partition_function awl_cat_pf added"]),
    ("an extended property on dbo.Posts", "agents", CATALOG_PROPERTY, CATALOG_PROPERTY_DROP, ["extended_property dbo.Posts added"]),
    ("a check constraint added to a table of the snapshot", "agents", "ALTER TABLE dbo.awl_cat_e ADD CONSTRAINT awl_cat_ck CHECK (a > 0);",
     "ALTER TABLE dbo.awl_cat_e DROP CONSTRAINT awl_cat_ck;", ["object dbo.awl_cat_ck added"]),
    ("a column added to a table of the snapshot", "agents", "ALTER TABLE dbo.awl_cat_e ADD awl_cat_c integer NULL;", "ALTER TABLE dbo.awl_cat_e DROP COLUMN awl_cat_c;",
     ["columns dbo.awl_cat_e changed"]),
    ("TRUNCATE of a table of the snapshot (db_ddladmin may)", "agents", "TRUNCATE TABLE dbo.awl_cat_t;", "INSERT dbo.awl_cat_t (a, b) VALUES (1, 1), (2, 2), (3, 3);",
     ["row_count dbo.awl_cat_t changed"]),
    ("a rebuild of the clustered index of a table of the snapshot (a new hobt_id)", "agents", "ALTER INDEX ALL ON dbo.Posts REBUILD;", "SELECT 1;",
     ["row_count dbo.Posts changed"]),
    ("a clustered primary key added to a heap of the snapshot (a new hobt_id)", "agents", "ALTER TABLE dbo.awl_cat_e ADD CONSTRAINT awl_cat_pk PRIMARY KEY CLUSTERED (b);",
     "ALTER TABLE dbo.awl_cat_e DROP CONSTRAINT awl_cat_pk;", ["row_count dbo.awl_cat_e changed"]),
    ("a table of the snapshot dropped and made again", "agents", "DROP TABLE dbo.awl_cat_e;\nCREATE TABLE dbo.awl_cat_e (a integer NOT NULL, b integer NOT NULL);", "SELECT 1;",
     ["columns dbo.awl_cat_e changed", "object dbo.awl_cat_e changed", "row_count dbo.awl_cat_e changed"])]
# What passes as index work: (label, the change, the undo).
CATALOG_PASSES = [
    ("CREATE INDEX on dbo.Posts", "CREATE INDEX awl_cat_ix ON dbo.Posts (Score);", "DROP INDEX awl_cat_ix ON dbo.Posts;"),
    ("CREATE STATISTICS on dbo.Posts", "CREATE STATISTICS awl_cat_st ON dbo.Posts (Score);", "DROP STATISTICS dbo.Posts.awl_cat_st;"),
    ("a unique constraint added to a table of the snapshot", "ALTER TABLE dbo.awl_cat_e ADD CONSTRAINT awl_cat_uq UNIQUE (a);", "ALTER TABLE dbo.awl_cat_e DROP CONSTRAINT awl_cat_uq;"),
    ("a nonclustered primary key added to a table of the snapshot", "ALTER TABLE dbo.awl_cat_e ADD CONSTRAINT awl_cat_pk PRIMARY KEY NONCLUSTERED (b);",
     "ALTER TABLE dbo.awl_cat_e DROP CONSTRAINT awl_cat_pk;"),
    ("a clustered index on a view of the snapshot", CATALOG_VIEW_INDEX, "DROP INDEX awl_cat_cx ON dbo.awl_cat_v;"),
    ("a rebuild of a nonclustered index of dbo.Posts and new statistics for the table", "CREATE INDEX awl_cat_rb ON dbo.Posts (Score);\nALTER INDEX awl_cat_rb ON dbo.Posts REBUILD;\nUPDATE STATISTICS dbo.Posts;",
     "DROP INDEX awl_cat_rb ON dbo.Posts;")]
CATALOG_REASON = "the catalog of the copy differs from its snapshot in "
LIVE_CATALOG_PLANTS = [
    ("C391-14 a key constraint passes whatever its parent", ["                  AND t.object_id = o.parent_object_id\n"], ["                  AND 1 = 1\n"],
     "test_each_change_of_the_copy_that_is_not_index_work_is_refused"),
    ("C391-15 an object row of any type passes", ["x.object_type IN (N'PK', N'UQ')"], ["x.object_type IS NOT NULL"],
     "test_each_change_of_the_copy_that_is_not_index_work_is_refused"),
    ("C391-16 the row count of a view passes whether or not the view is in the snapshot", ["FROM #fix_test_then AS v\n                WHERE v.kind = N'object'"],
     ["FROM #fix_test_now AS v\n                WHERE v.kind = N'object'"], "test_each_change_of_the_copy_that_is_not_index_work_is_refused"),
    ("C391-17 the row count of any table passes", ["x.object_type = N'V'", "g.object_type = N'V'", "v.object_type = N'V'"], ["1 = 1", "1 = 1", "1 = 1"],
     "test_each_change_of_the_copy_that_is_not_index_work_is_refused")]


@unittest.skipIf(SETTINGS is None or not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "no live settings or no admin program (see README.md, Live cases)")
class CatalogLiveTests(unittest.TestCase):
    """#391 part 2a: the compare of the catalog of the copy with its snapshot, before the variants, on the live copy."""

    def setUp(self):
        LEGACY_RETAKE[0] = False
        self.use = f"USE [{SETTINGS['database']}];\nGO\n"
        self.admin(CATALOG_DROP + CATALOG_BASE)
        self.retake()

    def tearDown(self):
        try:
            self.admin(CATALOG_DROP)
            self.retake()
        finally:
            LEGACY_RETAKE[0] = True

    def admin(self, sql, expect_ok=True):
        code, text = live_admin(self.use + sql)
        if expect_ok:
            self.assertEqual(code, 0, text[:400])
        return code, text

    def agents(self, sql):
        return self.admin("EXECUTE AS LOGIN = N'awl_agents';\nGO\n" + sql + "\nGO\nREVERT;\nGO\n", expect_ok=False)

    def retake(self):
        self.admin(retake_as_fix_test())

    def step(self, label):
        return live_run(SETTINGS, [{"variant_id": 1, "variant_name": "original", "variant_sql": TOP50},
                                   {"variant_id": 2, "variant_name": "same rows", "variant_sql": TOP50}], "live-catalog-" + label)

    def assert_passes(self, label):
        out = self.step(label)
        self.assertEqual((out["status"], out["matching"], out["reasons"]), ("ok", [2], []), f"{label}: {out}")

    def assert_refused(self, label, items):
        out = self.step(label)
        noun = "item" if len(items) == 1 else "items"
        self.assertEqual((out["status"], out["reasons"]), ("precondition", [f"{CATALOG_REASON}{len(items)} {noun}: " + ", ".join(items)]), f"{label}: {out}")

    def test_a_fresh_install_leaves_no_difference(self):
        self.admin(CATALOG_DROP)
        code, text = LiveTests("run_install_sql").run_install_sql(retake=1)
        self.assertEqual(code, 0, text[:600])
        self.assert_passes("fresh")

    def test_each_change_of_the_copy_that_is_not_index_work_is_refused(self):
        self.assert_passes("before")
        # The login of the agents may not make a synonym: the admin makes it, and the attempt of the login fails first.
        code, text = self.agents("CREATE SYNONYM dbo.awl_cat_sy0 FOR dbo.Posts;")
        self.assertIn("CREATE SYNONYM permission denied", text, "the agents' login made a synonym")
        for label, who, change, undo, items in CATALOG_REFUSED:
            with self.subTest(change=label):
                try:
                    code, text = self.admin(change, expect_ok=False) if who == "admin" else self.agents(change)
                    self.assertEqual(code, 0, f"{label} was not made: {text[:300]}")
                    self.assert_refused(label, items)
                finally:
                    self.admin(undo, expect_ok=False)
                    self.retake()

    def test_a_database_ddl_trigger_that_is_made_altered_or_disabled_is_refused(self):
        """#391 round 2: the agents may not make a database DDL trigger (ALTER ANY DATABASE DDL TRIGGER is denied), and one that the admin makes (standing in for
        one that was made before the DENY) is a row of the snapshot of its own kind, so a new trigger, a DISABLE and an ALTER of it are each refused."""
        code, text = self.agents("CREATE TRIGGER awl_cat_trg0 ON DATABASE FOR DROP_SYNONYM AS RETURN;")
        self.assertNotEqual(code, 0, "the agents' login made a database DDL trigger: " + text[:300])
        self.assertIn("Msg 2104", text)
        try:
            self.assert_passes("before")
            self.admin("CREATE TRIGGER awl_cat_trg ON DATABASE FOR DROP_SYNONYM AS RETURN;\nGO\n")
            self.assert_refused("a trigger made", ["database_ddl_trigger awl_cat_trg added"])
            self.retake()
            self.assert_passes("the trigger is in the snapshot")
            self.admin("DISABLE TRIGGER awl_cat_trg ON DATABASE;\nGO\n")
            self.assert_refused("a trigger disabled", ["database_ddl_trigger awl_cat_trg changed"])
            self.admin("ENABLE TRIGGER awl_cat_trg ON DATABASE;\nGO\n")
            self.assert_passes("the trigger is enabled again")
            self.admin("ALTER TRIGGER awl_cat_trg ON DATABASE FOR DROP_SYNONYM AS DECLARE @x integer = 1;\nGO\n")
            self.assert_refused("a trigger altered", ["database_ddl_trigger awl_cat_trg changed"])
        finally:
            self.admin("DROP TRIGGER IF EXISTS awl_cat_trg ON DATABASE;\nGO\n", expect_ok=False)
            self.retake()

    def test_index_work_passes_and_dropping_the_index_passes(self):
        for label, change, undo in CATALOG_PASSES:
            with self.subTest(change=label):
                try:
                    code, text = self.agents(change)
                    self.assertEqual(code, 0, f"{label} was not made: {text[:300]}")
                    self.assert_passes(label)
                finally:
                    self.agents(undo)
                    self.retake()
                if undo.startswith("DROP INDEX") or undo.startswith("DROP STATISTICS"):
                    self.assert_passes(label + " dropped")

    def test_a_snapshot_taken_again_lets_the_step_pass_again(self):
        self.agents("CREATE TABLE dbo.awl_cat_n (a integer NOT NULL);")
        self.assert_refused("before the retake", CATALOG_REFUSED[0][4])
        code, text = LiveTests("run_install_sql").run_install_sql(retake=1)
        self.assertEqual(code, 0, text[:600])
        self.assert_passes("after the retake")
        self.admin("DROP TABLE IF EXISTS dbo.awl_cat_n;\nGO\n")

    def test_a_copy_with_no_snapshot_is_refused_by_the_name_of_the_remedy(self):
        self.admin("UPDATE master.dbo.fix_test_copy_catalog SET copy_create_date = DATEADD(day, 1, copy_create_date) WHERE copy_name = DB_NAME();\nGO\n")
        out = self.step("no snapshot")
        self.assertEqual((out["status"], out["reasons"]), ("precondition", [CATALOG_NO_SNAPSHOT]), out)
        self.assertIn("retake_snapshot=1", out["reasons"][0])

    def read_values(self, table):
        """(rows, sum of b) of a table, read as admin, so a change of a value shows although the count of rows is the same. The sum of an empty table is ''."""
        code, text = self.admin(f"SET NOCOUNT ON;\nSELECT CONCAT(N'vals|', COUNT_BIG(*), N'|', SUM(CONVERT(bigint, x.b))) FROM dbo.{table} AS x;\nGO\n")
        found = re.search(r"vals\|(\d+)\|(-?\d*)", text)
        self.assertTrue(found, f"the values of {table} were not read: {text[:300]}")
        return found.groups()

    def test_truncate_and_switch_that_keep_the_row_count_and_change_a_value_are_refused(self):
        """F1 of #393: the agents hold ALTER on their tables, so TRUNCATE of a table of the snapshot and SWITCH of a table of their own (made with SELECT INTO
        from the original, with a changed value, and given its key) would put other rows in the table, with the object_id, create_date, columns and row count
        as before and only the hobt_id changed. The trigger of the install stops each SWITCH (error 50014): after a TRUNCATE the row count is the one that the
        compare refuses (row_count changed), and the first SWITCH of field-2's shape (the table switched out into an empty twin) leaves the rows as they were,
        so the step passes. The admin reads the values before and after."""
        self.admin("CREATE TABLE dbo.awl_cat_k (a integer NOT NULL CONSTRAINT awl_cat_kpk PRIMARY KEY, b integer NOT NULL);\n"
                   "INSERT dbo.awl_cat_k (a, b) VALUES (1, 1), (2, 2), (3, 3);\nGO\n")
        self.retake()
        self.assert_passes("before the switch")
        key = "ALTER TABLE dbo.awl_cat_sw ADD CONSTRAINT awl_cat_swpk PRIMARY KEY (a);"
        # The table is switched out into an empty twin first (field-2's shape) or truncated, and then the changed twin is switched in.
        out = ("SELECT TOP (0) a = x.a, b = x.b INTO dbo.awl_cat_out FROM dbo.awl_cat_k AS x;\nALTER TABLE dbo.awl_cat_out ADD CONSTRAINT awl_cat_outpk PRIMARY KEY (a);\n"
               "ALTER TABLE dbo.awl_cat_k SWITCH TO dbo.awl_cat_out;\n")
        for table, with_key, empty, drop, truncated in (("awl_cat_t", "", "TRUNCATE TABLE dbo.awl_cat_t;\n", "", True), ("awl_cat_k", key, "TRUNCATE TABLE dbo.awl_cat_k;\n", "", True),
                                                        ("awl_cat_k", key, out, "DROP TABLE dbo.awl_cat_out;\n", False)):
            with self.subTest(table=table, empty=empty[:20]):
                try:
                    before = self.read_values(table)
                    code, text = self.agents(f"SELECT a = x.a, b = ISNULL(x.b + 10, 0) INTO dbo.awl_cat_sw FROM dbo.{table} AS x;\n{with_key}\n"
                                             f"{empty}ALTER TABLE dbo.awl_cat_sw SWITCH TO dbo.{table};\nDROP TABLE dbo.awl_cat_sw;\n{drop}")
                    self.assertNotEqual(code, 0, f"the switch on {table} was not stopped: {text[:400]}")
                    self.assertIn("Msg 50014", text, f"the switch on {table} was not refused by the trigger of the install: {text[:400]}")
                    after = self.read_values(table)
                    self.admin("DROP TABLE IF EXISTS dbo.awl_cat_out;\nDROP TABLE IF EXISTS dbo.awl_cat_sw;\nGO\n")
                    if truncated:
                        self.assertEqual(after[0], "0", f"the truncate of {table} did not run before the switch")
                        self.assert_refused("switch " + table, [f"row_count dbo.{table} changed"])
                    else:
                        self.assertEqual(after, before, f"the rows of {table} changed")
                        self.assert_passes("switch " + table)
                finally:
                    self.admin("DROP TABLE IF EXISTS dbo.awl_cat_out;\nDROP TABLE IF EXISTS dbo.awl_cat_sw;\nTRUNCATE TABLE dbo." + table + ";\nINSERT dbo." + table + " (a, b) VALUES (1, 1), (2, 2), (3, 3);\nGO\n",
                               expect_ok=False)
                    self.retake()

    RACE_ROW = ("SET NOCOUNT ON;\nSELECT CONCAT(N'row|', p.Id, N'|', p.Score)\nFROM dbo.Posts AS p\nWHERE p.Id = (SELECT MIN(m.Id) FROM dbo.Posts AS m);\nGO\n")
    RACE_HOLDER = ("SET NOCOUNT ON;\nBEGIN TRANSACTION;\nUPDATE p SET p.Score = p.Score + 1 FROM dbo.Posts AS p WHERE p.Id = {id}; -- awl_race_holder\n"
                   "WAITFOR DELAY '00:02:00';\nROLLBACK TRANSACTION;\nGO\n")
    RACE_ISOLATION = ("SET NOCOUNT ON;\nSELECT CONCAT(N'iso|', d.is_read_committed_snapshot_on, N'|', d.snapshot_isolation_state)\n"
                      "FROM sys.databases AS d\nWHERE d.database_id = DB_ID();\nGO\n")
    RACE_HOLDER_POLL = ("SET NOCOUNT ON;\nSELECT CONCAT(N'holder|', ISNULL(MAX(r.session_id), 0))\nFROM sys.dm_exec_requests AS r\n"
                        "CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) AS t\nWHERE r.wait_type = N'WAITFOR'\nAND   r.session_id <> @@SPID\n"
                        "AND   t.text LIKE N'%awl_race_' + N'holder%';\nGO\n")
    RACE_STEP_POLL = ("SET NOCOUNT ON;\nSELECT CONCAT(N'step|', COUNT_BIG(*), N'|', ISNULL(MAX(r.blocking_session_id), 0), N'|', ISNULL(MAX(r.wait_type), N'none'))\n"
                      "FROM sys.dm_exec_requests AS r\nJOIN sys.dm_exec_sessions AS s\n  ON s.session_id = r.session_id\n"
                      "WHERE s.login_name = N'fix_test'\nAND   r.wait_type LIKE N'LCK[_]M[_]%';\nGO\n")
    # What a miss names: the locks of the holder and the indexes of dbo.Posts.
    RACE_CAUSE = ("SET NOCOUNT ON;\nSELECT CONCAT(N'lock|', l.resource_type, N'|', l.request_mode, N'|', l.request_status)\nFROM sys.dm_tran_locks AS l\n"
                  "WHERE l.request_session_id = {spid}\nAND   l.resource_database_id = DB_ID();\n"
                  "SELECT CONCAT(N'index|', i.name, N'|', i.type_desc)\nFROM sys.indexes AS i\nWHERE i.object_id = OBJECT_ID(N'dbo.Posts');\nGO\n")
    RACE_KILL_HOLDERS = ("DECLARE @s nvarchar(max) = N'';\nSELECT @s += N'KILL ' + CONVERT(nvarchar(10), r.session_id) + N';'\nFROM sys.dm_exec_requests AS r\n"
                         "CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) AS t\nWHERE r.wait_type = N'WAITFOR'\nAND   r.session_id <> @@SPID\n"
                         "AND   t.text LIKE N'%awl_race_' + N'holder%';\nEXECUTE (@s);\nGO\n")

    def poll(self, sql, pattern, what, seconds=60, ended=None, cause=None):
        """Run a read as admin about once a second, until its answer matches the pattern (a condition, not a delay); fail with the last answer after the limit,
        or at once with what the step returned when it ended (ended gives that) before the condition held. A failure adds cause(), the locks and indexes."""
        deadline = time.monotonic() + seconds
        text = ""
        while True:
            code, text = live_admin(self.use + sql)
            found = re.search(pattern, text)
            if code == 0 and found:
                return found
            more = ""
            if cause is not None and ((ended is not None and ended()) or time.monotonic() >= deadline):
                more = " | " + cause()
            if ended is not None:
                self.assertEqual(ended(), [], f"the step ended before the {what}{more}")
            self.assertLess(time.monotonic(), deadline, f"no {what} within {seconds} seconds, the last answer was: {text.strip()[:300]}{more}")
            time.sleep(1)

    def test_a_change_made_while_a_variant_waits_on_a_lock_voids_the_run(self):
        """#391 part 2b: the compare after the variants sees a change that the admin makes while a variant of the step waits. A separate admin session changes
        the Score of the lowest Id of dbo.Posts in a transaction and holds the exclusive lock, and the original and the variant both seek that row by its
        clustered key and read a column that no index covers (Title), so under read committed they wait on the lock whatever the plan. The order is fixed by
        conditions, not by delays: the lock is held (the holder is in its WAITFOR), the step waits on a LCK_M_ lock held by the holder, the admin makes the view,
        the admin kills the holder, the variant finishes. The compare before the variants ran before the wait and saw nothing, so only the compare after them
        can see dbo.awl_race_v. The step must be an error with the claim kept, the reason of the void, and the view named, and the row must have its old Score."""
        code, text = live_admin(self.use + self.RACE_ISOLATION)
        self.assertEqual(code, 0, text[:300])
        self.assertIn("iso|0|0", text, "the copy reads under a row-versioning isolation level, so a read under read committed does not wait on a lock: " + text.strip()[:200])
        code, text = live_admin(self.use + self.RACE_ROW)
        row = re.search(r"row\|(\d+)\|(-?\d+)", text)
        self.assertTrue(code == 0 and row, "the lowest Id of dbo.Posts was not read: " + text.strip()[:300])
        row_id, score = row.group(1), row.group(2)
        admin = os.environ["FIX_TEST_ADMIN_SQLCMD"]
        prefix = [sys.executable, admin] if admin.endswith(".py") else [admin]
        holder = None
        thread = None
        done = []
        try:
            with tempfile.TemporaryDirectory() as folder:
                script = os.path.join(folder, "holder.sql")
                with open(script, "w", encoding="ascii") as f:
                    f.write(self.use + self.RACE_HOLDER.format(id=row_id))
                holder = subprocess.Popen(prefix + ["-b", "-i", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                spid = self.poll(self.RACE_HOLDER_POLL, r"holder\|([1-9]\d*)", "session of the holder, in its WAITFOR with the lock held").group(1)
                read = f"SELECT p.Id, p.Score, p.Title FROM dbo.Posts AS p WHERE p.Id = {row_id};"
                variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": read},
                            {"variant_id": 2, "variant_name": "same rows", "variant_sql": read}]
                results = os.path.join(folder, "results")
                os.mkdir(results)
                config = live_config(SETTINGS, results)
                document = live_document(SETTINGS, live_action(SETTINGS, variants), results)

                def run_step():
                    try:
                        done.append(fix_test.run(document, config))
                    except BaseException as error:
                        done.append(error)

                def cause():
                    code, text = live_admin(self.use + self.RACE_CAUSE.format(spid=spid))
                    return "the holder " + spid + ", locks and indexes of dbo.Posts: " + " ".join(re.findall(r"(?:lock|index)\|[^\r\n]+", text))

                thread = threading.Thread(target=run_step)
                thread.start()
                waiting = self.poll(self.RACE_STEP_POLL, r"step\|([1-9]\d*)\|(\d+)\|(LCK_M_\w+)", "session of fix_test with a LCK_M_ wait",
                                    ended=lambda: list(done), cause=cause)
                self.assertEqual(waiting.group(2), spid, f"the step waits on session {waiting.group(2)}, not on the holder {spid}")
                self.assertEqual(done, [], "the step ended while it should wait on the lock")
                self.admin("CREATE VIEW dbo.awl_race_v AS SELECT 1 AS a;\nGO\n")
                self.admin(f"KILL {spid};\nGO\n")
                thread.join(120)
                self.assertFalse(thread.is_alive(), "the step did not end after the lock was released")
                self.assertEqual(len(done), 1, done)
                if isinstance(done[0], BaseException):
                    raise done[0]
                out = done[0]
                self.assertEqual((out["status"], out["continue"]), ("error", False), f"the change made while the variant waited did not void the run: {out}")
                self.assertTrue(out["reasons"] and out["reasons"][0].startswith(fix_test.CATALOG_CHANGED_AFTER), f"{out}")
                self.assertIn("object dbo.awl_race_v added", out["reasons"][0], f"{out}")
                self.assertEqual(os.listdir(results), [f"{RUN_KEY}.fix-{document['request_id']}.json"], "the claim was not kept")
        finally:
            self.admin(self.RACE_KILL_HOLDERS, expect_ok=False)
            if holder is not None:
                if holder.poll() is None:
                    holder.kill()
                holder.wait(60)
            if thread is not None:
                thread.join(120)
            self.admin("DROP VIEW IF EXISTS dbo.awl_race_v;\nGO\n", expect_ok=False)
        code, text = live_admin(self.use + self.RACE_ROW)
        self.assertIn(f"row|{row_id}|{score}", text, "dbo.Posts is not as it was: the Score of the row that the holder changed is not the one read first: " + text.strip()[:300])


@unittest.skipIf(SETTINGS is None or not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "no live settings or no admin program (see README.md, Live cases)")
class LiveCatalogPlantedDefectTests(unittest.TestCase):
    """The plants of LIVE_CATALOG_PLANTS: each widens an exemption of the compare, and the live case that names it must fail."""

    def test_each_widened_exemption_fails_its_live_case(self):
        real = fix_test.catalog_compare
        for description, olds, news, method in LIVE_CATALOG_PLANTS:
            def planted(tag, olds=olds, news=news):
                text = real(tag)
                for old, new in zip(olds, news):
                    self.assertGreaterEqual(text.count(old), 1, f"the plant '{description}' does not match the compare")
                    text = text.replace(old, new)
                return text
            with self.subTest(defect=description), mock.patch.object(fix_test, "catalog_compare", planted):
                result = unittest.TestResult()
                CatalogLiveTests(method).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect '{description}' was not caught by {method}")

    LIVE_SELECT_PLANTS = [
        # (description, text of CATALOG_SELECT, its change, the live case that must fail, what the failure must hold). The SELECT is patched for both sides,
        # since the retake of the case reads it too, so the step sees what the change leaves out and ends ok.
        ("C391-19 the SELECT leaves the hobt_id out of the row_count value", "                                THEN CONVERT(nvarchar(max), pt.hobt_id)\n",
         "                                THEN CONVERT(nvarchar(max), pt.partition_number)\n", "test_each_change_of_the_copy_that_is_not_index_work_is_refused"),
        ("C391-22 the SELECT leaves the database DDL triggers out", "        WHERE tr.parent_class = 0", "        WHERE tr.parent_class = 99",
         "test_a_database_ddl_trigger_that_is_made_altered_or_disabled_is_refused")]

    def test_the_live_cases_fail_when_the_select_leaves_the_hobt_id_out(self):
        for description, old, new, method in self.LIVE_SELECT_PLANTS:
            with self.subTest(defect=description):
                self.assertEqual(fix_test.CATALOG_SELECT.count(old), 1, f"the plant '{description}' does not match CATALOG_SELECT")
                with mock.patch.object(fix_test, "CATALOG_SELECT", fix_test.CATALOG_SELECT.replace(old, new)), copy_side_only():
                    result = unittest.TestResult()
                    CatalogLiveTests(method).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect '{description}' was not caught by {method}")
                text = "".join(trace for _, trace in result.failures + result.errors)
                self.assertIn("'status': 'ok'", text, f"{method} failed for the plant '{description}', but not with the status ok of a step that did not see the change: " + text[-600:])

    def test_the_live_race_case_fails_when_the_compare_after_the_variants_is_not_in_the_batch(self):
        # C391-3 run live: build_catalog_after returns nothing, so the change made while the variant waits is not seen, and the step ends ok.
        with mock.patch.object(fix_test, "build_catalog_after", lambda: ""):
            result = unittest.TestResult()
            CatalogLiveTests("test_a_change_made_while_a_variant_waits_on_a_lock_voids_the_run").run(result)
        self.assertFalse(result.wasSuccessful(), "the planted defect 'the compare after the variants is not in the batch' was not caught by the live race case")
        text = "".join(trace for _, trace in result.failures + result.errors)
        self.assertIn("'status': 'ok'", text, "the live race case failed, but not with the status ok of a step that did not see the change: " + text[-600:])


@unittest.skipIf(SETTINGS is None or not os.environ.get("FIX_TEST_ADMIN_SQLCMD"), "no live settings or no admin program (see README.md, Live cases)")
class LivePlantedDefectTests(unittest.TestCase):
    """The plants of INSTALL_PLANTS, run on the live copy: each must fail the case that names it, and the real script passes it."""

    def test_each_planted_defect_of_install_sql_fails_its_case(self):
        require_harness_options(self)
        cases = {"local": ("install_sql_denies_a_local_name", "test_a_local_procedure_a_renamed_procedure_and_a_synonym_fail_for_fix_test_under_the_deny"),
                 "named": ("install_sql_refuses_a_copy_with_an_object_of_the_name", "test_install_sql_refuses_a_copy_that_holds_an_object_of_that_name"),
                 "agents": ("install_sql_denies_the_agents_logins_in_master", "test_install_sql_denies_the_agents_logins_in_master_and_its_proof_fails_without_the_deny"),
                 "synonym": ("install_sql_denies_create_synonym", "test_install_sql_denies_create_synonym_to_the_agents_login"),
                 "schemadeny": ("install_sql_denies_create_schema_and_ddl_triggers", "test_install_sql_denies_create_schema_and_ddl_triggers_to_the_agents_login"),
                 "triggerdeny": ("install_sql_denies_create_schema_and_ddl_triggers", "test_install_sql_denies_create_schema_and_ddl_triggers_to_the_agents_login"),
                 "noswitch": ("install_sql_refuses_every_switch", "test_install_sql_refuses_every_switch_so_that_a_twin_of_dbo_cannot_be_rewritten_and_switched_back"),
                 "stray": ("install_sql_stops_for_a_stray_trigger", "test_install_sql_stops_for_a_database_ddl_trigger_that_is_in_the_copy_before_it_runs"),
                 "strayhash": ("install_sql_stops_for_other_text_under_the_name", "test_install_sql_stops_for_the_trigger_name_with_other_text_and_a_rerun_over_its_own_passes"),
                 "owners": ("install_sql_proof_stops_for_an_owned_schema_and_object", "test_install_sql_stops_when_the_agents_user_or_a_role_of_it_owns_a_schema_or_an_object"),
                 "otherdeny": ("install_sql_stops_for_another_deny", "test_install_sql_stops_for_a_deny_that_the_step_refuses"),
                 "proofsynonym": ("install_sql_proof_stops_for_create_synonym", "test_install_sql_stops_when_the_agents_login_holds_create_synonym_in_the_copy"),
                 "names": ("install_sql_refuses_a_harness_that_names", "test_install_sql_refuses_a_harness_that_calls_a_user_object"),
                 "xmlmethod": ("install_sql_tells_a_call_in_another_database_from_an_xml_method", "test_install_sql_refuses_a_call_in_another_database_and_passes_an_xml_method"),
                 "denies": ("install_sql_leaves_the_step_refused", "test_a_refused_or_failed_install_leaves_the_step_refused"),
                 "first": ("install_sql_leaves_a_first_install_refused", "test_a_first_install_that_stops_leaves_the_step_refused"),
                 "hidden": ("install_sql_refuses_a_hidden_object_with_a_right", "test_install_sql_refuses_a_table_that_a_deny_of_view_definition_hides_from_fix_test"),
                 "spaces": ("install_sql_refuses_only_spaces", "test_install_sql_refuses_a_password_of_only_spaces_for_a_login_with_check_policy_off"),
                 "options": ("install_sql_prints_the_harness_options", "test_the_check_of_the_harness_options_names_the_setting_that_is_off"),
                 "snaptable": ("install_sql_makes_the_snapshot_table", "test_the_snapshot_table_exists_after_the_install_and_only_fix_test_can_read_it"),
                 "snapproof": ("install_sql_proof_stops_for_the_snapshot_table", "test_install_sql_stops_when_the_agents_login_holds_a_write_right_on_the_snapshot_table"),
                 "snaprows": ("install_sql_takes_the_snapshot", "test_the_snapshot_rows_of_the_copy_hold_each_kind_of_item_and_dbo_posts_with_its_columns_and_row_count"),
                 "snapsecond": ("install_sql_does_not_take_the_snapshot_again", "test_a_second_install_leaves_the_snapshot_as_it_was"),
                 "snapretake": ("install_sql_takes_the_snapshot_again", "test_retake_snapshot_takes_the_snapshot_again_and_replaces_its_rows"),
                 "twinstranger": ("install_sql_refuses_a_stranger_database", "test_the_install_stops_at_a_database_of_the_name_that_it_did_not_make"),
                 "twinagents": ("install_sql_leaves_no_agents_in_the_twin", "test_the_twin_holds_no_agents_and_their_login_cannot_reach_it"),
                 "twinidentity": ("install_sql_changes_the_twin", "test_the_twin_changes_an_identity_column_the_dates_and_a_foreign_key_pair"),
                 "twinmember": ("install_sql_changes_the_twin", "test_the_twin_changes_an_identity_column_the_dates_and_a_foreign_key_pair"),
                 "twinunit": ("install_sql_rolls_back_a_unit_of_two_tables", "test_a_unit_of_two_tables_that_share_a_group_is_rolled_back_whole"),
                 "twinrollback": ("install_sql_rolls_back_a_unit_of_two_tables", "test_a_unit_of_two_tables_that_share_a_group_is_rolled_back_whole"),
                 "twinhash": ("install_sql_changes_the_twin", "test_the_twin_changes_an_identity_column_the_dates_and_a_foreign_key_pair"),
                 "twinindexes": ("install_sql_counts_hinted_variants_of_an_identity_table_after_a_retake", "test_a_variant_that_hints_an_index_or_a_view_of_an_identity_table_counts_after_a_retake"),
                 "twinreseed": ("install_sql_keeps_the_identity_of_each_twin_table", "test_the_identity_of_each_table_of_the_twin_is_the_copys_after_an_install_and_a_retake"),
                 "twintruncateall": ("install_sql_keeps_the_identity_of_each_twin_table", "test_the_identity_of_each_table_of_the_twin_is_the_copys_after_an_install_and_a_retake"),
                 "twinwidebound": ("install_sql_keeps_the_identity_of_each_twin_table", "test_the_identity_of_each_table_of_the_twin_is_the_copys_after_an_install_and_a_retake"),
                 "twinupdate": ("install_sql_changes_a_delete_table_with_no_identity_member_and_a_truncate_table_with_no_identity_member", "test_a_delete_table_with_no_identity_member_is_updated_and_a_truncate_table_whose_identity_is_no_member_keeps_its_identity"),
                 "twinnonmember": ("install_sql_changes_a_delete_table_with_no_identity_member_and_a_truncate_table_with_no_identity_member", "test_a_delete_table_with_no_identity_member_is_updated_and_a_truncate_table_whose_identity_is_no_member_keeps_its_identity"),
                 "twindistinct": ("install_sql_changes_a_delete_table_with_no_identity_member_and_a_truncate_table_with_no_identity_member", "test_a_delete_table_with_no_identity_member_is_updated_and_a_truncate_table_whose_identity_is_no_member_keeps_its_identity"),
                 "twinwalk": ("install_sql_changes_a_delete_table_with_no_identity_member_and_a_truncate_table_with_no_identity_member", "test_a_delete_table_with_no_identity_member_is_updated_and_a_truncate_table_whose_identity_is_no_member_keeps_its_identity"),
                 "twincolumnset": ("install_sql_changes_a_table_with_a_sparse_column_set", "test_a_table_with_a_sparse_column_set_is_changed_in_its_unit_and_keeps_its_sparse_values"),
                 "twingenerated": ("install_sql_leaves_out_a_table_with_a_generated_always_column", "test_a_table_with_a_generated_always_column_is_left_out_of_the_change_and_keeps_its_period_values")}
        with open(INSTALL_SQL, encoding="utf-8", newline="") as f:
            real = f.read()
        for description, old, new, case in INSTALL_PLANTS:
            if old is None:
                continue
            method, owner = cases[case]
            with self.subTest(defect=description), tempfile.TemporaryDirectory() as folder:
                text = real
                for part_old, part_new in plant_parts(old, new):
                    self.assertEqual(install_count(real, part_old), 1, f"the plant '{description}' does not match install.sql")
                    text = install_replace(text, part_old, part_new)
                planted = os.path.join(folder, "install.sql")
                with open(planted, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by {method}"):
                    getattr(LiveTests(owner), method)(planted)

    def test_each_live_case_of_the_unnamed_read_fails_when_the_check_is_off(self):
        # #386: with the check of the objects that a variant reads off, the variant that reads the kept rows runs and is counted as matching, so the case
        # fails on that, and its table (or its session) is still taken away.
        for description, method in LIVE_UNNAMED_PLANTS:
            with self.subTest(defect=description), mock.patch.object(fix_test, "unnamed_object_reads", lambda sql, original: []), copy_side_only():
                with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by {method}") as raised:
                    getattr(LiveTests(method), method)()
                self.assertIn("'matching': [2]", str(raised.exception), f"the wrong variant did not match under the planted defect '{description}'")

    def test_each_live_case_of_the_control_fails_when_the_control_is_off(self):
        # #395: with the second compare skipped, or the witness not read, the live case sees a wrong variant counted as matching.
        for description, name, make, method, shown in LIVE_CONTROL_PLANTS:
            with self.subTest(defect=description), mock.patch.object(fix_test, name, make()):
                with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by {method}") as raised:
                    getattr(LiveTests(method), method)()
                self.assertIn(shown, str(raised.exception), f"the wrong variant did not match under the planted defect '{description}'")

    def test_each_live_case_of_the_parity_fails_when_the_new_text_changes_a_value(self):
        # Issue 401: the new catalog text gives a boundary list one trailing space more than the old text does. A compare in a binary collation does not see
        # it, so the case fails only because it compares the values as bytes.
        for description, old, new, method, shown in LIVE_PARITY_PLANTS:
            self.assertEqual(fix_test.CATALOG_SELECT.count(old), 1, f"the plant '{description}' does not match CATALOG_SELECT")
            with self.subTest(defect=description), mock.patch.object(fix_test, "CATALOG_SELECT", fix_test.CATALOG_SELECT.replace(old, new)):
                with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by {method}") as raised:
                    getattr(LiveTests(method), method)()
                self.assertIn(shown, str(raised.exception), f"the case failed for the plant '{description}', but not with the compare of the values")

    def test_each_live_case_that_sets_the_level_of_the_copy_fails_when_its_restore_fails(self):
        # Issue 403: with the restore of the level asking for a level that the server does not have (1), the case fails with the message of its restore, and (2)
        # the copy is put back to its own level here, so a failed restore leaves no later case at a level that is not the one of the copy.
        copy = SETTINGS["database"]
        level = twin_values(twin_print("level", f"(SELECT d.compatibility_level FROM sys.databases AS d WHERE d.name = N'{copy}')"))["level"]
        for description, method in LIVE_LEVEL_RESTORE_PLANTS:
            with self.subTest(defect=description), mock.patch(__name__ + ".restore_level_sql", lambda copy, level: restore_level_sql_real(copy, 999)):
                try:
                    with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by {method}") as raised:
                        getattr(LiveTests(method), method)()
                    self.assertIn("was not put back to level", str(raised.exception), f"the case failed for the plant '{description}', but not with the message of its restore")
                finally:
                    code, text = live_admin(restore_level_sql_real(copy, level))
                    self.assertEqual(code, 0, "the plant case did not put the copy back to level " + level + ": " + text[:300])
        now = twin_values(twin_print("level", f"(SELECT d.compatibility_level FROM sys.databases AS d WHERE d.name = N'{copy}')"))["level"]
        self.assertEqual(now, level, "the copy is not at the level it started at")

    def test_each_live_case_that_sets_the_level_of_the_copy_reports_its_restore_when_its_body_failed_too(self):
        # Issue 403: with the body of the case failing and the restore of the level asking for a level that the server does not have, the result of the case holds the
        # failure of the body and a failure with the message of the restore. The copy is put back to its own level here.
        copy = SETTINGS["database"]
        level = twin_values(twin_print("level", f"(SELECT d.compatibility_level FROM sys.databases AS d WHERE d.name = N'{copy}')"))["level"]
        real = live_admin
        for description, method, marker in LIVE_LEVEL_BOTH_FAIL_PLANTS:
            failed = []

            def admin(sql):
                if marker in sql and not failed:
                    failed.append(sql)
                    return 1, "PLANTED BODY FAILURE"
                return real(sql)

            with self.subTest(defect=description):
                result = unittest.TestResult()
                try:
                    with mock.patch(__name__ + ".live_admin", admin), mock.patch(__name__ + ".restore_level_sql", lambda copy, level: restore_level_sql_real(copy, 999)):
                        LiveTests(method).run(result)
                finally:
                    code, text = real(restore_level_sql_real(copy, level))
                    self.assertEqual(code, 0, "the plant case did not put the copy back to level " + level + ": " + text[:300])
                self.assertEqual(len(failed), 1, f"the planted body failure of '{description}' did not run")
                texts = [text for _, text in result.failures + result.errors]
                self.assertTrue(any("PLANTED BODY FAILURE" in text for text in texts), f"the failure of the body is not in the result of the plant '{description}'")
                self.assertTrue(any("was not put back to level" in text for text in texts), f"the failure of the restore is not in the result of the plant '{description}'")
        now = twin_values(twin_print("level", f"(SELECT d.compatibility_level FROM sys.databases AS d WHERE d.name = N'{copy}')"))["level"]
        self.assertEqual(now, level, "the copy is not at the level it started at")

    def test_a_restore_of_the_harness_with_other_settings_is_seen(self):
        require_harness_options(self)
        # The plant of the restore: the admin session has QUOTED_IDENTIFIER off, and without the SET lines the harness is made again with it
        # off. The compare with the saved values must throw. The real restore then puts the harness back.
        use = USE_MASTER
        installed = live_with_hash(SETTINGS)["harness_sha256"].upper()
        try:
            code, text = live_admin(use + HARNESS_SAVE)
            self.assertEqual(code, 0, text[:300])
            code, text = live_admin(use + HARNESS_RESTORE_WITHOUT_SET)
            self.assertNotEqual(code, 0, "the restore without the SET lines found no change of settings: " + text[:300])
            self.assertIn("other QUOTED_IDENTIFIER or ANSI_NULLS settings", text)
        finally:
            code, text = live_admin(use + HARNESS_RESTORE)
            self.assertEqual(code, 0, "the real restore failed: " + text[:600])
        self.assertEqual(live_read_hash(SETTINGS).upper(), installed, "the harness is not the one that was installed")

    def test_a_restore_that_gives_back_only_the_fixed_list_is_seen(self):
        require_harness_options(self)
        # The plant of the restore for #233 item 3: it gives back the grants and denies of fix_test and awl_agents only, so the deny of the case's own user is gone.
        with self.assertRaises(AssertionError, msg="the restore with the fixed list was not caught by its case") as raised:
            LiveTests("test_a_restore_of_the_harness_gives_back_the_denies_of_every_user").restore_gives_back_the_denies_of_another_user(HARNESS_RESTORE_FIXED_LIST)
        self.assertIn("did not give back", str(raised.exception))

    def test_each_planted_defect_of_the_check_of_the_harness_options_fails_its_case(self):
        require_harness_options(self)
        for description, old, new in HARNESS_OPTIONS_PLANTS:
            with self.subTest(defect=description):
                self.assertEqual(HARNESS_OPTIONS_SQL.count(old), 1, f"the plant '{description}' does not match the check")
                with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by its case"):
                    LiveTests("test_the_check_of_the_harness_options_names_the_setting_that_is_off").harness_options_check_names_the_setting(
                        HARNESS_OPTIONS_SQL.replace(old, new))

    def test_each_planted_defect_of_the_check_of_the_leftover_tables_fails_its_case(self):
        require_harness_options(self)
        for description, old, new in HARNESS_LEFTOVERS_PLANTS:
            with self.subTest(defect=description):
                self.assertEqual(HARNESS_LEFTOVERS_SQL.count(old), 1, f"the plant '{description}' does not match the check")
                with self.assertRaises(AssertionError, msg=f"the planted defect '{description}' was not caught by its case"):
                    LiveTests("test_the_check_of_the_harness_names_the_tables_of_an_earlier_run").harness_leftovers_check_names_the_tables(
                        HARNESS_LEFTOVERS_SQL.replace(old, new))


class HarnessOptionsOffTests(unittest.TestCase):
    """#221: with one setting off, each harness case fails at once with the one reason, and runs no admin script and no step."""

    HARNESS_CASES = [(LiveTests, name) for name in (
        "test_install_sql_refuses_a_harness_that_calls_a_user_object", "test_install_sql_refuses_a_call_in_another_database_and_passes_an_xml_method",
        "test_a_harness_changed_after_install_is_refused",
        "test_a_harness_with_execute_as_owner_is_refused", "test_the_agents_user_cannot_alter_the_harness",
        "test_the_check_of_the_harness_options_names_the_setting_that_is_off", "test_the_check_of_the_harness_names_the_tables_of_an_earlier_run",
        "test_a_restore_of_the_harness_gives_back_the_denies_of_every_user")] + [
        (LivePlantedDefectTests, name) for name in (
        "test_each_planted_defect_of_install_sql_fails_its_case", "test_a_restore_of_the_harness_with_other_settings_is_seen",
        "test_a_restore_that_gives_back_only_the_fixed_list_is_seen",
        "test_each_planted_defect_of_the_check_of_the_harness_options_fails_its_case",
        "test_each_planted_defect_of_the_check_of_the_leftover_tables_fails_its_case")]

    def test_each_harness_case_fails_with_the_one_reason_and_runs_nothing(self):
        # The check is an offline case (#256 item 2), so a plant of require_harness_options can fail it, and a SkipTest fails it too.
        self.assertEqual(problems_each_harness_case_fails_with_the_one_reason_and_runs_nothing(), [])

    def test_the_check_reads_the_settings_once_for_all_harness_cases(self):
        reads = []

        def now():
            reads.append(1)
            return None

        with mock.patch.object(_THIS, "_HARNESS_OPTIONS_SEEN", []), mock.patch.object(_THIS, "harness_options_now", now):
            for _ in range(3):
                require_harness_options(self)
        self.assertEqual(len(reads), 1)


# The whole fix-test entry (issue 156). The limit is the 300 seconds of the sqlcmd call, the 30 seconds of the signature check and 15 seconds
# for start-up, the claim and the result file. A step killed after its claim leaves an approval that cannot be used again.
FIX_TEST_ENTRY = {"name": "fix-test", "command": ["python", "components/fix-test/fix_test.py"], "timeout_seconds": 345}
STEPS_LIST = json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
CONFIG = json.loads((ROOT / "engines" / "morning-check" / "config.json").read_text(encoding="utf-8"))


def settings_problems(steps, config, sqlcmd_limit=fix_test.DEFAULT_TIMEOUT_SECONDS, openssl_limit=fix_test.OPENSSL_TIMEOUT_SECONDS):
    """The fix test reads the settings file that config.json names in fix_test.settings_file, the file the decide step reads (the key
    owner and the folder of the claims). The runner starts a command with no shell, so a ~ in an argument stays a ~. Its time limit is
    over the 300 seconds that the fix test gives its one sqlcmd call by default."""
    problems = []
    entries = [s for s in steps if s["name"] == "fix-test"]
    if len(entries) != 1:
        return ["steps.json has no single fix-test entry"]
    command = entries[0]["command"]
    if command[:2] != ["python", "components/fix-test/fix_test.py"]:
        problems.append("the entry does not run fix_test.py")
    read = Path(command[command.index("--settings") + 1]) if "--settings" in command else fix_test.default_settings_path()
    named = approval_decide.settings_path(config["fix_test"]["settings_file"])
    if read != named:
        problems.append(f"the fix test reads {read} and the decide step reads {named}")
    if entries[0]["timeout_seconds"] <= fix_test.DEFAULT_TIMEOUT_SECONDS:
        problems.append("the time limit of the entry is not over the default time limit of the fix test")
    if entries[0]["timeout_seconds"] < sqlcmd_limit + openssl_limit + fix_test.START_UP_MARGIN_SECONDS:
        problems.append("the time limit of the entry is under the sqlcmd limit of the fix test, its openssl limit and 15 seconds")
    if entries[0] != FIX_TEST_ENTRY:
        problems.append("the fix-test entry is not the one that was pinned")
    return problems


def in_steps(change):
    def planted(steps, config):
        change([s for s in steps if s["name"] == "fix-test"][0])
    return planted


def other_settings_in_config(steps, config):
    config["fix_test"]["settings_file"] = "~/.step-runner/other.json"


STEP_PLANTS = [
    ("config.json names another settings file", other_settings_in_config),
    ("the entry names the file with a ~ that the runner does not expand", in_steps(lambda s: s["command"].extend(["--settings", "~/.step-runner/fix-test.json"]))),
    ("the entry names another file", in_steps(lambda s: s["command"].extend(["--settings", str(Path.home() / "elsewhere" / "fix-test.json")]))),
    ("the entry runs another script", in_steps(lambda s: s["command"].__setitem__(1, "components/fix-test/install.sql"))),
    ("the time limit is the default limit of the fix test", in_steps(lambda s: s.__setitem__("timeout_seconds", fix_test.DEFAULT_TIMEOUT_SECONDS))),
    ("the time limit is 301 seconds, over the default and with no margin (P08)", in_steps(lambda s: s.__setitem__("timeout_seconds", 301))),
    ("the command gets a - and every fix test answers precondition (P09)", in_steps(lambda s: s["command"].append("-"))),
]

# The two plants that only the pin of the entry fails (the 301 seconds also leaves no margin), and what they say.
MARGIN_MESSAGE = "the time limit of the entry is under the sqlcmd limit of the fix test, its openssl limit and 15 seconds"
STEP_MESSAGES = {
    STEP_PLANTS[-2][0]: [MARGIN_MESSAGE, "the fix-test entry is not the one that was pinned"],
    STEP_PLANTS[-1][0]: ["the fix-test entry is not the one that was pinned"],
}


class StepEntryTests(unittest.TestCase):
    """The fix-test entry of engines/step-runner/steps.json and the openssl limit of run_openssl. They came from the n8n workflow test
    that went with the hand export (PR 288 review, High 1): none of them reads the export, they read steps.json, config.json and
    fix_test.py. problems_time_limits checks the same limits from the fix test's side."""

    def test_the_fix_test_reads_the_settings_file_that_config_json_names_and_has_a_limit_over_its_default(self):
        self.assertEqual(settings_problems(STEPS_LIST, CONFIG), [])

    def test_every_planted_defect_of_the_steps_file_fails_its_case(self):
        for what, plant in STEP_PLANTS:
            with self.subTest(plant=what):
                copy_steps, copy_config = json.loads(json.dumps(STEPS_LIST)), json.loads(json.dumps(CONFIG))
                plant(copy_steps, copy_config)
                self.assertNotEqual((copy_steps, copy_config), (STEPS_LIST, CONFIG))
                self.assertNotEqual(settings_problems(copy_steps, copy_config), [])
                if what in STEP_MESSAGES:
                    self.assertEqual(settings_problems(copy_steps, copy_config), STEP_MESSAGES[what])

    def test_the_limit_of_the_entry_covers_the_sqlcmd_limit_the_openssl_limit_and_15_seconds_whichever_of_them_the_fix_test_raises(self):
        self.assertEqual(settings_problems(STEPS_LIST, CONFIG, 300, 30), [])
        # X1 and X2 of field-2: the fix test raises the limit of its sqlcmd call to 330, or of its openssl call to 60
        self.assertEqual(settings_problems(STEPS_LIST, CONFIG, 330, 30), [MARGIN_MESSAGE])
        self.assertEqual(settings_problems(STEPS_LIST, CONFIG, 300, 60), [MARGIN_MESSAGE])
        # The three parts named in fix_test.py add up to the pinned entry, so a margin that is cut to 0 or raised is seen (#175, #158). The
        # check above is only a floor, and 300 + 30 + 0 is still under 345.
        self.assertEqual(fix_test.DEFAULT_TIMEOUT_SECONDS + fix_test.OPENSSL_TIMEOUT_SECONDS + fix_test.START_UP_MARGIN_SECONDS,
                         FIX_TEST_ENTRY["timeout_seconds"])

    def test_the_openssl_call_of_the_fix_test_uses_the_limit_that_the_entry_is_checked_against(self):
        seen = {}

        def fake_run(command, **kwargs):
            seen.update(kwargs)

        real = fix_test.subprocess.run
        fix_test.subprocess.run = fake_run
        try:
            fix_test.run_openssl(["openssl", "version"])
        finally:
            fix_test.subprocess.run = real
        self.assertEqual(seen["timeout"], fix_test.OPENSSL_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
