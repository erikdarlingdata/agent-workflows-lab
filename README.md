# agent-workflows-lab

This repository holds the runnable lab for the agent workflows module of AI for Database Teams: The SQL (course 2), in Part 3. The module text is in the course materials of AI for Database Teams: The SQL.

The lab is the SQL Server morning check. It reads last night's findings from the MCP server of Performance Monitor Lite, checks them and writes a report. It is built the same way on three workflow engines, n8n, Windmill and LangGraph, with the same steps behind each one.

The lab is under the MIT license, in [LICENSE](LICENSE).

## Quick start

First get the repository: run `git clone https://github.com/erikdarlingdata/agent-workflows-lab.git`, or use "Download ZIP" on the GitHub page and unpack it. Then pick one engine and follow its README from the top:

- LangGraph: `engines/langgraph/README.md`. Start at "Install", then "First run". The first run needs no Lite and no SQL Server.
- n8n: `engines/n8n/README.md`. Start at "Install", then "First run", which needs no Lite and no SQL Server. n8n runs in Docker.
- Windmill: `engines/windmill/README.md`. Start at "Set up a lab instance".

A regressed query with parameters gets a fix request when Lite's regression read carries its compiled values, which PerformanceMonitor 3.15.0 and later do (#2). With an older Lite it gets no request, and the reason says that the data holds no compiled values.

## What the lab builds

The lab builds one workflow, the morning check. It runs every morning at 7:00 and has these steps:

1. Read last night's blocking, deadlocks, failed jobs and CPU regressions from Performance Monitor Lite.
2. Check the health of collection first. If collection was not healthy, report "could not check", not "clean".
3. Give each finding to an agent that has read-only tools and a cost limit.
4. Check that every number in the agent's report exists in the data from step 1.
5. Send the report.
6. Wait for a person to approve a proposed fix. Then test the fix on a copy of the database with `sp_CompareQueryVariants` of DarlingData, installed in `master`, and write the fix test results to their own file after the wait.

## Status

The n8n spike is done, and `engines/n8n/README.md` has its results. The spike answers four questions:

- Can a step call the MCP server of Lite?
- Can a workflow pause until a person approves?
- What happens when the worker stops in the middle of a run?
- How long does the install take?

The next work is the components of the morning check. Three contributors build them and review each other's work, as `CONTRIBUTING.md` describes.

## Layout

| Folder | What it holds |
|---|---|
| `components/` | Workflow steps that do not depend on the workflow engine. The `README.md` in each folder is the contract of that step. |
| `engines/` | The wiring that connects the components to one workflow engine. n8n is first. |
| `tools/` | Checks for contributors, such as `deny_check.py`, which looks for names from a client before each commit. |

`CONTRIBUTING.md` says how to add a component and how to review one.

## CI

CI runs every test file for any change except a `.md` file in the top folder, with three exceptions that apply to a pull request only (the pull request gate). The merge run (a push to `main` or to a `train/**` branch), a manual run and the daily schedule run every file, and `ci-ok` fails on any red job there, so a skipped part still runs before and after a release. What the pull request gate skips, and where each part runs:

- The three plant-only Windmill files (`engines/windmill/tests/test_morning_check_flow_push_plants_1.py` to `_3.py`) run on a pull request only when it changes a file under `engines/windmill` or a path they read or import (`PLANT_INPUTS` in `tools/ci_select.py`: the `engines/morning-check` and `engines/step-runner` folders, the `components/approval-gate`, `components/fix-test` and `components/clean-result-control` folders that the morning-check code imports, and the `workflows` and `components/workflow-spec` folders that the flow tests read and `push.py` checks files against), because `planted_push` asserts that its anchor appears once in `push.py`. They run on every push to `main` and `train/**`, every manual run and the daily schedule.
- `components/overnight-events-reader/test-restart.sql` runs on a pull request only when it changes a file under `components/overnight-events-reader` or `.github/workflows/ci.yml` (the image pin and the install steps). The plan writes the `sql_restart` output and the step of the SQL Server job reads it. It runs on every push to `main` and `train/**`, every manual run and the daily schedule.
- `tools/test_ci_select.py` is in no shard on any event: the plan job runs it first (below), so a shard would run it twice. It runs on Python 3.10, the lab minimum, which a `setup-python` step of the plan job sets up on every event (the daily run no longer runs it on each Python).

