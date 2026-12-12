"""Cases for the alarm job of .github/workflows/ci.yml and of .github/workflows/repeat-timed.yml.

    python tools/test_ci_alarm.py

The alarm opens one issue, or comments on it while it is open, when a push to main or a daily run is not green. Two things must hold
and each has cases here. The job: it runs for the schedule (and a push to main, in ci.yml) only and never for a pull request, it
reads the result of the last job of its workflow and runs when that is anything but success, and it is the only job with a write
permission (issues, and nothing else). The script: run under bash with a stand-in gh, it opens the issue when none is open, comments
on the first one when one is, and treats every value as data (a value with shell syntax in it runs nothing and is written as text).
The alarm issue is the one with the fixed title that the Actions account opened: an issue with the title from anyone else is not used.
The alarm's group (ci-alarm-issue, never cancelled), timeout and runner are read too. mutation.yml has cases of its own: the events
that start a report (opened ready, marked ready, labeled `mutation`) and which runs share a group (a skipped run has a group of its
own, so it never cancels a report that is running), each evaluated for a table of events.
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
    # The group serialises two alarms (ci.yml and repeat-timed.yml share it), so two reds that land together do not each open the
    # issue, and a running alarm is never cancelled. The runner and the timeout are the same in both files.
    if "    concurrency:\n      group: ci-alarm-issue\n      cancel-in-progress: false\n" not in job:
        problems.append("the alarm is not in the group ci-alarm-issue with cancel-in-progress false")
    if "    timeout-minutes: 5\n" not in job:
        problems.append("the alarm has no timeout of 5 minutes")
    if "    runs-on: ubuntu-24.04\n" not in job:
        problems.append("the alarm does not run on ubuntu-24.04")
    # No other job of the workflow, and not the workflow itself, can write.
    outside = text.replace(job.rstrip("\n"), "")
    problems += [f"a permission of write outside the alarm: {line.strip()}" for line in outside.split("\n")
                 if not line.strip().startswith("#") and re.search(r":\s*write\b", line)]
    return problems


# The stand-in gh logs its arguments. For `issue list` it reads the open issues as gh prints them with --json number,title,author (the
# author of an issue the Actions token opened is {"is_bot": true, "login": "app/github-actions"}, read from a real list) and prints
# the number of each one the --jq text it was given selects: the title is the one in ALARM_TITLE, and the author is the Actions
# account only when the text asks for it. It writes bytes, so the lines end in a bare newline on Windows too (a text-mode write
# there ends them in CR LF, and the number the script then reads carries a CR).
GH_PY = """import json, os, sys
with open(os.path.join(os.environ["STUB_DIR"], "gh.log"), "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["issue", "list"]:
    jq = sys.argv[sys.argv.index("--jq") + 1] if "--jq" in sys.argv else ""
    for issue in json.loads(os.environ.get("STUB_LIST", "[]")):
        if issue["title"] != os.environ["ALARM_TITLE"]:
            continue
        if '.author.login == "app/github-actions"' in jq and issue["author"]["login"] != "app/github-actions":
            continue
        sys.stdout.buffer.write((str(issue["number"]) + "\\n").encode("utf-8"))
"""


def issue(number, login="app/github-actions", title=TITLE):
    """One open issue as the list prints it."""
    return {"number": number, "title": title, "author": {"is_bot": login.startswith("app/"), "login": login}}


def run_alarm(script, listed, values):
    """(exit code, the calls of gh as lists of arguments, the files left in the folder the script ran in) of the script under bash -e
    -o pipefail, with a gh that logs its arguments and, for `issue list`, prints the numbers it selects from `listed` (a list of
    issues, see issue())."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        (root / "bin").mkdir()
        (root / "work").mkdir()
        (root / "gh_stub.py").write_text(GH_PY, encoding="utf-8")
        stub = root / "bin" / "gh"
        stub.write_text(f'#!/bin/sh\nexec "{pathlib.Path(sys.executable).as_posix()}" "{(root / "gh_stub.py").as_posix()}" "$@"\n', encoding="utf-8")
        stub.chmod(0o755)
        (root / "step.sh").write_text(script, encoding="utf-8")
        env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ.get("PATH", ""), STUB_DIR=str(root), STUB_LIST=json.dumps(listed), **values)
        done = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "../step.sh"], cwd=root / "work", env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        log = root / "gh.log"
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return done.returncode, calls, sorted(p.name for p in (root / "work").iterdir())


