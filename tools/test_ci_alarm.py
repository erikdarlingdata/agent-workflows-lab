"""Cases for the alarm job of .github/workflows/ci.yml and of .github/workflows/repeat-timed.yml.

    python tools/test_ci_alarm.py

The alarm opens one issue, or comments on it while it is open, when a push to main or a daily run is not green. Two things must hold
and each has cases here. The job: it runs for the schedule (and a push to main, in ci.yml) only and never for a pull request, it
reads the result of the last job of its workflow and runs when that is anything but success, and it is the only job with a write
permission (issues, and nothing else). The script: run under bash with a stand-in gh, it opens the issue when none is open, comments
on the first one when one is, and treats every value as data (a value with shell syntax in it runs nothing and is written as text).
Then the planted defects: each one is the workflow with one exact edit, and the cases must report a problem for it. The script cases
run on bash only, so a laptop with no bash on Windows checks the job and not the script. Python 3.10 or later, standard library only.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
WORKFLOWS = HERE.parent / ".github" / "workflows"
TITLE = "CI: a main or nightly run is not green"

# (workflow file, the job the alarm waits for, the event test of the alarm's `if` without the result test)
ALARMS = [
    ("ci.yml", "ci-ok", "(github.event_name == 'schedule' || (github.event_name == 'push' && github.ref == 'refs/heads/main'))"),
    ("repeat-timed.yml", "repeat-ok", "github.event_name == 'schedule'"),
]


def jobs_of(text):
    """{job name: its text} of the jobs section of a workflow file."""
    lines = text.split("\n")
    jobs, name = {}, None
    for line in lines[lines.index("jobs:") + 1:]:
        found = re.fullmatch(r"  ([\w-]+):\s*", line)
        if found:
            name = found.group(1)
            jobs[name] = ""
        elif name:
            jobs[name] += line + "\n"
    return jobs


def if_of(job):
    """The `if:` of a job at four spaces, on one line or as a `>-` block, with its spaces folded to single ones."""
    lines = job.split("\n")
    start = next((i for i, line in enumerate(lines) if line.startswith("    if:")), None)
    if start is None:
        return None
    first = lines[start][len("    if:"):].strip()
    if first not in (">-", ">"):
        return " ".join(first.split())
    body = []
    for line in lines[start + 1:]:
        if not line.startswith("      "):
            break
        body.append(line.strip())
    return " ".join(" ".join(body).split())


def run_script(job):
    """The `run: |` block of the alarm job, dedented, or None."""
    lines = job.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip() == "run: |"), None)
    if start is None:
        return None
    indent = len(lines[start]) - len(lines[start].lstrip())
    body = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


def alarm_problems(text, needed, event_test):
    """What is wrong with the alarm job of a workflow text: what it waits for, when it runs, what it may write, and where its values
    come from."""
    jobs = jobs_of(text)
    job = jobs.get("alarm")
    if job is None:
        return ["the workflow has no alarm job"]
    problems = []
    if f"    needs: [{needed}]\n" not in job:
        problems.append(f"the alarm does not need exactly {needed}")
    condition = if_of(job)
    wanted = f"always() && needs.{needed}.result != 'success' && {event_test}"
    if condition != wanted:
        problems.append(f"the `if` of the alarm is {condition!r}, wanted {wanted!r}")
    permissions = re.search(r"^    permissions:\n((?:      .*\n)+)", job, re.MULTILINE)
    if not permissions or permissions.group(1) != "      contents: read\n      issues: write\n":
        problems.append("the alarm permissions are not exactly contents: read and issues: write")
    if "pull_request" in job or "workflow_run" in job:
        problems.append("the alarm reads a pull request or a workflow_run")
    script = run_script(job)
    if script is None:
        problems.append("the alarm has no run: | block")
    elif "${{" in script:
        problems.append("the alarm script holds an expression")
    env = re.search(r"^        env:\n((?:          .*\n)+)", job, re.MULTILINE)
    values = dict(re.findall(r"^          (\w+): (.*)$", env.group(1), re.MULTILINE)) if env else {}
    allowed = {"GH_TOKEN": "${{ github.token }}", "GH_REPO": "${{ github.repository }}", "ALARM_TITLE": f'"{TITLE}"',
               "WORKFLOW": "${{ github.workflow }}", "EVENT": "${{ github.event_name }}", "SHA": "${{ github.sha }}", "NEEDED": needed,
               "RESULT": f"${{{{ needs.{needed}.result }}}}",
               "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"}
    if values != allowed:
        problems.append(f"the env of the alarm step is {values!r}, wanted {allowed!r}")
    if "uses:" in job:
        problems.append("the alarm uses an action, and it needs none")
    # No other job of the workflow, and not the workflow itself, can write.
    outside = text.replace(job.rstrip("\n"), "")
    problems += [f"a permission of write outside the alarm: {line.strip()}" for line in outside.split("\n")
                 if not line.strip().startswith("#") and re.search(r":\s*write\b", line)]
    return problems


GH_PY = """import json, os, sys
with open(os.path.join(os.environ["STUB_DIR"], "gh.log"), "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["issue", "list"]:
    sys.stdout.write(os.environ.get("STUB_LIST", ""))
"""


def run_alarm(script, listed, values):
    """(exit code, the calls of gh as lists of arguments, the files left in the folder the script ran in) of the script under bash -e
    -o pipefail, with a gh that logs its arguments and prints `listed` for `issue list`."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        (root / "bin").mkdir()
        (root / "work").mkdir()
        (root / "gh_stub.py").write_text(GH_PY, encoding="utf-8")
        stub = root / "bin" / "gh"
        stub.write_text(f'#!/bin/sh\nexec "{pathlib.Path(sys.executable).as_posix()}" "{(root / "gh_stub.py").as_posix()}" "$@"\n', encoding="utf-8")
        stub.chmod(0o755)
        (root / "step.sh").write_text(script, encoding="utf-8")
        env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ.get("PATH", ""), STUB_DIR=str(root), STUB_LIST=listed, **values)
        done = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "../step.sh"], cwd=root / "work", env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        log = root / "gh.log"
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return done.returncode, calls, sorted(p.name for p in (root / "work").iterdir())


