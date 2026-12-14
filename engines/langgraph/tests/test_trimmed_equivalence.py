"""The trimmed workflow file and the whole-record file give the same answers (#276): `python engines/langgraph/tests/test_trimmed_equivalence.py`.

workflows/morning-check.json gives build, variants_input, approvals, history and write only the part of each loop's records that
the step reads (`servers` cut to its names, `investigations` without tool_data and the check input, and no `logs` input for build,
which reads the `log_controls` of each server's lite-to-gate answer instead). That is only safe if no step reads what was cut. This
test runs the interpreter twice on each recorded night, once on the shipped file and once on a copy that gives every step the
whole records (the trimmed forms put back to the plain loop id, and `logs` put back in build's input), and then runs the five real
steps on the body each file sent and requires the same answer, as `json.dumps` text with sorted keys, from both.

The nights are the two that the offline tests of this folder run the real steps on: lab-night-1 of engines/lite-replay (the harness of
test_trimmed_night.py) and the synthetic night of test_offline.py (night a: two servers, one Query Store regression, three findings,
whose investigations are the stand-ins of stub_step.py). The synthetic night runs a second time with investigations that answer
`unavailable` with a message (partial_investigation_step.py), since no investigation of the first two is partly checked, and the
report step reads the messages of one that is. The other synthetic nights of test_offline.py (b to f) are the same data on
other dates with other approval cases, so they add no records.

Each file's steps run on the bodies of its own interpreter run, so the steps are real and the write is write_report.py (the write step
of the file, morning-check-write-report-with-ledger, is a stand-in on these harnesses: ledger_step.py needs a ledger database, and
test_offline.py's refused_build_case runs write_report.py the same way on the body that the interpreter sent, without the two
ledger keys). The one thing that is not from the records is the clock: `now` of the approvals body and `run_at` of the write body are
read when the step runs, and the approvals answer inside the write body holds the times made from that `now`, so they differ between
the two interpreter runs. The new body takes those three values (CLOCK) from the whole one, and nothing else is copied over. Any other difference between the two bodies, outside the three trimmed inputs, fails the test on its own.
"""

import json
import re
import subprocess
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_offline as off  # noqa: E402
import test_trimmed_night as tn  # noqa: E402

ROOT = off.ROOT
BUILD, VARIANTS, APPROVALS = "morning-check-build-findings", tn.VARIANTS, tn.APPROVALS
HISTORY, WRITE = tn.HISTORY, tn.WRITE
FIVE = {"build": BUILD, "variants_input": VARIANTS, "approvals": APPROVALS, "history": HISTORY, "write": WRITE}
# The command of each of the five, as the runner's own steps.json gives it (the write is the report step under the ledger step).
WRITE_REPORT = "morning-check-write-report"
TRIMMED_INPUTS = ("servers", "investigations", "logs")
# Read from the clock: the values taken from the whole body into the new one. `now` of the approvals body and `run_at` of the write
# body are read when the step runs. The `approvals` input of the write is the answer of the approvals step, whose created_at and
# expires_at come from that `now`, so they differ between the two runs (the answer of the approvals step is compared on its own).
CLOCK = {"approvals": ("now",), "write": ("run_at", "approvals")}
LEDGER_KEYS = ("ledger_run_key", "rerun")
# A path up to the folder of one run's copy of the runner root (the temp folders that this file and test_trimmed_night.py make).
RUN_FOLDER = re.compile(r"[^\"]*?lg-(?:trim|eq)-[^\\/\"]+(?:\\\\|\\|/)+repo")


whole_copy = tn.whole_copy


def synthetic_night(workflow, partial=False):
    """One run of night a of test_offline.py under `workflow`, up to its approval wait: (exit code, calls, stderr tail). With
    `partial`, every investigation answers `unavailable` with a message (partial_investigation_step.py), the answer whose messages
    the report step shows and whose `investigation.output.messages` a wrong trim would take out."""
    d = lab_folder("lg-eq-")
    repo = off.copy_runner_root(d)
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    steps = [{"name": s["name"], "timeout_seconds": s["timeout_seconds"],
              "command": ([sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
                          if s["name"] in off.REAL else
                          [sys.executable, str(HERE / "partial_investigation_step.py")] if partial and s["name"] == "investigation-step"
                          else [sys.executable, str(HERE / "stub_step.py"), s["name"]])}
             for s in real]
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    end = off.NIGHTS["nighta"]
    (d / "lite-nighta.json").write_text(json.dumps(off.lite_replay(end)), encoding="utf-8")
    (d / "request-nighta.json").write_text(json.dumps({"window_end": end}), encoding="utf-8")
    (d / "home" / ".step-runner").mkdir(parents=True)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(
        json.dumps({**off.SETTINGS, "result_dir": str(d / "home" / "fix-results")}), encoding="utf-8")
    port = off.free_port()
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key")], cwd=repo,
                                  env=off.home_env(d / "home", STUB_DIR=str(d)), stdout=subprocess.DEVNULL, stderr=log)
    try:
        if not off.wait_health(port, d):
            return None, [], "the runner did not answer /health"
        cmd = [sys.executable, str(off.ENGINE / "interpreter.py"), "--workflow", str(workflow), "run", "--thread", "nighta",
               "--checkpoints", str(d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{port}",
               "--key-file", str(d / "key"), "--steps", str(d / "steps.json"), "--lite-replay", str(d / "lite-nighta.json"),
               "--request", str(d / "request-nighta.json")]
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=300)
        return p.returncode, off.calls(d), p.stderr[-300:]
    finally:
        runner.terminate()
        runner.wait(timeout=15)