VALUES = {"GH_TOKEN": "t", "GH_REPO": "o/r", "ALARM_TITLE": TITLE, "WORKFLOW": "ci", "EVENT": "schedule",
          "SHA": "0123456789abcdef0123456789abcdef01234567", "NEEDED": "ci-ok", "RESULT": "failure",
          "RUN_URL": "https://github.com/o/r/actions/runs/42"}
BODY = "Workflow: ci\nEvent: schedule\nCommit: 0123456\nResult of ci-ok: failure\nRun: https://github.com/o/r/actions/runs/42"
LIST_CALL = ["issue", "list", "--state", "open", "--limit", "500", "--json", "number,title,author", "--jq",
             '.[] | select(.title == env.ALARM_TITLE and .author.login == "app/github-actions") | .number']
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
        ("no issue is open", [], [LIST_CALL, ["issue", "create", "--title", TITLE, "--body", BODY]], VALUES),
        ("one issue is open", [issue(7)], [LIST_CALL, ["issue", "comment", "7", "--body", BODY]], VALUES),
        ("two issues are open, the first one is used", [issue(7), issue(9)], [LIST_CALL, ["issue", "comment", "7", "--body", BODY]], VALUES),
        # The same title from a person is not the alarm issue: a new one opens, and the person's issue gets no comment.
        ("an issue with the title from a person is not used", [issue(7, "someone")],
         [LIST_CALL, ["issue", "create", "--title", TITLE, "--body", BODY]], VALUES),
        ("the first issue with the title is a person's, the second the alarm's", [issue(7, "someone"), issue(9)],
         [LIST_CALL, ["issue", "comment", "9", "--body", BODY]], VALUES),
        ("an issue of the Actions account with another title is not used", [issue(7, title="another title")],
         [LIST_CALL, ["issue", "create", "--title", TITLE, "--body", BODY]], VALUES),
        ("a cancelled run is written as cancelled", [], [LIST_CALL, ["issue", "create", "--title", TITLE,
                                                                       "--body", BODY.replace("failure", "cancelled")]], dict(VALUES, RESULT="cancelled")),
    ]
    for name, listed, want_calls, values in scenarios:
        code, calls, files = run_alarm(script, listed, values)
        if (code, calls, files) != (0, want_calls, []):
            problems.append(f"{name}: exit code {code}, calls {calls!r}, files {files!r}, wanted {want_calls!r}")
    # Shell syntax in a value is text. It runs nothing, and the body holds it as it is.
    code, calls, files = run_alarm(script, [], dict(VALUES, WORKFLOW=HOSTILE))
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
    ("the alarm lists only the first 30 issues", "ci.yml", "--limit 500 --json", "--limit 30 --json"),
    ("the alarm opens a differently titled issue", "ci.yml", '          ALARM_TITLE: "CI: a main or nightly run is not green"\n', '          ALARM_TITLE: "CI: a main or nightly run is not green $RESULT"\n'),
    ("the repeat alarm runs for a manual run", "repeat-timed.yml", "needs.repeat-ok.result != 'success' && github.event_name == 'schedule'", "needs.repeat-ok.result != 'success'"),
    ("the repeat alarm runs for a pull request", "repeat-timed.yml", "github.event_name == 'schedule'\n    runs-on", "github.event_name == 'pull_request'\n    runs-on"),
    ("the repeat alarm waits for repeat", "repeat-timed.yml", "    needs: [repeat-ok]\n", "    needs: [repeat]\n"),
    ("the repeat alarm can write the repository", "repeat-timed.yml", "      contents: read\n      issues: write\n", "      contents: write\n      issues: write\n"),
    # An issue any account opened with the title is not the alarm issue. Each of these runs the real script, so a script that finds
    # the issue by title alone comments on a person's issue, and one that reads another login form finds none and opens a new one.
    ("the alarm finds its issue by title alone", "ci.yml", ' and .author.login == "app/github-actions")', ")"),
    ("the alarm reads the author in another form", "ci.yml", '.author.login == "app/github-actions"', '.author.login == "github-actions"'),
    ("the alarm does not ask for the author", "ci.yml", "--json number,title,author", "--json number,title"),
    ("the repeat alarm finds its issue by title alone", "repeat-timed.yml", ' and .author.login == "app/github-actions")', ")"),
    ("the repeat alarm reads the author in another form", "repeat-timed.yml", '.author.login == "app/github-actions"', '.author.login == "github-actions"'),
    # The group and the timeout of the alarm.
    ("the alarm has no concurrency block", "ci.yml", "    concurrency:\n      group: ci-alarm-issue\n      cancel-in-progress: false\n", ""),
    ("the alarm cancels a running alarm", "ci.yml", "      group: ci-alarm-issue\n      cancel-in-progress: false\n", "      group: ci-alarm-issue\n      cancel-in-progress: true\n"),
    ("the alarm has a group for each run", "ci.yml", "      group: ci-alarm-issue\n", "      group: ci-alarm-${{ github.run_id }}\n"),
    ("the alarm has a timeout of 6 hours", "ci.yml", "    timeout-minutes: 5\n    concurrency:", "    timeout-minutes: 360\n    concurrency:"),
    ("the alarm runs on ubuntu-latest", "ci.yml", "    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    concurrency:", "    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    concurrency:"),
    ("the repeat alarm has no concurrency block", "repeat-timed.yml", "    concurrency:\n      group: ci-alarm-issue\n      cancel-in-progress: false\n", ""),
    ("the repeat alarm cancels a running alarm", "repeat-timed.yml", "      group: ci-alarm-issue\n      cancel-in-progress: false\n", "      group: ci-alarm-issue\n      cancel-in-progress: true\n"),
    ("the repeat alarm has a group for each run", "repeat-timed.yml", "      group: ci-alarm-issue\n", "      group: ci-alarm-${{ github.run_id }}\n"),
    ("the repeat alarm has a timeout of 6 hours", "repeat-timed.yml", "    timeout-minutes: 5\n    concurrency:", "    timeout-minutes: 360\n    concurrency:"),
    ("the repeat alarm runs on ubuntu-latest", "repeat-timed.yml", "    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    concurrency:", "    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    concurrency:"),
]