VALUES = {"GH_TOKEN": "t", "GH_REPO": "o/r", "ALARM_TITLE": TITLE, "WORKFLOW": "ci", "EVENT": "schedule",
          "SHA": "0123456789abcdef0123456789abcdef01234567", "NEEDED": "ci-ok", "RESULT": "failure",
          "RUN_URL": "https://github.com/o/r/actions/runs/42"}
BODY = "Workflow: ci\nEvent: schedule\nCommit: 0123456\nResult of ci-ok: failure\nRun: https://github.com/o/r/actions/runs/42\n"
LIST_CALL = ["issue", "list", "--state", "open", "--limit", "500", "--json", "number,title", "--jq",
             ".[] | select(.title == env.ALARM_TITLE) | .number"]
HOSTILE = '"; touch pwned; echo "$(touch pwned2) `touch pwned3`'


def script_problems(script):
    """What the script gets wrong, one line for each scenario. The step runs on ubuntu. On Windows only a Git Bash runs it (the bash
    in System32 starts WSL, which cannot see these paths), and a machine with no other bash checks nothing here."""
    bash = shutil.which("bash")
    if os.name == "nt" and (bash is None or "system32" in bash.lower()):
        return []
    if bash is None:
        return ["bash is not on the PATH, so the script cannot be run"]
    problems = []
    scenarios = [
        ("no issue is open", "", [LIST_CALL, ["issue", "create", "--title", TITLE, "--body", BODY]], VALUES),
        ("one issue is open", "7\n", [LIST_CALL, ["issue", "comment", "7", "--body", BODY]], VALUES),
        ("two issues are open, the first one is used", "7\n9\n", [LIST_CALL, ["issue", "comment", "7", "--body", BODY]], VALUES),
        ("a cancelled run is written as cancelled", "", [LIST_CALL, ["issue", "create", "--title", TITLE,
                                                                       "--body", BODY.replace("failure", "cancelled")]], dict(VALUES, RESULT="cancelled")),
    ]
    for name, listed, want_calls, values in scenarios:
        code, calls, files = run_alarm(script, listed, values)
        if (code, calls, files) != (0, want_calls, []):
            problems.append(f"{name}: exit code {code}, calls {calls!r}, files {files!r}, wanted {want_calls!r}")
    # Shell syntax in a value is text. It runs nothing, and the body holds it as it is.
    code, calls, files = run_alarm(script, "", dict(VALUES, WORKFLOW=HOSTILE))
    if code != 0 or files != [] or len(calls) != 2 or HOSTILE not in calls[1][-1]:
        problems.append(f"a value with shell syntax: exit code {code}, files {files!r}, calls {calls!r}")
    return problems


def alarm_cases():
    """(problems of each alarm job, problems of its script) for the two workflows."""
    problems = []
    for name, needed, event_test in ALARMS:
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        problems += [f"{name}: {p}" for p in alarm_problems(text, needed, event_test)]
        script = run_script(jobs_of(text).get("alarm", ""))
        if script is not None:
            problems += [f"{name}: {p}" for p in script_problems(script)]
    return problems


