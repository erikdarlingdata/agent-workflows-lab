"""A report of which open pull requests would conflict with main and with each other (#554).

    python tools/merge_check.py --repository <owner/name> [--base origin/main] [--summary <file>]

Run by .github/workflows/merge-check.yml every hour, from a full checkout. The pull requests come from
`gh api` (GH_TOKEN in the environment) and their heads are fetched from refs/pull/<number>/head. For each open pull request it runs
`git merge-tree --write-tree` of the head against the base, and then for each pair of pull requests that merge cleanly into the
base, the same of the two merge results: a merge commit is made for each pull request first (with `git commit-tree`, nothing is
checked out and no branch moves), so a pair is reported only for the conflicts the two pull requests make with each other, never for
a conflict one of them already has with main. A pull request that conflicts with main is not in a pair, and the report names it. A
pull request whose head shares no history with main gets the row "no merge base" and is in no pair, and the rest are checked as usual.

The report is a table for the job summary and never a failure by itself. The exit code is 1 only when the check could not run: a
list, a fetch or a merge-tree that did not answer, so a table is never written for a check that did not happen.
Python 3.10 or later, standard library only.
"""

import argparse
import base64
import itertools
import json
import os
import re
import subprocess
import sys

# A merge commit made here needs a name and an address, and the runner has none configured. Nothing is pushed.
IDENTITY = {"GIT_AUTHOR_NAME": "merge-check", "GIT_AUTHOR_EMAIL": "merge-check@localhost",
            "GIT_COMMITTER_NAME": "merge-check", "GIT_COMMITTER_EMAIL": "merge-check@localhost"}


def git(repo, *args, env=None, ok=(0,)):
    """The standard output of one git command in the repository. An exit code outside `ok` raises RuntimeError with git's own words."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=None if env is None else dict(os.environ, **env))
    if done.returncode not in ok:
        raise RuntimeError(f"git {' '.join(args[:2])} exited {done.returncode}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout, done.returncode


def merge_tree(repo, ours, theirs):
    """(the tree of the merge, the conflicted files) of two commits. The files are empty for a clean merge. `git merge-tree
    --write-tree` exits 0 for a clean merge and 1 for a conflict, and anything else (a name that is no commit, histories that
    share nothing) is an error and raises, and so is an answer whose first line is no tree, so neither is read as a clean merge.
    It runs with -z, so that a file name with a character outside ASCII is the name itself and not git's quoted form."""
    out, code = git(repo, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", ours, theirs, ok=(0, 1))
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


def check(repo, base, heads):
    """({number: conflicted files, [] when clean, None when it shares no history with the base}, {(a, b): conflicted files} for each
    conflicting pair, [numbers not in a pair because they conflict with the base]).

    `heads` is {number: commit}. A pull request that conflicts with the base against main is left out of every pair, and so is one
    with no merge base: `git merge-tree` exits 128 for it, and one such pull request (anyone can open one) must not stop the table
    for the rest. Each pair is the merge results of the two pull requests, so the files of a pair are what the two make between them."""
    against_main, merged = {}, {}
    for number in sorted(heads):
        if not has_merge_base(repo, base, heads[number]):
            against_main[number] = None
            continue
        tree, files = merge_tree(repo, base, heads[number])
        against_main[number] = files
        if not files:
            merged[number] = merge_commit(repo, base, heads[number], tree)
    pairs = {}
    for a, b in itertools.combinations(sorted(merged), 2):
        _, files = merge_tree(repo, merged[a], merged[b])
        if files:
            pairs[(a, b)] = files
    return against_main, pairs, sorted(n for n, files in against_main.items() if files)


def cell(text):
    """A table cell: a file name with a pipe or a line break in it must not end the cell."""
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render(base, against_main, pairs, left_out):
    """The report as Markdown: a table of each pull request against the base, then one row for each conflicting pair."""
    lines = [f"### Open pull requests against {base}", ""]
    if against_main:
        lines += ["| PR | against main | conflicted files |", "|---|---|---|"]
        for number in sorted(against_main):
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
    else:
        lines.append("No pair of pull requests conflicts.")
    if left_out:
        lines += ["", "Not checked in a pair, because it conflicts with main: " + ", ".join(f"#{n}" for n in left_out) + "."]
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


def fetch_heads(repo, heads):
    """Fetch refs/pull/<number>/head of each pull request into refs/merge-check/<number>, so a head from a fork is there too. The
    checkout kept no credential, so the token goes into this one command's environment as a git config entry: it is never on a
    command line and never written to .git/config."""
    if not heads:
        return
    token = os.environ.get("GH_TOKEN", "")
    env = {}
    if token:
        header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
               "GIT_CONFIG_VALUE_0": f"Authorization: basic {header}"}
    git(repo, "fetch", "--no-tags", "origin", *[f"+refs/pull/{n}/head:refs/merge-check/{n}" for n in sorted(heads)], env=env)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    args = parser.parse_args(argv)
    opened = list_open_pull_requests(args.repository)
    fetch_heads(args.repo, opened)
    heads = {n: git(args.repo, "rev-parse", f"refs/merge-check/{n}^{{commit}}")[0].strip() for n in opened}
    against_main, pairs, left_out = check(args.repo, args.base, heads)
    report = render(args.base, against_main, pairs, left_out)
    print(report)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