# ---- mutation.yml (#673): when a report starts, and which runs share a group

MUTATION_TYPES = ["labeled", "opened", "ready_for_review"]
# (the action, whether the pull request is a draft, the label, whether the job runs). `opened` of a draft and a label on a draft
# start no job, and neither does a label other than `mutation`; a pull request opened ready, marked ready and labeled `mutation` do.
MUTATION_EVENTS = [
    ("opened", False, "", True), ("opened", True, "", False), ("ready_for_review", False, "", True),
    ("labeled", False, "mutation", True), ("labeled", True, "mutation", False), ("labeled", False, "bug", False),
    ("labeled", True, "bug", False),
]


def top_block(text, key):
    """The lines under a top-level `key:`, comments dropped, as one text (None when there is no such key)."""
    lines = text.split("\n")
    if f"{key}:" not in lines:
        return None
    block = []
    for line in lines[lines.index(f"{key}:") + 1:]:
        if line.strip() and not line.startswith(" ") and not line.startswith("#"):
            break
        if not line.strip().startswith("#"):
            block.append(line)
    return "\n".join(block).strip("\n")


def evaluate(expression, context):
    """A GitHub expression of the kinds mutation.yml uses (&&, ||, ==, !=, true, strings, context names), evaluated for `context`. && and
    || give the operand and not a boolean, in Python as in Actions, so the group text comes out the same."""
    python = " " + expression + " "
    python = python.replace("&&", " and ").replace("||", " or ").replace("!= true", "!= True").replace(" true ", " True ")
    for name in sorted(context, key=len, reverse=True):
        python = python.replace(name, f"context[{name!r}]")
    return eval(python, {"__builtins__": {}}, {"context": context})  # the workflow's own text, as the windows case does


