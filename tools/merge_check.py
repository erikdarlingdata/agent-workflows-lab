"""A report of which open pull requests would conflict with main and with each other (#554).

    python tools/merge_check.py --repository <owner/name> [--base origin/main] [--summary <file>]

Run by .github/workflows/merge-check.yml every hour, from a full checkout. The pull requests come from
`gh api` (GH_TOKEN in the environment) and their heads are fetched from refs/pull/<number>/head. For each open pull request it runs
`git merge-tree --write-tree` of the head against the base, and then for each pair of pull requests that merge cleanly into the
base, the same of the two merge results: a merge commit is made for each pull request first (with `git commit-tree`, nothing is
checked out and no branch moves), so a pair is reported only for the conflicts the two pull requests make with each other, never for
a conflict one of them already has with main. A pull request that conflicts with main is not in a pair, and the report names it. A
pull request whose head shares no history with main gets the row "no merge base" and is in no pair, and the rest are checked as usual.

A head that cannot be fetched (it fails, or takes over FETCH_SECONDS) gets the row "not fetched" and is in no pair. At most MAX_PAIRS
pairs are merged in one run, and the report says so when that cuts.

Each merge has its own limit of MERGE_SECONDS, and all the merges of a run have MERGE_TOTAL_SECONDS between them, so that the fetches
and the merges end inside the 15 minutes of the job (a job that runs out is cancelled and writes no report). A pull request whose merge
with main runs over its limit, or that is reached when the total is used, gets the row "not merged" and is in no pair. When a pair
merge runs over its limit, or the total is used, the pairs after it are not checked, and the report says how many were (the same line
as a cut by MAX_PAIRS).

The report is a table for the job summary and never a failure by itself. The exit code is 1 only when the check could not run: a
list or a merge-tree that failed, or no head fetched at all (an expired token fails every fetch), so a green job is never
shown for a check that did not happen. One failed fetch among fetched heads is a row and exit 0, and so is a merge-tree that ran over
its time. When a head is in no pair (not fetched, not merged, conflicting with main, or with no merge base) or the pairs were cut
(by MAX_PAIRS, by the total time or by a pair merge over its time), and no pair conflicts, the line under the empty
pairs table says it covers only the pairs that were checked (when a pair conflicts the pairs table stands with no such line). A line
names each head that is in no pair, whether or not a pair conflicts. A cut names counts (pairs checked, pairs there are) and no
head (#79).
Python 3.10 or later, standard library only.
"""

import argparse
import base64
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import time

# Each head is fetched on its own, so a very large head from a fork costs its own row and not the table. A fetch is stopped after
# FETCH_SECONDS, and once the fetches of one run have used FETCH_TOTAL_SECONDS the heads still to fetch are not fetched (the job has
# 15 minutes, and the pairs still have to be merged).
FETCH_SECONDS = 120
FETCH_TOTAL_SECONDS = 600
# The most pairs of pull requests merged in one run. Each pair is one `git merge-tree`, and the pairs grow with the square of the
# pull requests that merge cleanly with main. When it cuts, the summary says how many were checked of how many.
MAX_PAIRS = 500
# Each merge is stopped after MERGE_SECONDS, and once the merges of one run have used MERGE_TOTAL_SECONDS the merges still to do are
# not done. The fetches can use 600 seconds, so the 180 here leave the rest of the 15 minutes to the checkout and the list.
MERGE_SECONDS = 60
MERGE_TOTAL_SECONDS = 180

# A merge commit made here needs a name and an address, and the runner has none configured. Nothing is pushed.
IDENTITY = {"GIT_AUTHOR_NAME": "merge-check", "GIT_AUTHOR_EMAIL": "merge-check@localhost",
            "GIT_COMMITTER_NAME": "merge-check", "GIT_COMMITTER_EMAIL": "merge-check@localhost"}


class GitTimeout(RuntimeError):
    """A git command that ran over its time limit and was killed."""