def lab_night(workflow):
    return tn.night(workflow)


def partial_night(workflow):
    return synthetic_night(workflow, partial=True)


CASES = {"lab-night-1": lab_night, "night-a": synthetic_night, "night-a-partial": partial_night}


def one_body(cs, step):
    """The body of the one call of `step`, or None when the run made no such call or more than one."""
    mine = [c["body"] for c in cs if c["step"] == step]
    return mine[0] if len(mine) == 1 and isinstance(mine[0], dict) else None


def normalized(new, whole, name):
    """The new body with the clock values of the whole body, and the names of its top-level keys that still differ from the whole
    body's outside the three trimmed inputs."""
    out = dict(new)
    for key in CLOCK.get(name, ()):
        if key in whole:
            out[key] = whole[key]
    # The two ledger keys are not read by the report step (answer_of takes them out, as ledger_step.py does). The folder of a run's
    # runner copy is in the paths that the approvals answer holds (approval_file), and it is a new folder for each run.
    def text(value):
        return RUN_FOLDER.sub("<run>", json.dumps(value, sort_keys=True))

    differ = {k: first_difference(text(whole.get(k)), text(out.get(k))) for k in sorted(set(out) | set(whole))
              if k not in TRIMMED_INPUTS + LEDGER_KEYS and text(out.get(k)) != text(whole.get(k))}
    return out, differ


def answer_of(repo, home, name, body):
    """json.dumps text (sorted keys) of what the real step `name` answers to `body`, run in the runner copy `repo`, with the report
    file of the write put in the place of its path. The repo path is taken out of every text, so two copies read alike."""
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    command = next(s["command"] for s in real if s["name"] == (WRITE_REPORT if name == "write" else FIVE[name]))
    if name == "write":
        body = {k: v for k, v in body.items() if k not in LEDGER_KEYS}
    p = subprocess.run([sys.executable, *command[1:]], cwd=repo, input=json.dumps(body), capture_output=True, text=True,
                       timeout=120, env=off.home_env(home))
    try:
        out = json.loads(p.stdout)
    except ValueError:
        return f"exit {p.returncode} no JSON: {p.stdout[-200:]!r} {p.stderr[-200:]!r}"
    if name == "write":
        for key in ("md_path", "json_path", "path"):
            given = out.get(key) if isinstance(out, dict) else None
            if isinstance(given, str) and Path(given).exists():
                out[key + "_text"] = Path(given).read_text(encoding="utf-8")
    text = json.dumps(out, sort_keys=True)
    for root in (str(repo), str(repo).replace("\\", "\\\\"), str(repo).replace("\\", "/")):
        text = text.replace(root, "<root>")
    return f"exit {p.returncode} {text}"


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}"[:1800], flush=True)
    return ok


def first_difference(a, b):
    n = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return f"at character {n}: {a[max(0, n - 60):n + 120]!r} against {b[max(0, n - 60):n + 120]!r}"


def case(label, run):
    scratch = lab_folder("lg-eq-wf-")
    whole_file = whole_copy(scratch / "morning-check-whole.json")
    rc_n, cs_n, err_n = run(off.WORKFLOW)
    rc_w, cs_w, err_w = run(whole_file)
    body_n = {n: one_body(cs_n, FIVE[n]) for n in FIVE}
    body_w = {n: one_body(cs_w, FIVE[n]) for n in FIVE}
    ran = rc_n == 0 and rc_w == 0 and all(body_n.values()) and all(body_w.values())
    if not flag(f"trimmed-equivalence-{label}-ran", ran,
                f"exit {rc_n} (shipped) and {rc_w} (whole), the five bodies {[n for n in FIVE if not body_n[n]]} and "
                f"{[n for n in FIVE if not body_w[n]]} missing, err {err_n!r} {err_w!r}"):
        return False
    # Two copies of the runner root, so the whole file's steps and the trimmed file's steps each write to their own report folder.
    d = lab_folder("lg-eq-steps-")
    repo_w, repo_n = off.copy_runner_root(d / "w"), off.copy_runner_root(d / "n")
    for side in ("w", "n"):
        # The settings file of the fix test, which the variants and approvals steps read from the home of the account.
        (d / side / "home" / ".step-runner").mkdir(parents=True)
        (d / side / "home" / ".step-runner" / "fix-test.json").write_text(json.dumps(
            {**off.SETTINGS, "copy_of": "StackOverflow2013", "result_dir": str(d / side / "home" / "fix-results")}),
            encoding="utf-8")
    ok = True
    for name in FIVE:
        new, differ = normalized(body_n[name], body_w[name], name)
        a_w = answer_of(repo_w, d / "w" / "home", name, body_w[name])
        a_n = answer_of(repo_n, d / "n" / "home", name, new)
        same = a_w == a_n
        # An answer that is no JSON is the same failure twice, so it is not an equal answer.
        ok &= flag(f"trimmed-equivalence-{label}-{name}", same and not differ and "no JSON" not in a_w,
                   f"answers equal {same} ({len(a_w)} and {len(a_n)} characters), other body keys that differ {differ}, "
                   f"the whole answer starts {a_w[:90]!r}"
                   f"{'' if same else ' ' + first_difference(a_w, a_n)}")
    return ok


def main():
    ok = True
    for label, run in CASES.items():
        ok &= case(label, run)
    return 0 if ok else 1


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
    sys.exit(run_and_clean(main))