def step_blocks(text):
    """The steps of every job of a workflow text, each as a list of lines: a step starts at a `- ` line and runs to the next line
    that is not indented deeper than that dash."""
    lines = text.split("\n")
    blocks = []
    i = 0
    while i < len(lines):
        found = re.match(r"(\s+)- ", lines[i])
        if not found:
            i += 1
            continue
        indent = len(found.group(1))
        block = [lines[i]]
        i += 1
        while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
            block.append(lines[i])
            i += 1
        blocks.append(block)
    return blocks


def uses_of(text):
    """The value of each `uses:` of a workflow text (an action and its pin)."""
    return re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", text, re.MULTILINE)


def keeps_token(block):
    """True when a step block has no `persist-credentials: false` inside its own `with` block."""
    for n, line in enumerate(block):
        if re.fullmatch(r"\s*(?:- )?with:\s*", line):
            indent = len(line) - len(line.lstrip())
            for inner in block[n + 1:]:
                if inner.strip() and len(inner) - len(inner.lstrip()) <= indent:
                    break
                if inner.strip() == "persist-credentials: false":
                    return False
    return True


def hardening_problems(text, ci_text):
    """The hardening that ci.yml has, read on mutation.yml: the workflow's token may only read the contents, no job asks for more,
    every action is pinned to a 40-hex commit and to one of the commits ci.yml pins, and every checkout keeps no token. A report
    that only reads still runs the tests of the pull request, so a token that can write would let a changed test write."""
    problems = []
    if top_block(text, "permissions") != "  contents: read":
        problems.append(f"the permissions of the workflow are {top_block(text, 'permissions')!r}, wanted contents: read alone")
    for name, job in jobs_of(text).items():
        grants = re.search(r"^    permissions:\n((?:      .*\n)+)", job, re.MULTILINE)
        if grants and grants.group(1) != "      contents: read\n":
            problems.append(f"the job {name} grants {grants.group(1)!r}, wanted nothing beyond contents: read")
        if re.search(r"^    permissions:\s*(write-all|read-all)?\s*$", job, re.MULTILINE) and not grants:
            problems.append(f"the job {name} has a permissions line that is not a block of grants")
    pinned = set(uses_of(ci_text))
    used = uses_of(text)
    if not used:
        problems.append("mutation.yml has no uses: line, so the pins are not checked")
    for value in used:
        if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", value):
            problems.append(f"uses: {value} is not an action at a 40-hex commit")
        elif value not in pinned:
            problems.append(f"uses: {value} is not a commit that ci.yml pins")
    checkouts = [block for block in step_blocks(text) if any(re.match(r"\s*(?:- )?uses:\s*actions/checkout@", line) for line in block)]
    if not checkouts:
        problems.append("mutation.yml has no checkout step, so persist-credentials is not checked")
    problems += ["a checkout step of mutation.yml keeps the token" for block in checkouts if keeps_token(block)]
    return problems


def mutation_problems(text):
    """What is wrong with mutation.yml: the pull request events that start it, the job test, and the group: the runs whose job runs
    share one group per pull request (a new request replaces the report it replaces) and a run whose job is skipped has a group of
    its own (so a label on a draft, or the label `bug`, never cancels a report that is running)."""
    problems = []
    triggers = top_block(text, "on") or ""
    types = re.fullmatch(r"  pull_request:\n    types: \[(.*)\]", triggers)
    if not types:
        return [f"the triggers are {triggers!r}, wanted pull_request with a list of types alone"]
    if sorted(t.strip() for t in types.group(1).split(",")) != MUTATION_TYPES:
        problems.append(f"the pull_request types are [{types.group(1)}], wanted {MUTATION_TYPES}")
    job = jobs_of(text).get("mutation")
    condition = if_of(job) if job else None
    group = re.search(r"^  group: (.*)$", top_block(text, "concurrency") or "", re.MULTILINE)
    if condition is None or not group:
        return problems + ["mutation.yml has no job test or no concurrency group"]
    if "  cancel-in-progress: true" not in (top_block(text, "concurrency") or "").split("\n"):
        problems.append("a new request for a report does not cancel the one it replaces")
    groups_of_running = set()
    for action, draft, label, runs in MUTATION_EVENTS:
        context = {"github.event.pull_request.draft": draft, "github.event.action": action, "github.event.label.name": label,
                   "github.event.pull_request.number": 5, "github.run_id": 900 + len(groups_of_running) + len(label) + int(draft), "github.workflow": "mutation"}
        what = f"{action}, {'draft' if draft else 'ready'}{', label ' + label if label else ''}"
        if bool(evaluate(condition, context)) != runs:
            problems.append(f"{what}: the job {'does not run' if runs else 'runs'}")
        name = re.sub(r"\$\{\{(.*?)\}\}", lambda found: str(evaluate(found.group(1).strip(), context)), group.group(1))
        if runs:
            groups_of_running.add(name)
        elif name.endswith("-report"):
            problems.append(f"{what}: the job is skipped and the run is in the group of the report, {name}")
    if groups_of_running != {"mutation-5-report"}:
        problems.append(f"the runs that start a report are in the groups {sorted(groups_of_running)}, wanted one group for the pull request")
    if re.search(r"^\s+pull_request_target:|^\s+workflow_run:", text, re.MULTILINE):
        problems.append("mutation.yml has a pull_request_target or workflow_run trigger")
    return problems + hardening_problems(text, (WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))