def git(repo, *args, env=None, ok=(0,), timeout=None):
    """The standard output of one git command in the repository. An exit code outside `ok` raises RuntimeError with git's own words.
    With a `timeout` in seconds, a command that runs longer is killed with the processes it started (a fetch starts helpers that hold
    its output pipes open, so killing git alone would leave this call waiting on them), and RuntimeError says it timed out."""
    proc = subprocess.Popen(["git", "-C", str(repo), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", env=None if env is None else dict(os.environ, **env),
                            start_new_session=os.name == "posix")
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        proc.communicate()
        raise GitTimeout(f"git {' '.join(args[:2])} did not finish in {timeout} seconds") from None
    if proc.returncode not in ok:
        raise RuntimeError(f"git {' '.join(args[:2])} exited {proc.returncode}: {stderr.strip() or stdout.strip()}")
    return stdout, proc.returncode


def merge_tree(repo, ours, theirs, timeout=None):
    """(the tree of the merge, the conflicted files) of two commits. The files are empty for a clean merge. `git merge-tree
    --write-tree` exits 0 for a clean merge and 1 for a conflict, and anything else (a name that is no commit, histories that
    share nothing) is an error and raises, and so is an answer whose first line is no tree, so neither is read as a clean merge.
    It runs with -z, so that a file name with a character outside ASCII is the name itself and not git's quoted form. With a `timeout`
    in seconds, a merge that runs longer raises GitTimeout."""
    out, code = git(repo, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", ours, theirs, ok=(0, 1), timeout=timeout)
    # With -z the answer is the tree and then each conflicted file, each ended by NUL, and an empty field where the messages would
    # begin. A git that ends the tree with a line break and not a NUL gives "tree<LF>file" as its first field, so both are read.
    fields = out.split("\0")
    first, _, rest = fields[0].partition("\n")
    tree, files = first.strip(), []
    # The first field of an answer is the tree. Anything else (git can exit 0 or 1 with nothing on stdout for a commit it cannot
    # read) is no merge at all, and must never be shown as a clean one.
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        raise RuntimeError(f"git merge-tree of {ours} and {theirs} exited {code} and gave no tree: {out.strip()[:200]!r}")
    if code == 1:
        for name in ([rest] if rest else []) + fields[1:]:
            if not name:
                break
            files.append(name)
    return tree, sorted(files)


def merge_commit(repo, base, head, tree):
    """A merge commit of `head` into `base` with the tree that merge_tree gave, so that it can stand in for the pull request as the
    merge result in a pair."""
    out, _ = git(repo, "commit-tree", tree, "-p", base, "-p", head, "-m", "merge-check", env=IDENTITY)
    return out.strip()


def has_merge_base(repo, ours, theirs):
    """Whether two commits share any history. `git merge-base` exits 1 with nothing on stdout when they share none, and anything
    else it cannot answer (a name that is no commit) raises."""
    out, _ = git(repo, "merge-base", ours, theirs, ok=(0, 1))
    return bool(out.strip())


def check(repo, base, heads, max_pairs=MAX_PAIRS, clock=time.monotonic, unmerged=None):
    """({number: conflicted files, [] when clean, None when it shares no history with the base}, {(a, b): conflicted files} for each
    conflicting pair, [numbers not in a pair because they conflict with the base], None or (pairs checked, pairs there are) when
    `max_pairs` or the time of the merges stopped the pair loop, which runs in the order of the numbers).

    `heads` is {number: commit}. A pull request that conflicts with the base against main is left out of every pair, and so is one
    with no merge base: `git merge-tree` exits 128 for it, and one such pull request (anyone can open one) must not stop the table
    for the rest. Each pair is the merge results of the two pull requests, so the files of a pair are what the two make between them.

    Each merge has MERGE_SECONDS, and the merges together have MERGE_TOTAL_SECONDS (counted by `clock`, which is time.monotonic and
    which a case replaces). A pull request whose merge with the base runs over its time, or is not started because the total is used,
    is not in the answer: its number is appended to the list `unmerged` (a list that the caller passes), and it is in no pair. A pair
    whose merge runs over its time, or is not started because the total is used, stops the pair loop, and `cut` says how far it got."""
    if unmerged is None:
        unmerged = []
    against_main, merged = {}, {}
    started = clock()
    for number in sorted(heads):
        left = MERGE_TOTAL_SECONDS - (clock() - started)
        if left <= 0:
            print(f"#{number}: not merged, the {MERGE_TOTAL_SECONDS} seconds for the merges are used", file=sys.stderr)
            unmerged.append(number)
            continue
        if not has_merge_base(repo, base, heads[number]):
            against_main[number] = None
            continue
        try:
            tree, files = merge_tree(repo, base, heads[number], timeout=min(MERGE_SECONDS, left))
        except GitTimeout as error:
            print(f"#{number}: not merged, {error}", file=sys.stderr)
            unmerged.append(number)
            continue
        against_main[number] = files
        if not files:
            merged[number] = merge_commit(repo, base, heads[number], tree)
    pairs, cut = {}, None
    total = len(merged) * (len(merged) - 1) // 2
    for done, (a, b) in enumerate(itertools.combinations(sorted(merged), 2)):
        left = MERGE_TOTAL_SECONDS - (clock() - started)
        if done == max_pairs or left <= 0:
            cut = (done, total)
            break
        try:
            _, files = merge_tree(repo, merged[a], merged[b], timeout=min(MERGE_SECONDS, left))
        except GitTimeout as error:
            print(f"pair #{a} and #{b}: not merged, {error}", file=sys.stderr)
            cut = (done, total)
            break
        if files:
            pairs[(a, b)] = files
    return against_main, pairs, sorted(n for n, files in against_main.items() if files), cut


# A file name comes from a pull request head, so from anyone who can fork the repository. It is shown as text: the characters that
# start HTML or Markdown are escaped, and a pipe or a line break must not end the cell.
CELL_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\\": "\\\\", "|": "\\|", "`": "\\`", "*": "\\*", "_": "\\_", "~": "\\~",
                "[": "\\[", "]": "\\]", "\r": " ", "\n": " "}


# `www.` starts an autolink in GitHub's Markdown when it is lowercase and at the start of the text or after a space, `(`, `*`, `_` or
# `~`, and a link shows its text as written, so that the entity escapes of the other characters would show. `www\.` does not start
# one. The escape here is wider on purpose: any letter case, after any character, so it does not depend on which of those GitHub
# links today.
WWW = re.compile(r"www\.", re.IGNORECASE)


def cell(text):
    """A table cell that shows the text as it is: the HTML and Markdown markup of the text does not render, the dot right after a
    `www` (in any letter case, anywhere in the text) is escaped so that the name does not become a link, and the text cannot end the cell. Still passing
    through, because no escape stops them: an address with an `@` is linked by the renderer, a `:name:` code shows as an emoji, a
    pair of dollar signs shows as inline math, and right-to-left (bidi) and zero-width characters arrive raw, so a name that uses
    them shows reversed or with nothing between its letters. The link text is its own target and nothing else renders."""
    escaped = "".join(CELL_ESCAPES.get(char, char) for char in text)
    return WWW.sub(lambda found: found.group()[:-1] + "\\.", escaped)


def render(base, against_main, pairs, left_out, cut=None, not_fetched=(), unmerged=()):
    """The report as Markdown: a table of each pull request against the base, then one row for each conflicting pair. `cut` is what
    check() gave when MAX_PAIRS or the time of the merges stopped it, `not_fetched` the numbers of the pull requests whose head could
    not be fetched, and `unmerged` the numbers of those whose merge with the base ran out of time (check() filled the list)."""
    lines = [f"### Open pull requests against {base}", ""]
    # A head with no merge base is not in left_out (check() lists only the ones that conflict), and is in no pair all the same (#79).
    no_base = sorted(n for n, files in against_main.items() if files is None)
    if against_main or not_fetched or unmerged:
        lines += ["| PR | against main | conflicted files |", "|---|---|---|"]
        for number in sorted(set(against_main) | set(not_fetched) | set(unmerged)):
            if number in not_fetched:
                lines.append(f"| #{number} | not fetched |  |")
                continue
            if number in unmerged:
                lines.append(f"| #{number} | not merged |  |")
                continue
            files = against_main[number]
            state = "no merge base" if files is None else "conflicts" if files else "clean"
            lines.append(f"| #{number} | {state} | {cell(', '.join(files or []))} |")
    else:
        lines.append("No pull request is open.")
    lines += ["", "### Pairs of pull requests that conflict with each other", ""]
    if pairs:
        lines += ["| PR | PR | conflicted files |", "|---|---|---|"]
        for (a, b), files in sorted(pairs.items()):
            lines.append(f"| #{a} | #{b} | {cell(', '.join(files))} |")
    elif not_fetched or unmerged or cut or left_out or no_base:
        lines.append("No pair that was checked conflicts. This covers only the pairs that were checked, and the lines below say what was not.")
    else:
        lines.append("No pair of pull requests conflicts.")
    if cut:
        lines += ["", f"Only {cut[0]} of the {cut[1]} pairs were checked, the first by pull request number, because a run checks at most "
                      f"{MAX_PAIRS} pairs (MAX_PAIRS in tools/merge_check.py), gives all its merges {MERGE_TOTAL_SECONDS} seconds "
                      f"(MERGE_TOTAL_SECONDS) and stops a merge after {MERGE_SECONDS} seconds (MERGE_SECONDS). "
                      f"The other {cut[1] - cut[0]} are not reported."]
    if not_fetched:
        lines += ["", "Not checked at all, because the head fetch failed or ran out of time: " + ", ".join(f"#{n}" for n in sorted(not_fetched)) + "."]
    if unmerged:
        lines += ["", "Not checked at all, because the merge with main ran over its time or the time for the merges was used: "
                      + ", ".join(f"#{n}" for n in sorted(unmerged)) + "."]
    if left_out:
        lines += ["", "Not checked in a pair, because it conflicts with main: " + ", ".join(f"#{n}" for n in left_out) + "."]
    if no_base:
        lines += ["", "Not checked in a pair, because it shares no history with main: " + ", ".join(f"#{n}" for n in no_base) + "."]
    return "\n".join(lines) + "\n"


def list_open_pull_requests(repository, run=subprocess.run):
    """{number: the head commit} of each open pull request, from `gh api` (GH_TOKEN is read by gh itself). `--paginate` reads every
    page, so a repository with more than 100 open pull requests is not cut at the first. `run` is subprocess.run, and a case
    passes its own."""
    done = run(["gh", "api", "--paginate", f"repos/{repository}/pulls?state=open&base=main&per_page=100",
                           "--jq", ".[] | [.number, .head.sha] | @tsv"], capture_output=True, text=True, encoding="utf-8")
    if done.returncode != 0:
        raise RuntimeError(f"gh api exited {done.returncode}: {done.stderr.strip()}")
    heads = {}
    for line in done.stdout.splitlines():
        number, sha = line.split("\t")
        heads[int(number)] = sha
    return heads


def fetch_heads(repo, heads, clock=time.monotonic):
    """Fetch refs/pull/<number>/head of each pull request into refs/merge-check/<number>, so a head from a fork is there too, and
    return the sorted numbers of the heads that were not fetched. Each head has its own fetch with its own limit of FETCH_SECONDS,
    so one that fails or is too big to fetch in time is a row of its own and the rest are still fetched. Once FETCH_TOTAL_SECONDS are
    used, each head still to fetch is not fetched. The checkout kept no credential, so the token goes into each command's
    environment as a git config entry: it is never on a command line and never written to .git/config. `clock` is time.monotonic,
    and a case passes its own."""
    token = os.environ.get("GH_TOKEN", "")
    env = {}
    if token:
        header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
               "GIT_CONFIG_VALUE_0": f"Authorization: basic {header}"}
    failed = []
    started = clock()
    for number in sorted(heads):
        left = FETCH_TOTAL_SECONDS - (clock() - started)
        if left <= 0:
            print(f"#{number}: not fetched, the {FETCH_TOTAL_SECONDS} seconds for the fetches are used", file=sys.stderr)
            failed.append(number)
            continue
        try:
            git(repo, "fetch", "--no-tags", "origin", f"+refs/pull/{number}/head:refs/merge-check/{number}", env=env,
                timeout=min(FETCH_SECONDS, left))
        except RuntimeError as error:
            print(f"#{number}: not fetched, {str(error)[:200]}", file=sys.stderr)
            failed.append(number)
    return failed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    args = parser.parse_args(argv)
    opened = list_open_pull_requests(args.repository)
    not_fetched = fetch_heads(args.repo, opened)
    heads = {n: git(args.repo, "rev-parse", f"refs/merge-check/{n}^{{commit}}")[0].strip() for n in opened if n not in not_fetched}
    unmerged = []
    against_main, pairs, left_out, cut = check(args.repo, args.base, heads, unmerged=unmerged)
    report = render(args.base, against_main, pairs, left_out, cut, not_fetched, unmerged)
    print(report)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(report)
    # The report is written first, so it names every head. With none fetched nothing was checked, and a green job would say it was.
    if opened and not heads:
        print("no head was fetched, so nothing was checked", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