# (name, the workflow, the exact text to replace once, its replacement): the alarm job must report a problem.
PLANTS = [
    ("the alarm runs for a pull request", "ci.yml", "      && (github.event_name == 'schedule' ||", "      && (github.event_name == 'pull_request' || github.event_name == 'schedule' ||"),
    ("the alarm runs for any push", "ci.yml", "'schedule' || (github.event_name == 'push' && github.ref == 'refs/heads/main'))\n    runs-on", "'schedule' || github.event_name == 'push')\n    runs-on"),
    ("the alarm runs for a manual run", "ci.yml", "      && (github.event_name == 'schedule' ||", "      && (github.event_name == 'workflow_dispatch' || github.event_name == 'schedule' ||"),
    ("the alarm does not run after a failure", "ci.yml", "      always() && needs.ci-ok.result != 'success'\n", "      needs.ci-ok.result != 'success'\n"),
    ("the alarm runs when ci-ok succeeded", "ci.yml", "needs.ci-ok.result != 'success'", "needs.ci-ok.result != 'cancelled'"),
    ("the alarm waits for a job that is not the last", "ci.yml", "    needs: [ci-ok]\n", "    needs: [linux]\n"),
    ("the alarm can write the repository", "ci.yml", "      contents: read\n      issues: write\n", "      contents: write\n      issues: write\n"),
    ("the alarm can write pull requests", "ci.yml", "      issues: write\n", "      issues: write\n      pull-requests: write\n"),
    ("the alarm has no permission block", "ci.yml", "    permissions:\n      contents: read\n      issues: write\n", ""),
    ("another job can write", "ci.yml", "    permissions:\n      actions: read\n      contents: read\n", "    permissions:\n      actions: read\n      contents: write\n"),
    ("the alarm reads a branch name", "ci.yml", "          WORKFLOW: ${{ github.workflow }}\n", "          WORKFLOW: ${{ github.head_ref }}\n"),
    ("the alarm reads a commit message", "ci.yml", "          NEEDED: ci-ok\n", "          NEEDED: ci-ok\n          MESSAGE: ${{ github.event.head_commit.message }}\n"),
    ("the alarm script holds an expression", "ci.yml", '"$EVENT" "${SHA:0:7}"', '"${{ github.event_name }}" "${SHA:0:7}"'),
    ("the alarm never comments", "ci.yml", '[ -n "$number" ]', '[ -z "$number" ]'),
    ("the alarm always opens a new issue", "ci.yml", '          if [ -n "$number" ]; then\n            gh issue comment "$number" --body "$body"\n          else\n            gh issue create --title "$ALARM_TITLE" --body "$body"\n          fi\n',
     '          gh issue create --title "$ALARM_TITLE" --body "$body"\n'),
    ("the alarm runs the value of a field", "ci.yml", 'gh issue create --title "$ALARM_TITLE" --body "$body"', 'eval "gh issue create --title \\"$ALARM_TITLE\\" --body \\"$body\\" $WORKFLOW"'),
    ("the alarm lists only the first 30 issues", "ci.yml", "--limit 500", "--limit 30"),
    ("the alarm opens a differently titled issue", "ci.yml", '          ALARM_TITLE: "CI: a main or nightly run is not green"\n', '          ALARM_TITLE: "CI: a main or nightly run is not green $RESULT"\n'),
    ("the repeat alarm runs for a manual run", "repeat-timed.yml", "needs.repeat-ok.result != 'success' && github.event_name == 'schedule'", "needs.repeat-ok.result != 'success'"),
    ("the repeat alarm runs for a pull request", "repeat-timed.yml", "github.event_name == 'schedule'\n    runs-on", "github.event_name == 'pull_request'\n    runs-on"),
    ("the repeat alarm waits for repeat", "repeat-timed.yml", "    needs: [repeat-ok]\n", "    needs: [repeat]\n"),
    ("the repeat alarm can write the repository", "repeat-timed.yml", "      contents: read\n      issues: write\n", "      contents: write\n      issues: write\n"),
]


def plant_problems(name, workflow, old, new):
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    if text.count(old) != 1:
        return [f"plant {name!r}: the text to replace is not in {workflow} exactly once"]
    needed, event_test = next((n, e) for f, n, e in ALARMS if f == workflow)
    planted = text.replace(old, new)
    found = alarm_problems(planted, needed, event_test)
    script = run_script(jobs_of(planted).get("alarm", ""))
    if script is not None:
        found += script_problems(script)
    return found


class Cases(unittest.TestCase):
    def test_the_alarm_jobs_and_their_scripts_have_no_problem(self):
        self.assertEqual(alarm_cases(), [])

    def test_every_plant_is_caught(self):
        for name, workflow, old, new in PLANTS:
            with self.subTest(name):
                found = plant_problems(name, workflow, old, new)
                if found == [] or found[0].startswith("plant "):
                    self.assertNotEqual(found, [], f"plant {name!r} passed")
                    self.fail(found[0])


if __name__ == "__main__":
    unittest.main()