# (name, the exact text to replace once in mutation.yml, its replacement): mutation_problems must report a problem.
MUTATION_GROUP = ("(github.event.pull_request.draft != true && (github.event.action == 'opened' || github.event.action == 'ready_for_review' || "
                  "(github.event.action == 'labeled' && github.event.label.name == 'mutation'))) && 'report' || github.run_id")
MUTATION_PLANTS = [
    ("the label test accepts any label", "(github.event.action == 'labeled' && github.event.label.name == 'mutation'))\n    runs-on", "github.event.action == 'labeled')\n    runs-on"),
    ("a push to a pull request starts a report", "types: [opened, ready_for_review, labeled]", "types: [opened, synchronize, ready_for_review, labeled]"),
    ("a pull request opened ready starts none", "types: [opened, ready_for_review, labeled]", "types: [ready_for_review, labeled]"),
    ("the group is the same for every run", "&& 'report' || github.run_id }}", "&& 'report' || 'report' }}"),
    ("a label on a draft cancels a report", MUTATION_GROUP,
     "github.event.action == 'labeled' && github.event.label.name != 'mutation' && github.run_id || 'report'"),
    ("a draft opened starts a report", "      github.event.pull_request.draft != true\n      && (", "      true\n      && ("),
    ("a new request does not cancel the report", "  cancel-in-progress: true", "  cancel-in-progress: false"),
    ("a pull_request_target trigger", "  pull_request:\n", "  pull_request_target:\n    types: [opened]\n  pull_request:\n"),
    ("the token of the workflow can write", "permissions:\n  contents: read\n\njobs:", "permissions:\n  contents: write\n\njobs:"),
    ("the workflow has no permissions block", "permissions:\n  contents: read\n\njobs:", "jobs:"),
    ("the job asks for more than contents: read", "    timeout-minutes: 15\n", "    timeout-minutes: 15\n    permissions:\n      contents: read\n      pull-requests: write\n"),
    ("the job takes every permission", "    timeout-minutes: 15\n", "    timeout-minutes: 15\n    permissions: write-all\n"),
    ("an action is on a tag", "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1", "actions/setup-python@v6"),
    ("an action is on a commit ci.yml does not pin", "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803", "actions/checkout@" + "a" * 40),
    ("the checkout keeps the token", "          persist-credentials: false\n", ""),
    ("the checkout sets the flag to true", "persist-credentials: false", "persist-credentials: true"),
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

    def test_mutation_starts_for_the_right_events_and_a_skipped_run_shares_no_group(self):
        self.assertEqual(mutation_problems((WORKFLOWS / "mutation.yml").read_text(encoding="utf-8")), [])

    def test_every_mutation_plant_is_caught(self):
        text = (WORKFLOWS / "mutation.yml").read_text(encoding="utf-8")
        for name, old, new in MUTATION_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in mutation.yml exactly once")
                self.assertNotEqual(mutation_problems(text.replace(old, new)), [], f"plant {name!r} passed")


if __name__ == "__main__":
    unittest.main()