The plan job summary lists what the run skips and why, for example `plant files (3): no engines/windmill change and no change to what the plants read or import`. A pull request runs Python 3.10 only, and also 3.13 when it changes `engines/langgraph/requirements.txt` or `engines/langgraph/requirements-py310.txt` so that each requirements file is installed by a pull request (the summary then does not list `Python 3.13` as skipped), and a run of one Python packs the Linux files into up to 8 shards, a run of several into up to 5. `tools/ci_select.py` reads the changed paths from the merge base. A change that is only top-level `.md` files (`README.md`, `CONTRIBUTING.md` and their like, which no test reads) runs no test file and passes. Any other path runs every file, because a test reaches code through imports that no list of folders follows: a `.md` file in a component or engine folder, `.gitignore`, a rename, a move and a delete all count. A rename is read as a delete of the old path and an add of the new one. A run is split into shards, and only a draft pull request with no server file selected is small enough to run inside the plan job (every code change selects the two server files, so the SQL Server job starts, and a ready pull request names Windows files). The files that need a real SQL Server run in their own job, which also runs the six T-SQL test files with `sqlcmd -b`: `components/quoted-identifier-check/test.sql`, `components/run-ledger/test.sql`, `components/overnight-events-reader/test.sql`, `engines/sql-agent/tests/proxy_check_test.sql`, `engines/sql-agent/tests/install_stops_test.sql` and `components/overnight-events-reader/test-restart.sql`. Each fails the job on a non-zero exit or when its last line is not its success line. The plant tool of `components/overnight-events-reader/` has a test file of its own on every run that selects test files: `components/overnight-events-reader/test_plant_self_test.py` runs `python components/overnight-events-reader/plant_defects.py --self-test` (no server, in a Linux shard), so a plant file that does not parse, or a plant whose search text is no longer in `install.sql`, fails the run (#596). **Windows runs for a pull request that is ready, a push to `main`, the daily run, and a manual run with `windows` set to `yes`.** A pull request that is ready runs the Windows files on Python 3.13 alone, and a draft pull request has no Windows job, so marking a draft ready starts it. A push to a `train/**` branch never starts the Windows job. A train's Windows proof is a run on the lab test machine. A last job, `ci-ok` (named `ci-draft` on a draft pull request, which has no Windows job), fails when a job the plan asked for did not succeed, or when a change that is not documentation selected no file, and its log names the job or the reason. The plan job first runs the cases of the selector itself (`tools/test_ci_select.py`), so a change that made the selector call itself documentation fails the plan job and `ci-ok`, and so does a change that makes those cases exit early or skip them all, because the step wants a `Ran N tests` line with N above 0 and a last line of `OK`. The step reads the unittest summary from stderr alone (the cases' own prints go to a file of their own), and when it finds no such line it still prints the reason. A test file that exits 0 but prints a `FAILED` summary, or imports `unittest` and prints no `Ran N tests` line, fails the run, and so does a file whose every case was skipped, unless it is listed in `ALL_SKIP_ALLOWED` in `tools/ci_select.py` for the system it runs on (each entry names the system and the reason).

A test file is a file named `test_*.py`, and that is the one rule. A file that looks like a test by another name (`test.py`, `tests.py`, `x_test.py`, `x-tests.py`, `tests_x.py`, `Test_x.py`, `test-x.py`, `test_x.PY`, `test_x.pyw`, `test_x.py.bak`, a name with trailing white space, or a broken link named `test_*.py`) would never run, so the plan fails and names it: rename it to `test_*.py`. Names that read as words (`testing_utils.py`, `latest.py`, `contest.py`, `conftest.py`, `testx.py`, `xtest.py`) are not refused. A folder is never a test file. A file that only looks like one and is the code a test file tests goes in `NOT_TESTS` in `tools/ci_select.py`, with the reason.

| What starts a run | What runs |
|---|---|
| A pull request into `main` or a `train/**` branch is opened, pushed to, reopened or marked ready (a pull request into any other branch starts no `ci` run, so it does not add a second `ci-ok`; `mutation.yml` has no branches filter, so its run still starts when the pull request is opened or marked ready) | The changed scope against the base branch. A draft runs Linux only, and a pull request that is ready also runs the Windows files on Python 3.13 (marking a draft ready starts them). Linux runs on Python 3.10 only for every one of these events (`ready_for_review` included, and 3.13 too when a LangGraph requirements file changed), and it skips what the pull request gate skips (above). A new push cancels the run it replaces. A break that shows only on Python 3.13 first shows on the push to `main`, and one that shows only on 3.11 or 3.12 on the daily run. |
| A push to `main` | The changed scope since the commit before the push, to catch what a merge did to the tests. It runs every file (the pull request gate skips nothing here), Windows on 3.13, the only push that does, and Linux on 3.13. A break that shows only on 3.10 to 3.12 shows in the daily run. |
| A push to a `train/**` branch | The changed scope against `main`, so a merge train is one push. It runs every file on Linux on 3.13 and the SQL Server job, and never Windows. A train is green when its run on its branch is green. Its Windows proof is a run on the lab test machine. |
| `gh workflow run ci.yml --ref <branch> -f scope=changed -f windows=yes` | The inputs below, against `main`. A manual run that finds no changed path (for example on `main` itself) runs as `scope=full`, never as documentation only. `scope=changed` runs Linux on 3.10 only (a plant run) and `scope=full` runs it on all four Pythons (a train run). Windows runs only with `windows=yes`, on 3.10 and 3.13. |
| Every day at 06:00 UTC | Every file, with Windows. It catches what a change-based run cannot see, such as a new runner image. It runs 3.10, 3.11, 3.12 and 3.13 on Linux and 3.10 and 3.13 on Windows, so a change in a Python version shows without a local run. |

The repository is public, so its Actions minutes on standard runners are free. Four Pythons run only for the daily schedule and a manual run with `scope=full`. A push to `main` or a `train/**` branch runs 3.13, and every pull request event runs 3.10 only, except a pull request that changes `engines/langgraph/requirements.txt` or `engines/langgraph/requirements-py310.txt`, which runs 3.10 and 3.13. A free account runs 20 jobs at once, so the cap on Linux shards is 8 for a run of one Python and 5 for a run of several (four Pythons of 5 shards fill the 20). Windows runs 3.13 for a ready pull request and a push to `main`, and 3.10 and 3.13 for the daily schedule and a manual run with `windows=yes`.

Each file prints one line with its result, the seconds, and for a unittest file the cases run and skipped. A unittest file that ran no case (`Ran 0 tests`) fails. Each file runs under `tools/ci_case_runner.py`, which counts the cases that passed from the test result itself and not from the summary text the file prints. A file in which no case passed fails: every case skipped, in `setUpClass` or in every subtest of a case, even when the summary reads `OK`. A file with one passed case and the rest skipped passes. A file whose count file is missing fails, so a file that prints its own `Ran` and `OK` and quits with `os._exit(0)` fails. The exit code and the summary text are still read as extra checks. The run summary has a table of every file with its Python version, system, result, cases run and cases skipped, so a review can cite one row. A failed file prints its last 400 lines in the job log, and its last 30 in the run summary.

The two inputs of a manual run:

- `scope` is `changed` (the default) or `full`. `changed` is the scope above. `full` runs every file, also for a change that is only documentation.
- `windows` is `auto` (the default), `yes` or `no`. `yes` runs the whole Windows set among the selected files, so a change that is not top-level documentation runs every Windows file. `auto` and `no` run none on a manual run (a ready pull request, a push to `main` and the schedule choose their own). Windows minutes count twice.

Each Linux and Windows job is named for its shard and Python, such as `linux-1 py3.12`. Each job also checks that it runs the Python in its name (`EXPECTED_PYTHON`), so a job that set up another Python fails instead of passing under the wrong name. Python 3.10 installs `engines/langgraph/requirements-py310.txt` and the other versions install `engines/langgraph/requirements.txt`. Read the `ci-ok` check: it is the one check of `ci.yml` that can be made required. It fails when any job the plan asked for did not succeed, one Python at a time. A pull request needs `ci-ok` green. A draft pull request has no Windows job, so its last job reports as `ci-draft`, which no rule requires: `ci-ok` appears on the head only from the run that starts when the pull request is marked ready, and it can turn green only when that run, Windows included, passed. `.github/workflows/repeat-timed.yml` runs on its schedule and on a manual run only, never on a pull request, so a pull request has no `repeat-ok` check (see the next section). The SQL Server job runs a fixed 2022 cumulative update image with its newest security update (`2022-CU27-GDR2-ubuntu-22.04`), so a new cumulative update never changes the server under the tests. The image is pinned by tag and manifest digest, so a new build or a re-push of the tag never changes it. An earlier pull failed on a different digest.

### Nightly run and alarm

`ci.yml` runs every day at 06:00 UTC on the schedule, with every test file and Windows, and `repeat-timed.yml` runs every day at 06:30 UTC (and on a manual run) the repeat of the test cases that a clock bounds, three passes of each. A pull request no longer runs that repeat, so a clock-bounded case that fails one pass in three can merge, and is first seen by the daily run and its alarm the next morning. The repeat installs the LangGraph requirements of Python 3.13 first (`python tools/timed_files.py install`), because a timed case can import `langgraph`. `timed-imports.yml` runs for a pull request that changes a Python file, `engines/langgraph/requirements.txt` or either workflow. It builds that environment the same way and imports each timed test file once (`python tools/timed_files.py imports`), so a pull request that adds a timed file the repeat cannot import fails at once and not the next morning (#381). The mutation report (`mutation.yml`) runs when a pull request is opened ready (not as a draft), when it is marked ready and when the `mutation` label is put on it, and on no other event: a draft opened gets none until it is marked ready or labeled.

Both workflows end in an `alarm` job. It runs for the schedule and for a push to `main` (the repeat only for the schedule), and only when the last job of the workflow (`ci-ok`, or `repeat-ok`) did not succeed: a failure, a cancelled run and a skipped job all count. It opens one issue titled "CI: a main or nightly run is not green", or adds a comment to that issue while it is open. The text names the workflow, the event, the short commit, the result and the run address, and nothing from a commit message or a branch. Close the issue when the run is green again, and the next red run opens a new one. A pull request, a manual run and a push to a `train/**` branch never raise it, and it does not use `workflow_run`, which fires for the runs of fork pull requests. The job has `issues: write` and nothing else of write. The alarm finds its issue by title and by author (the `github-actions` account that its own token posts as), so an issue with the same title from anyone else is not used and a new one opens. A scheduled run that GitHub never starts (GitHub drops schedules on a repository with no activity for 60 days, and can skip a run under load) raises no alarm, because the alarm runs inside the scheduled run. `tools/test_ci_alarm.py` runs the script of each alarm job under bash with a stand-in `gh`, and reads the triggers, the job test and the concurrency of `mutation.yml` and the concurrency and timeout of each alarm job.

## Rules for the lab

- The agent's login cannot change data. Course 1 module 02 sets it up.
- Fixes run on a copy of the database, never on production.
- Credentials never go in this repository or in a workflow export.
- The lab needs Python 3.10 or later. The code uses only the standard library, except the LangGraph engine (`engines/langgraph/requirements.txt`).
- T-SQL follows the style guide in `CLAUDE.md`.
