"""Cases for tools/merge_check.py, the report of which open pull requests conflict with main and with each other (#554).

    python tools/test_merge_check.py

Each case takes the module and returns a list of problems, and an empty list passes. The cases run git in a temporary repository
that the case makes: five branches stand in for pull requests, and main moves after they were cut. Then the planted defects: each
one is the module with one exact edit, and the case that names it must fail on it, while the unchanged module passes every case.
Needs git 2.38 or later (git merge-tree --write-tree). Python 3.10 or later, standard library only.
"""

import ast
import base64
import contextlib
import io
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse

HERE = pathlib.Path(__file__).resolve().parent
SOURCE = HERE / "merge_check.py"
WORKFLOW = HERE.parent / ".github" / "workflows" / "merge-check.yml"


def load(source):
    module = types.ModuleType("merge_check_under_test")
    module.__file__ = str(SOURCE)
    sys.modules.setdefault("merge_check_under_test", module)
    exec(compile(source, str(SOURCE), "exec"), module.__dict__)
    return module


def is_exactly(what, got, want):
    return [] if got == want else [f"{what}: got {got!r}, wanted {want!r}"]


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                           "-c", "core.autocrlf=false", *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def ten_lines(name, edits=None):
    """The text of a file of ten lines, `name1` to `name10`, with the lines of `edits` ({3: 'text'}) replaced."""
    edits = edits or {}
    return "".join(edits.get(i, name + str(i)) + "\n" for i in range(1, 11))


def make_repo(folder):
    """A repository with main and six branches cut from the same commit, then one more commit on main. Returns (path, {number:
    head commit}). The branches:
      1 and 2 change line 2 of a.txt in two ways, so they conflict with each other and with nothing else,
      3 changes line 5 of b.txt and conflicts with nothing but 6,
      4 replaces lines 3 to 8 of c.txt, and main then changes line 3 of c.txt, so 4 conflicts with main,
      5 changes line 8 of c.txt: it is clean with main (line 3 is far from line 8), and it would conflict with 4 if 4 were in a pair,
      6 changes line 5 of b.txt in another way than 3, so 3 and 6 are a pair, and 6 is the highest number and the last of the loop."""
    repo = pathlib.Path(folder) / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for name in "abc":
        (repo / f"{name}.txt").write_text(ten_lines(name), encoding="utf-8", newline="\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    start = git(repo, "rev-parse", "HEAD")
    work = {1: ("a.txt", ten_lines("a", {2: "one"})), 2: ("a.txt", ten_lines("a", {2: "two"})),
            3: ("b.txt", ten_lines("b", {5: "three"})),
            4: ("c.txt", ten_lines("c", {i: "four" for i in range(3, 9)})), 5: ("c.txt", ten_lines("c", {8: "five"})),
            6: ("b.txt", ten_lines("b", {5: "six"}))}
    heads = {}
    for number, (name, text) in work.items():
        git(repo, "checkout", "-q", "-b", f"pr{number}", start)
        (repo / name).write_text(text, encoding="utf-8", newline="\n")
        git(repo, "commit", "-q", "-am", f"pr {number}")
        heads[number] = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    (repo / "c.txt").write_text(ten_lines("c", {3: "main"}), encoding="utf-8", newline="\n")
    git(repo, "commit", "-q", "-am", "main moves")
    return repo, heads


EXPECTED = ({1: [], 2: [], 3: [], 4: ["c.txt"], 5: [], 6: []}, {(1, 2): ["a.txt"], (3, 6): ["b.txt"]}, [4], None)

EXPECTED_REPORT = """### Open pull requests against main

| PR | against main | conflicted files |
|---|---|---|
| #1 | clean |  |
| #2 | clean |  |
| #3 | clean |  |
| #4 | conflicts | c.txt |
| #5 | clean |  |
| #6 | clean |  |

### Pairs of pull requests that conflict with each other

| PR | PR | conflicted files |
|---|---|---|
| #1 | #2 | a.txt |
| #3 | #6 | b.txt |

Not checked in a pair, because it conflicts with main: #4.
"""


def case_the_check_reports_the_pair_that_conflicts_and_the_pull_request_that_conflicts_with_main_only(m):
    """Two branches that conflict (1 and 2) are one pair with their file, and so are 3 and 6, the last of the loop. Branches that do
    not conflict (5 with 1, 2, 3 and 6) are no pair. Branch 4 conflicts with main only: it is listed against main with its file, it is left out of every
    pair, and its raw conflict with branch 5 (they change the same lines of c.txt) is not reported as a pair."""
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        got = m.check(repo, "main", heads)
    return is_exactly("check", got, EXPECTED)


def case_the_table_names_each_pull_request_its_state_its_files_and_each_pair(m):
    """The Markdown of the report for the result above, line for line, and the same report for no open pull request."""
    problems = is_exactly("the report", m.render("main", *EXPECTED), EXPECTED_REPORT)
    problems += is_exactly("the report of an empty list", m.render("main", {}, {}, []),
                           "### Open pull requests against main\n\nNo pull request is open.\n\n"
                           "### Pairs of pull requests that conflict with each other\n\nNo pair of pull requests conflicts.\n")
    problems += is_exactly("the rows of a clean pull request and one with no merge base",
                           [line for line in m.render("main", {8: [], 9: None}, {}, []).splitlines() if line.startswith("| #")],
                           ["| #8 | clean |  |", "| #9 | no merge base |  |"])
    return problems


def case_a_file_name_with_a_pipe_does_not_end_the_cell(m):
    """A name with a pipe in it stays in its own cell, in both tables."""
    report = m.render("main", {7: ["a|b.txt"], 8: ["c.txt"]}, {(7, 8): ["a|b.txt", "x.txt"]}, [])
    wanted = ["| #7 | conflicts | a\\|b.txt |", "| #7 | #8 | a\\|b.txt, x.txt |"]
    return [f"the report has no line {line!r}" for line in wanted if line not in report.splitlines()]


def case_a_merge_that_git_cannot_do_is_an_error_and_not_a_clean_merge(m):
    """A commit that does not exist raises: a check that did not happen must fail the job and never show a clean row."""
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        try:
            got = m.merge_tree(repo, "main", "0" * 40)
        except RuntimeError:
            return []
    return [f"merge_tree of a missing commit returned {got!r} and did not raise"]


def case_a_clean_merge_has_no_files_and_a_conflict_names_each_file_once(m):
    """merge_tree of branch 3 and main is clean with a tree, and of branch 4 and main names c.txt once."""
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        clean_tree, clean_files = m.merge_tree(repo, "main", heads[3])
        bad_tree, bad_files = m.merge_tree(repo, "main", heads[4])
    problems = is_exactly("files of a clean merge", clean_files, [])
    problems += is_exactly("files of a conflict", bad_files, ["c.txt"])
    problems += [] if len(clean_tree) in (40, 64) else [f"the tree of a clean merge is {clean_tree!r}"]
    return problems


def case_a_file_name_outside_ascii_is_the_name_and_not_gits_quoted_form(m):
    """Two commits add tools/caf<e acute> notes.txt in two ways. The conflicted file is named as it is, with its accent and its space,
    and not as git writes an unusual path without -z (in quotes, with the bytes as octal escapes)."""
    name = "tools/café notes.txt"
    with tempfile.TemporaryDirectory() as folder:
        repo = pathlib.Path(folder) / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "core.quotePath", "true")
        (repo / "base.txt").write_text("base\n", encoding="utf-8", newline="\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "base")
        git(repo, "checkout", "-q", "-b", "pr")
        (repo / "tools").mkdir(exist_ok=True)
        (repo / name).write_text("pr\n", encoding="utf-8", newline="\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "pr adds the file")
        git(repo, "checkout", "-q", "main")
        (repo / "tools").mkdir(exist_ok=True)
        (repo / name).write_text("main\n", encoding="utf-8", newline="\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "main adds the file")
        _, files = m.merge_tree(repo, "main", "pr")
    return is_exactly("the conflicted files", files, [name])


def case_the_list_asks_for_open_pull_requests_and_every_page_of_them(m):
    """list_open_pull_requests reads the number and the head of each row `gh api` prints, asks for open pull requests only (a
    closed one would join the table) and for every page (with more than 100 open, the rest would be missed), and raises when `gh`
    fails. The run is a stub, so no call is made."""
    seen = []

    def stub(args, **kwargs):
        seen.append(args)
        return types.SimpleNamespace(returncode=0, stdout="5\tabc\n7\tdef\n", stderr="")

    problems = is_exactly("the heads", m.list_open_pull_requests("owner/name", run=stub), {5: "abc", 7: "def"})
    args = seen[0] if seen else []
    endpoint = urllib.parse.urlsplit(next((a for a in args if a.startswith("repos/")), ""))
    query = urllib.parse.parse_qs(endpoint.query)
    problems += is_exactly("the path", endpoint.path, "repos/owner/name/pulls")
    problems += is_exactly("the state asked for", query.get("state"), ["open"])
    problems += [] if "--paginate" in args else ["the call does not read every page"]

    def failing(args, **kwargs):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="no")

    try:
        m.list_open_pull_requests("owner/name", run=failing)
        problems.append("a failed gh call did not raise")
    except RuntimeError:
        pass
    return problems


def case_a_pull_request_with_no_shared_history_gets_its_own_row_and_the_rest_are_still_checked(m):
    """Pull request 7 is a commit with no parent, so it shares nothing with main and `git merge-tree` exits 128 for it. It must get
    no files (None, the row "no merge base"), be in no pair, and not stop the check: every other pull request has the same result as
    without it."""
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        orphan = git(repo, "commit-tree", empty_tree, "-m", "no history")
        got = m.check(repo, "main", {**heads, 7: orphan})
    problems = is_exactly("check with an unrelated pull request", got, ({**EXPECTED[0], 7: None}, EXPECTED[1], EXPECTED[2], None))
    row = "| #7 | no merge base |  |"
    report = m.render("main", *got)
    problems += [] if row in report.splitlines() else [f"the report has no line {row!r}"]
    return problems


def case_the_check_moves_no_ref_no_head_and_no_file_of_the_repository(m):
    """The merge results are made with `git commit-tree`, so after check() every ref, HEAD (and the branch it is on), the index and
    the working tree are as they were. A merge made with a checkout and a merge in the repository moves HEAD."""
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)

        def state():
            return {"refs": git(repo, "for-each-ref", "--format=%(refname) %(objectname)"), "head": git(repo, "rev-parse", "HEAD"),
                    "status": git(repo, "status", "--porcelain=v1", "--branch")}

        before = state()
        m.check(repo, "main", heads)
        after = state()
    return is_exactly("the repository after check()", after, before)


def case_the_fetch_keeps_the_token_off_its_command_line_and_in_its_environment(m):
    """fetch_heads runs one git fetch of each pull request's head. The token is in no argument (a command line is readable by other
    processes and logged by the runner), and it reaches git through the environment of that call. The git call is a stub, so
    nothing is fetched."""
    token = "not-a-real-token"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    calls = []

    def stub(repo, *args, env=None, ok=(0,), timeout=None):
        calls.append((args, env or {}))
        return "", 0

    kept = os.environ.get("GH_TOKEN")
    os.environ["GH_TOKEN"] = token
    original = m.git
    m.git = stub
    try:
        m.fetch_heads(".", {5: "abc", 7: "def"})
    finally:
        m.git = original
        if kept is None:
            os.environ.pop("GH_TOKEN", None)
        else:
            os.environ["GH_TOKEN"] = kept
    if len(calls) != 2:
        return [f"fetch_heads made {len(calls)} git calls, wanted 1 for each of 2 heads"]
    problems = []
    for (args, env), refspec in zip(calls, ("+refs/pull/5/head:refs/merge-check/5", "+refs/pull/7/head:refs/merge-check/7")):
        if args[0] != "fetch":
            problems.append(f"the git call is {args[0]!r}, wanted a fetch")
        if args.count(refspec) != 1 or len([a for a in args if a.startswith("+refs/pull/")]) != 1:
            problems.append(f"the fetch is not of {refspec!r} alone: {args}")
        problems += [f"the token is in the command line: argument {i}" for i, arg in enumerate(args) if token in arg or encoded in arg]
        if not any(encoded in value for value in env.values()):
            problems.append("the token is not in the environment of the fetch")
    return problems


def case_markup_in_a_file_name_is_shown_as_text_in_both_tables(m):
    """A conflicted file name comes from a fork head. HTML and Markdown characters in it (angle brackets, an ampersand, emphasis,
    code, strike, a link) are escaped so that none renders, and the line keeps its three cells."""
    names = ["<b>a</b>.txt", "x&y.txt", "*s*_u_`c`~t~[l](m).txt", "a\\b.txt", "p\\|q.txt", "l1\nl2\rl3.txt", "e\r\nf.txt"]
    # A backslash is escaped, so that the one in front of an escaped pipe does not escape that backslash, and a line break is a space.
    escaped = ("&lt;b&gt;a&lt;/b&gt;.txt, x&amp;y.txt, \\*s\\*\\_u\\_\\`c\\`\\~t\\~\\[l\\](m).txt, a\\\\b.txt, p\\\\\\|q.txt, "
               "l1 l2 l3.txt, e  f.txt")
    report = m.render("main", {7: names, 8: ["c.txt"]}, {(7, 8): names}, [])
    problems = []
    for want in (f"| #7 | conflicts | {escaped} |", f"| #7 | #8 | {escaped} |"):
        if want not in report.splitlines():
            problems.append(f"the report has no line {want!r}")
    problems += [f"a raw angle bracket is in the line {line!r}" for line in report.splitlines() if "<" in line or ">" in line]
    return problems


def case_a_www_in_a_file_name_is_escaped_so_that_it_is_no_link(m):
    """GitHub's Markdown makes a link of a lowercase `www.` followed by a host, at the start of the text or after a space, `(`, `*`, `_`
    or `~`. The escape `www\\.` stops it, and the text of the name stays the same when read as text. The escape here is wider on
    purpose: any letter case and any place in the name, as the names below are."""
    names = ["www.example.com/a.txt", "WWW.b.txt", "dir/www.c.txt", "wwww.d.txt", "www\\.e.txt", "Www.f.txt", "d_www.g.txt", "(www.h.txt",
             "www..i.txt", "www.a.www.b&c.txt", "www.a<b>.txt"]
    want = ["www\\.example.com/a.txt", "WWW\\.b.txt", "dir/www\\.c.txt", "wwww\\.d.txt", "www\\\\.e.txt", "Www\\.f.txt", "d\\_www\\.g.txt",
            "(www\\.h.txt", "www\\..i.txt", "www\\.a.www\\.b&amp;c.txt", "www\\.a&lt;b&gt;.txt"]
    problems = is_exactly("the cells", [m.cell(name) for name in names], want)
    report = m.render("main", {7: names, 8: []}, {(7, 8): names}, [])
    for line in (f"| #7 | conflicts | {', '.join(want)} |", f"| #7 | #8 | {', '.join(want)} |"):
        if line not in report.splitlines():
            problems.append(f"the report has no line {line!r}")
    return problems


def case_a_head_that_cannot_be_fetched_is_its_own_row_and_the_table_still_prints(m):
    """The fetch of pull request 5 times out and the others work. fetch_heads names 5 and still fetches the rest, one command each, each
    with a time limit. The table of the others is as it was, and 5 has the row "not fetched" and is named under the pairs."""
    calls = []

    def stub(repo, *args, env=None, ok=(0,), timeout=None):
        calls.append((args[-1], timeout))
        if "refs/pull/5/" in args[-1]:
            raise RuntimeError("git fetch did not finish in 120 seconds")
        return "", 0

    original = m.git
    m.git = stub
    try:
        failed = m.fetch_heads(".", {n: "x" for n in (1, 2, 3, 5, 6)})
    finally:
        m.git = original
    problems = is_exactly("the heads not fetched", failed, [5])
    problems += is_exactly("the heads asked for", [call[0] for call in calls], [f"+refs/pull/{n}/head:refs/merge-check/{n}" for n in (1, 2, 3, 5, 6)])
    problems += [f"the fetch of {call[0]!r} has the time limit {call[1]!r}" for call in calls if not (call[1] and 0 < call[1] <= m.FETCH_SECONDS)]
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        fetched = {n: heads[n] for n in heads if n not in failed}
        got = m.check(repo, "main", fetched)
    report = m.render("main", *got, failed)
    lines = report.splitlines()
    for want in ("| #5 | not fetched |  |", "| #1 | clean |  |", "| #4 | conflicts | c.txt |", "| #1 | #2 | a.txt |", "| #3 | #6 | b.txt |",
                 "Not checked at all, because the head fetch failed or ran out of time: #5.", "Not checked in a pair, because it conflicts with main: #4."):
        if want not in lines:
            problems.append(f"the report has no line {want!r}")
    problems += [] if "| #5 | clean |  |" not in lines else ["the report has a clean row for 5"]
    return problems


def case_the_fetches_of_one_run_have_a_total_time_and_the_heads_after_it_are_not_fetched(m):
    """With a clock that moves 500 seconds for each head, the first fetch has the whole of its own limit, the second has what is left
    of FETCH_TOTAL_SECONDS (100), and the third is not fetched at all, with no git call."""
    ticks = iter([0, 0, 500, 1000])
    calls = []

    def stub(repo, *args, env=None, ok=(0,), timeout=None):
        calls.append(timeout)
        return "", 0

    original = m.git
    m.git = stub
    try:
        failed = m.fetch_heads(".", {1: "a", 2: "b", 3: "c"}, clock=lambda: next(ticks))
    finally:
        m.git = original
    if m.FETCH_TOTAL_SECONDS != 600 or m.FETCH_SECONDS != 120:
        return ["the limits are not 120 and 600, so this case does not mean what it says"]
    return is_exactly("the heads not fetched", failed, [3]) + is_exactly("the time limits of the fetches", calls, [120, 100])


def case_a_run_checks_at_most_max_pairs_pairs_and_the_summary_says_so(m):
    """Five pull requests merge cleanly with main, so there are 10 pairs. With a cap of 1, one pair is merged (the first by number,
    which conflicts) and the report says 1 of 10 and names MAX_PAIRS. With a cap equal to the pairs there is no cut and no line."""
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        cut = m.check(repo, "main", heads, max_pairs=1)
        whole = m.check(repo, "main", heads, max_pairs=10)
    problems = is_exactly("check with a cap of 1", cut, (EXPECTED[0], {(1, 2): ["a.txt"]}, [4], (1, 10)))
    problems += is_exactly("check with a cap of all the pairs", whole, EXPECTED)
    report = m.render("main", *cut)
    problems += [] if "Only 1 of the 10 pairs were checked" in report and "MAX_PAIRS" in report else ["the report does not say that the pairs were cut"]
    problems += [] if "were checked" not in m.render("main", *whole) else ["a report with no cut says that pairs were cut"]
    if not isinstance(m.MAX_PAIRS, int) or m.MAX_PAIRS < 1:
        problems.append("MAX_PAIRS is not a whole number of at least 1")
    problems += cap_with_a_conflict_past_it(m)
    return problems


def cap_with_a_conflict_past_it(m):
    """Five pull requests, ten pairs, a cap of 3, and the first conflict at the fourth pair (1 and 5, the first pair past the cap): the
    pair is not merged, the cut says 3 of 10, and the report does not say that no pair conflicts. With a cap of 4 the pair is found."""
    with tempfile.TemporaryDirectory() as folder:
        repo, made = make_repo(folder)
        # 1 and 5 are the heads that conflict with each other. The others conflict with 1 and 5 in no pair, and 3 and 4 with each other
        # at the eighth pair, past the cap as well.
        heads = {1: made[1], 2: made[5], 3: made[3], 4: made[6], 5: made[2]}
        got = m.check(repo, "main", heads, max_pairs=3)
        found = m.check(repo, "main", heads, max_pairs=4)
    problems = is_exactly("check with a cap of 3", got, ({n: [] for n in heads}, {}, [], (3, 10)))
    problems += is_exactly("the pairs of a cap of 4", found[1], {(1, 5): ["a.txt"]})
    report = m.render("main", *got)
    if "No pair of pull requests conflicts." in report.splitlines():
        problems.append("a report of 3 of 10 pairs says that no pair of pull requests conflicts")
    if "No pair that was checked conflicts. This covers only the pairs that were checked, and the lines below say what was not." not in report.splitlines():
        problems.append("a report of 3 of 10 pairs does not say that it covers only the pairs that were checked")
    return problems


def case_the_no_conflict_sentence_covers_only_the_pairs_that_were_checked(m):
    """Two heads of five are not fetched (2 and 6, the partners of 1 and 3): the pairs of the three that are checked do not conflict, and
    the report must not say that no pair of pull requests conflicts. The same when every fetch failed, with no table of pairs and every
    row not fetched. Only a run that checked every pair keeps the plain sentence."""
    plain, covers = "No pair of pull requests conflicts.", "No pair that was checked conflicts. This covers only the pairs that were checked, and the lines below say what was not."
    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        fetched = {n: heads[n] for n in (1, 3, 4, 5)}
        some = m.render("main", *m.check(repo, "main", fetched), [2, 6])
        every = m.render("main", *m.check(repo, "main", {}), [1, 2, 3, 4, 5, 6])
        whole = m.render("main", *m.check(repo, "main", {n: heads[n] for n in (1, 3, 5)}))
        # Head 4 conflicts with main and is in no pair, and an orphan head has no merge base and is in no pair either. No pair of the
        # rest conflicts, and neither report may say that no pair of pull requests conflicts (#79).
        left = m.render("main", *m.check(repo, "main", {n: heads[n] for n in (1, 3, 4, 5)}))
        empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        # Two orphans (different messages, so two different commits): a line that names only the first of them is wrong.
        orphan = m.render("main", *m.check(repo, "main", {1: heads[1], 3: heads[3], 5: heads[5], 7: git(repo, "commit-tree", empty_tree, "-m", "no history"),
                                                          8: git(repo, "commit-tree", empty_tree, "-m", "no history either")}))
        # MAX_PAIRS cut the pairs and a head is not fetched as well: the line of the cut and the line of the head are both there.
        both = m.render("main", {1: [], 2: [], 3: []}, {}, [], (1, 3), [4])
    problems = []
    for what, report in (("two heads not fetched", some), ("every fetch failed", every), ("a head that conflicts with main", left),
                         ("a head with no merge base", orphan)):
        lines = report.splitlines()
        if plain in lines:
            problems.append(f"{what}: the report says that no pair of pull requests conflicts")
        if covers not in lines:
            problems.append(f"{what}: the report does not say that it covers only the pairs that were checked")
    if "Not checked in a pair, because it conflicts with main: #4." not in left.splitlines():
        problems.append("a head that conflicts with main: the report does not name 4")
    if "Not checked in a pair, because it shares no history with main: #7, #8." not in orphan.splitlines():
        problems.append("a head with no merge base: the report does not name 7 and 8")
    problems += [] if "shares no history" not in left and "shares no history" not in whole else ["a report with no orphan head names one"]
    for want in ("Only 1 of the 3 pairs were checked, the first by pull request number, because a run checks at most 500 pairs (MAX_PAIRS in tools/merge_check.py), gives all its merges 180 seconds (MERGE_TOTAL_SECONDS) and stops a merge after 60 seconds (MERGE_SECONDS). The other 2 are not reported.",
                 "Not checked at all, because the head fetch failed or ran out of time: #4."):
        if want not in both.splitlines():
            problems.append(f"a cut and a head not fetched: the report has no line {want!r}")
    for number in (1, 2, 3, 4, 5, 6):
        if f"| #{number} | not fetched |  |" not in every.splitlines():
            problems.append(f"every fetch failed: no row not fetched for {number}")
    problems += [] if "| #2 | not fetched |  |" in some.splitlines() and "Not checked at all, because the head fetch failed or ran out of time: #2, #6." in some.splitlines() else ["two heads not fetched: the report does not name 2 and 6"]
    problems += [] if plain in whole.splitlines() and covers not in whole.splitlines() else ["every pair checked: the report has no plain sentence"]
    return problems


def case_a_run_exits_1_when_no_head_was_fetched_and_a_failed_fetch_among_fetched_heads_is_exit_0(m):
    """main() with the list and the fetches stubbed, on the repository of the cases. With two heads of six not fetched, or one, the exit
    is 0 and the report is in the summary. With every fetch failed the exit is 1 and the summary still has the report, a row not
    fetched for each head. With no open pull request the exit is 0."""
    problems = []

    def run(opened, failed):
        with tempfile.TemporaryDirectory() as folder:
            repo, heads = make_repo(folder)
            for number in heads:
                if number in opened and number not in failed:
                    git(repo, "update-ref", f"refs/merge-check/{number}", heads[number])
            summary = pathlib.Path(folder) / "summary.md"
            originals = (m.list_open_pull_requests, m.fetch_heads)
            m.list_open_pull_requests = lambda repository: {n: heads[n] for n in opened}
            m.fetch_heads = lambda repo, listed: sorted(failed)
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    code = m.main(["--repository", "o/r", "--repo", str(repo), "--base", "main", "--summary", str(summary)])
            finally:
                m.list_open_pull_requests, m.fetch_heads = originals
            return code, summary.read_text(encoding="utf-8").splitlines() if summary.exists() else []

    code, lines = run({1, 2, 3, 4, 5, 6}, {2, 6})
    problems += is_exactly("the exit code of two failed fetches", code, 0)
    problems += [] if "| #2 | not fetched |  |" in lines and "| #1 | clean |  |" in lines else ["two failed fetches: the summary has no table of both"]
    code, lines = run({1, 2, 3, 4, 5, 6}, {5})
    problems += is_exactly("the exit code of one failed fetch among others fetched", code, 0)
    # The fetch of 5 fails and the rest work: the row of 5, the pairs of the others and the line that names 5 are all in the summary,
    # and the check of the others does not stop on the ref that 5 does not have.
    for want in ("| #5 | not fetched |  |", "| #1 | #2 | a.txt |", "| #3 | #6 | b.txt |",
                 "Not checked at all, because the head fetch failed or ran out of time: #5."):
        if want not in lines:
            problems.append(f"one failed fetch: the summary has no line {want!r}")
    code, lines = run({1, 2, 3}, {1, 2, 3})
    problems += is_exactly("the exit code of every fetch failed", code, 1)
    problems += [] if all(f"| #{n} | not fetched |  |" in lines for n in (1, 2, 3)) else ["every fetch failed: the summary lacks the rows not fetched"]
    code, lines = run({4}, {4})
    problems += is_exactly("the exit code of the only head not fetched", code, 1)
    # Every head that was fetched conflicts with main: the check ran, so the exit is 0 and the row says what it found.
    code, lines = run({4}, set())
    problems += is_exactly("the exit code of every fetched head conflicting with main", code, 0)
    problems += [] if "| #4 | conflicts | c.txt |" in lines else ["every fetched head conflicts with main: the summary lacks the row of 4"]
    code, lines = run(set(), set())
    problems += is_exactly("the exit code of no open pull request", code, 0)
    problems += [] if "No pull request is open." in lines else ["no open pull request: the summary lacks its line"]
    # A list that does not answer is a script error: main() raises, which is exit 1 of the script, and it is not read as no pull request.
    original = m.list_open_pull_requests

    def unanswered(repository):
        raise RuntimeError("gh api exited 1: no answer")

    m.list_open_pull_requests = unanswered
    try:
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            m.main(["--repository", "o/r", "--repo", folder, "--summary", ""])
        problems.append("a list that did not answer was read as a run: main() returned")
    except RuntimeError:
        pass
    finally:
        m.list_open_pull_requests = original
    return problems


def case_a_git_command_over_its_time_limit_is_killed_with_what_it_started(m):
    """A git alias that runs `sleep` leaves a process that holds git's output pipes open, like the helpers of a fetch. git() with a
    timeout must raise, and not wait for that process to end: it is done within 5 seconds of a 10 second sleep. It runs in a thread
    that is joined with a limit, so that a git() that does wait fails this case and does not hold the run."""
    answers = []

    def run():
        try:
            m.git(HERE, "-c", "alias.hang=!sleep 10", "hang", timeout=0.5)
            answers.append("a command over its limit returned")
        except RuntimeError as error:
            answers.append(str(error))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    if worker.is_alive():
        return ["a command over its limit was still waited on 5 seconds later"]
    return [] if len(answers) == 1 and "did not finish" in answers[0] else [f"the command gave {answers!r}"]


def case_a_slow_merge_ends_with_a_row_and_a_line_and_the_merges_of_a_run_have_a_total_time(m):
    """A merge that runs over its limit raises GitTimeout, and the check must not stop on it. The cases make merge_tree raise it, or
    use a clock that moves, around the real merges of the cases' repository.
      - The merge of pull request 2 with main is too slow: 2 is in no table of the check and no pair, its number is in `unmerged`,
        the others are checked as without it, and each merge was given MERGE_SECONDS.
      - A clock that moves 130 seconds for each merge, with the 180 seconds of MERGE_TOTAL_SECONDS: the first merge has the 60 seconds
        of its own limit, the second has the 50 that are left, the third pull request is not merged at all, and the pair of the first
        two is not merged either: the cut is 0 of 1.
      - A clock that moves 70 seconds for each merge: the pair merge of 1 and 2 gets the 40 seconds that are left, so the limits are
        60, 60 and 40.
      - render() with pull requests not merged: each has its row, "No pull request is open." is not said when they are the only
        ones, and "No pair of pull requests conflicts." is not said beside them.
      - The second pair merge is too slow: the first pair is reported, and the cut is 1 of 10.
      - main() puts the row "not merged" and the line that names the pull request into the summary, and exits 0."""
    problems = []
    original = m.merge_tree

    def slow(wanted, seen):
        def merge(repo, ours, theirs, timeout=None):
            seen.append((ours, theirs, timeout))
            if wanted(ours, theirs):
                raise m.GitTimeout("git merge-tree did not finish in 60 seconds")
            return original(repo, ours, theirs, timeout=timeout)
        return merge

    with tempfile.TemporaryDirectory() as folder:
        repo, heads = make_repo(folder)
        seen, unmerged = [], []
        m.merge_tree = slow(lambda ours, theirs: theirs == heads[2] and ours == "main", seen)
        try:
            got = m.check(repo, "main", heads, unmerged=unmerged)
        finally:
            m.merge_tree = original
        problems += is_exactly("check with the merge of 2 over its limit", got,
                               ({1: [], 3: [], 4: ["c.txt"], 5: [], 6: []}, {(3, 6): ["b.txt"]}, [4], None))
        problems += is_exactly("the pull requests not merged", unmerged, [2])
        problems += is_exactly("the limit of each merge", sorted({timeout for _, _, timeout in seen}), [m.MERGE_SECONDS])
        report = m.render("main", *got, unmerged=unmerged)
        for want in ("| #2 | not merged |  |", "| #1 | clean |  |",
                     "Not checked at all, because the merge with main ran over its time or the time for the merges was used: #2."):
            problems += [] if want in report.splitlines() else [f"the report has no line {want!r}"]
        problems += [] if "No pair of pull requests conflicts." not in report.splitlines() else ["a report with a pull request not merged says that no pair conflicts"]

        seen, unmerged = [], []
        m.merge_tree = slow(lambda ours, theirs: False, seen)
        try:
            got = m.check(repo, "main", {1: heads[1], 2: heads[2], 3: heads[3]}, clock=lambda: 130 * len(seen), unmerged=unmerged)
        finally:
            m.merge_tree = original
        if (m.MERGE_SECONDS, m.MERGE_TOTAL_SECONDS) != (60, 180):
            problems.append("the limits are not 60 and 180, so this case does not mean what it says")
        problems += is_exactly("check with a total time that the merges use up", got, ({1: [], 2: []}, {}, [], (0, 1)))
        problems += is_exactly("the pull requests not merged when the total is used", unmerged, [3])
        problems += is_exactly("the limits of the merges under a total", [timeout for _, _, timeout in seen], [60, 50])

        # A clock that moves 70 seconds for each merge, pull requests 1 and 2 and their pair: the pair merge gets what is left of the
        # total (180 - 140), not the whole 60 seconds, so a run cannot go past the total by up to MERGE_SECONDS.
        seen, unmerged = [], []
        m.merge_tree = slow(lambda ours, theirs: False, seen)
        try:
            m.check(repo, "main", {1: heads[1], 2: heads[2]}, clock=lambda: 70 * len(seen), unmerged=unmerged)
        finally:
            m.merge_tree = original
        problems += is_exactly("the limits of two merges and their pair merge under a total", [timeout for _, _, timeout in seen], [60, 60, 40])

        # The report of pull requests that were not merged is checked on its own, with no pull request in the answer of check().
        only = m.render("main", {}, {}, [], None, (), [1, 2]).splitlines()
        for want in ("| #1 | not merged |  |", "| #2 | not merged |  |"):
            problems += [] if want in only else [f"a report of only pull requests not merged has no row {want!r}"]
        problems += [] if "No pull request is open." not in only else ["a report of only pull requests not merged says that no pull request is open"]
        some = m.render("main", {1: [], 3: []}, {}, [], None, (), [2]).splitlines()
        problems += [] if "No pair of pull requests conflicts." not in some else ["a report with a pull request not merged and the rest clean says that no pair conflicts"]

        seen, unmerged = [], []
        m.merge_tree = slow(lambda ours, theirs: ours != "main" and len([1 for s in seen if s[0] != "main"]) == 2, seen)
        try:
            got = m.check(repo, "main", heads, unmerged=unmerged)
        finally:
            m.merge_tree = original
        problems += is_exactly("check with the second pair over its limit", got, (EXPECTED[0], {(1, 2): ["a.txt"]}, [4], (1, 10)))
        problems += is_exactly("no pull request not merged when only a pair is slow", unmerged, [])
        problems += [] if "Only 1 of the 10 pairs were checked" in m.render("main", *got) else ["the report does not say that the pairs were cut"]

        # The same through main(): the summary has the row and the line, and a slow merge is no failed job.
        for number in heads:
            git(repo, "update-ref", f"refs/merge-check/{number}", heads[number])
        summary = pathlib.Path(folder) / "summary.md"
        originals = (m.list_open_pull_requests, m.fetch_heads)
        m.list_open_pull_requests = lambda repository: dict(heads)
        m.fetch_heads = lambda repo, listed: []
        m.merge_tree = slow(lambda ours, theirs: theirs == heads[2] and ours == "main", [])
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = m.main(["--repository", "o/r", "--repo", str(repo), "--base", "main", "--summary", str(summary)])
        finally:
            m.list_open_pull_requests, m.fetch_heads = originals
            m.merge_tree = original
        lines = summary.read_text(encoding="utf-8").splitlines()
        problems += is_exactly("the exit code of a slow merge", code, 0)
        problems += [] if "| #2 | not merged |  |" in lines else ["main: the summary has no row not merged for 2"]
    return problems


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


def trigger_names(text):
    """The names under the top-level `on:` of a workflow, or None when there is no `on:` block. `on: push` on one line has none."""
    lines = text.split("\n")
    if "on:" not in lines:
        return None
    names = []
    for line in lines[lines.index("on:") + 1:]:
        if line and not line.startswith((" ", "#")):
            break
        found = re.fullmatch(r"  ([\w-]+):.*", line)
        if found:
            names.append(found.group(1))
    return names


def workflow_problems(text):
    """What is wrong with the text of merge-check.yml: it runs on the hour (the one cron line, minute 17 of every hour) and on no
    other trigger, reads and writes nothing in the repository (read permissions only, no `: write` anywhere), has one job with a
    timeout, pins every action to a full commit hash, keeps no credential in its checkout, reads no expression in a run line, and
    cancels a run that the next one replaces."""
    problems = []
    problems += is_exactly("the triggers", trigger_names(text), ["schedule"])
    problems += is_exactly("the cron lines", re.findall(r"^\s*- cron:\s*(.+?)\s*$", text, re.MULTILINE), ['"17 * * * *"'])
    problems += [f"an action is not pinned to a 40 character commit hash: {used}"
                 for used in re.findall(r"^\s*(?:- )?uses:\s*(\S+)", text, re.MULTILINE) if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", used)]
    for need in ("  contents: read\n", "  pull-requests: read\n", "  cancel-in-progress: true\n", "          fetch-depth: 0\n"):
        if need not in text:
            problems.append(f"it has no line {need.strip()!r}")
    if re.search(r": write\b", text):
        problems.append("it asks for a write permission")
    jobs = jobs_of(text)
    problems += is_exactly("the jobs", sorted(jobs), ["merge-check"])
    if not re.search(r"^    timeout-minutes: \d+$", jobs.get("merge-check", ""), re.MULTILINE):
        problems.append("the job has no timeout")
    if text.count("uses: actions/checkout@") != text.count("persist-credentials: false"):
        problems.append("a checkout keeps its credential")
    problems += [f"a run line reads an expression: {line.strip()}" for line in text.split("\n") if line.strip().startswith("run:") and "${{" in line]
    return problems


def case_the_workflow_runs_on_the_hour_only_with_read_permissions(m):
    """The text of .github/workflows/merge-check.yml has no problem."""
    return workflow_problems(WORKFLOW.read_text(encoding="utf-8"))


CASES = [
    case_the_check_reports_the_pair_that_conflicts_and_the_pull_request_that_conflicts_with_main_only,
    case_the_table_names_each_pull_request_its_state_its_files_and_each_pair,
    case_a_file_name_with_a_pipe_does_not_end_the_cell,
    case_a_merge_that_git_cannot_do_is_an_error_and_not_a_clean_merge,
    case_a_clean_merge_has_no_files_and_a_conflict_names_each_file_once,
    case_a_file_name_outside_ascii_is_the_name_and_not_gits_quoted_form,
    case_the_list_asks_for_open_pull_requests_and_every_page_of_them,
    case_a_pull_request_with_no_shared_history_gets_its_own_row_and_the_rest_are_still_checked,
    case_the_check_moves_no_ref_no_head_and_no_file_of_the_repository,
    case_the_fetch_keeps_the_token_off_its_command_line_and_in_its_environment,
    case_markup_in_a_file_name_is_shown_as_text_in_both_tables,
    case_a_head_that_cannot_be_fetched_is_its_own_row_and_the_table_still_prints,
    case_the_fetches_of_one_run_have_a_total_time_and_the_heads_after_it_are_not_fetched,
    case_a_run_checks_at_most_max_pairs_pairs_and_the_summary_says_so,
    case_a_git_command_over_its_time_limit_is_killed_with_what_it_started,
    case_the_workflow_runs_on_the_hour_only_with_read_permissions,
    case_a_www_in_a_file_name_is_escaped_so_that_it_is_no_link,
    case_the_no_conflict_sentence_covers_only_the_pairs_that_were_checked,
    case_a_run_exits_1_when_no_head_was_fetched_and_a_failed_fetch_among_fetched_heads_is_exit_0,
    case_a_slow_merge_ends_with_a_row_and_a_line_and_the_merges_of_a_run_have_a_total_time,
]
CASES_BY_NAME = {case.__name__: case for case in CASES}
(CHECK, TABLE, PIPE, ERROR, FILES, UNICODE_NAME, LIST, NO_BASE, UNTOUCHED, FETCH, MARKUP, NOT_FETCHED, FETCH_TOTAL, CAP, KILL,
 WORKFLOW_CASE, WWW, SENTENCE, EXIT, MERGE_TIME) = (case.__name__ for case in CASES)

PAIR_LOOP = ("    for done, (a, b) in enumerate(itertools.combinations(sorted(merged), 2)):\n"
             "        left = MERGE_TOTAL_SECONDS - (clock() - started)\n        if done == max_pairs or left <= 0:\n"
             "            cut = (done, total)\n            break\n"
             "        try:\n            _, files = merge_tree(repo, merged[a], merged[b], timeout=min(MERGE_SECONDS, left))\n"
             "        except GitTimeout as error:\n            print(f\"pair #{a} and #{b}: not merged, {error}\", file=sys.stderr)\n"
             "            cut = (done, total)\n            break\n")

# (name, the exact text to replace once, its replacement, the case that must fail on it)
PLANTS = [
    ("the pair check skips main", PAIR_LOOP,
     "    for a, b in itertools.combinations(sorted(heads), 2):\n        _, files = merge_tree(repo, heads[a], heads[b])\n", CHECK),
    ("a run has no cap on its pairs", "        if done == max_pairs or left <= 0:\n", "        if left <= 0:\n", CAP),
    ("a run checks one pair past its cap", "        if done == max_pairs or left <= 0:\n", "        if done > max_pairs or left <= 0:\n", CAP),
    ("a cut is not said", "    if cut:\n", "    if False:\n", CAP),
    ("a report of pairs not all checked says that no pair conflicts", "    elif not_fetched or unmerged or cut or left_out or no_base:\n", "    elif False:\n", SENTENCE),
    ("a report of a cut says that no pair conflicts", "    elif not_fetched or unmerged or cut or left_out or no_base:\n", "    elif not_fetched or unmerged or left_out or no_base:\n", CAP),
    ("a report of heads not fetched says that no pair conflicts", "    elif not_fetched or unmerged or cut or left_out or no_base:\n", "    elif unmerged or cut or left_out or no_base:\n", SENTENCE),
    ("a report of a head that conflicts with main says that no pair conflicts", "    elif not_fetched or unmerged or cut or left_out or no_base:\n",
     "    elif not_fetched or unmerged or cut or no_base:\n", SENTENCE),
    ("a report of a head with no merge base says that no pair conflicts", "    elif not_fetched or unmerged or cut or left_out or no_base:\n",
     "    elif not_fetched or unmerged or cut or left_out:\n", SENTENCE),
    ("a head with no merge base is not named", "    if no_base:\n", "    if False:\n", SENTENCE),
    ("the line of a cut is dropped when a head is not fetched", "    if cut:\n", "    if cut and not not_fetched:\n", SENTENCE),
    ("a run exits 1 when every fetched head conflicts with main", "    if opened and not heads:\n",
     "    if opened and not any(files == [] for files in against_main.values()):\n", EXIT),
    ("a list that did not answer is read as no pull request", "    opened = list_open_pull_requests(args.repository)\n",
     "    try:\n        opened = list_open_pull_requests(args.repository)\n    except RuntimeError:\n        return 0\n", EXIT),
    ("a run with no head fetched exits 0", "    if opened and not heads:\n", "    if False:\n", EXIT),
    ("a run exits 1 for any head not fetched", "    if opened and not heads:\n", "    if not_fetched:\n", EXIT),
    ("a run with no open pull request exits 1", "    if opened and not heads:\n", "    if not heads:\n", EXIT),
    ("a run writes no report when no head was fetched", "    print(report)\n    if args.summary:\n", "    if not heads:\n        return 1\n    print(report)\n    if args.summary:\n", EXIT),
    ("main leaves the heads not fetched out of the report", "render(args.base, against_main, pairs, left_out, cut, not_fetched, unmerged)",
     "render(args.base, against_main, pairs, left_out, cut)", EXIT),
    ("main reads the ref of a head that was not fetched", "for n in opened if n not in not_fetched}", "for n in opened}", EXIT),
    ("a www in a name is not escaped", '    return WWW.sub(lambda found: found.group()[:-1] + "\\\\.", escaped)\n', "    return escaped\n", WWW),
    ("a www in capitals is not escaped", "re.compile(r\"www\\.\", re.IGNORECASE)", "re.compile(r\"www\\.\")", WWW),
    ("a backslash in a name is not escaped", r'"\\": "\\\\", ', "", MARKUP),
    ("a carriage return in a name is not a space", r'"\r": " ", ', "", MARKUP),
    ("a line feed in a name is not a space", r', "\n": " "}', "}", MARKUP),
    ("a head that is not fetched has no row", "            if number in not_fetched:\n", "            if False:\n", NOT_FETCHED),
    ("a fetch that fails stops the run", "        except RuntimeError as error:\n", "        except KeyError as error:\n", NOT_FETCHED),
    ("a fetch has no time limit", "timeout=min(FETCH_SECONDS, left))", "timeout=None)", NOT_FETCHED),
    ("the fetches have no total time", "        if left <= 0:\n            print(f\"#{number}: not fetched", "        if False:\n            print(f\"#{number}: not fetched", FETCH_TOTAL),
    ("a fetch has the whole limit whatever is left of the total", "timeout=min(FETCH_SECONDS, left))", "timeout=FETCH_SECONDS)", FETCH_TOTAL),
    ("the heads are fetched with one command", "        try:\n            git(repo, \"fetch\", \"--no-tags\", \"origin\", f\"+refs/pull/{number}/head:refs/merge-check/{number}\", env=env,",
     "        try:\n            git(repo, \"fetch\", \"--no-tags\", \"origin\", *[f\"+refs/pull/{n}/head:refs/merge-check/{n}\" for n in sorted(heads)], env=env,", NOT_FETCHED),
    # The kill is one line on Posix and another on Windows, and only the one that runs can be planted.
    ("a command over its limit is killed without what it started",
     *(("os.killpg(proc.pid, signal.SIGKILL)", "proc.kill()") if os.name == "posix" else
       ('subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)', "proc.kill()")), KILL),
    ("an angle bracket in a name is not escaped", r'"<": "&lt;", ', "", MARKUP),
    ("a closing angle bracket in a name is not escaped", r'">": "&gt;", ', "", MARKUP),
    ("an ampersand in a name is not escaped", r'"&": "&amp;", ', "", MARKUP),
    ("an asterisk in a name is not escaped", r'"*": "\\*", ', "", MARKUP),
    ("an underscore in a name is not escaped", r'"_": "\\_", ', "", MARKUP),
    ("a backtick in a name is not escaped", r'"`": "\\`", ', "", MARKUP),
    ("a tilde in a name is not escaped", r'"~": "\\~",', "", MARKUP),
    ("a bracket in a name is not escaped", r'"[": "\\[", "]": "\\]", ', "", MARKUP),
    ("a pull request that conflicts with main joins the pairs", "        if not files:\n            merged[number] =", "        if True:\n            merged[number] =", CHECK),
    ("the check against main reports every pull request clean", "        against_main[number] = files\n", "        against_main[number] = []\n", CHECK),
    ("every pair is reported, conflicting or not", "        if files:\n            pairs[(a, b)] = files\n", "        pairs[(a, b)] = files\n", CHECK),
    ("the check leaves out no pull request", "sorted(n for n, files in against_main.items() if files)", "[]", CHECK),
    ("the table drops the files of a pull request",
     "| {state} | {cell(', '.join(files or []))} |", "| {state} | |", TABLE),
    ("the table drops the files of a pair", "| #{a} | #{b} | {cell(', '.join(files))} |", "| #{a} | #{b} | |", TABLE),
    ("the table calls a conflict clean", 'else "conflicts" if files else "clean"', 'else "clean"', TABLE),
    ("the table calls a pull request with no merge base clean", '"no merge base" if files is None else ', "", TABLE),
    ("a pull request with no merge base is not told apart from a clean one", "            against_main[number] = None\n",
     "            against_main[number] = []\n", NO_BASE),
    ("a pull request with no merge base is merged and stops the table", "        if not has_merge_base(repo, base, heads[number]):\n",
     "        if False:\n", NO_BASE),
    ("the fetch carries the token on its command line",
     '    git(repo, "fetch", "--no-tags", "origin",',
     '    git(repo, "-c", "http.extraheader=" + env.get("GIT_CONFIG_VALUE_0", ""), "fetch", "--no-tags", "origin",', FETCH),
    ("the fetch carries no token at all", '    token = os.environ.get("GH_TOKEN", "")\n', '    token = ""\n', FETCH),
    ("a merge result is made with a checkout and a merge in the working tree",
     '    out, _ = git(repo, "commit-tree", tree, "-p", base, "-p", head, "-m", "merge-check", env=IDENTITY)\n    return out.strip()\n',
     '    git(repo, "checkout", "-q", "--detach", base)\n    git(repo, "merge", "-q", "--no-ff", "-m", "merge-check", head, env=IDENTITY)\n'
     '    return git(repo, "rev-parse", "HEAD")[0].strip()\n', UNTOUCHED),
    ("the table does not name the pull request left out of pairs", "    if left_out:\n", "    if False:\n", TABLE),
    ("the table of an empty list says nothing", '        lines.append("No pull request is open.")', "        pass", TABLE),
    ("the table of no pair says nothing", '        lines.append("No pair of pull requests conflicts.")', "        pass", TABLE),
    ("a pipe in a name ends the cell", r'"|": "\\|", ', "", PIPE),
    ("an answer with no tree is read as a merge", "    if not re.fullmatch(", "    if False and not re.fullmatch(", ERROR),
    ("a conflict names no file", "            files.append(name)", "            pass", FILES),
    ("a clean merge names its tree as a file", "    if code == 1:\n        for name in ([rest] if rest else []) + fields[1:]:", "    if True:\n        for name in [first] + fields[1:]:", FILES),
    ("the merge runs without -z", '"--write-tree", "-z", ', '"--write-tree", ', UNICODE_NAME),
    ("the pair loop drops the last clean pull request", "enumerate(itertools.combinations(sorted(merged), 2))",
     "enumerate(itertools.combinations(sorted(merged)[:-1], 2))", CHECK),
    ("a merge has no time limit", "merge_tree(repo, base, heads[number], timeout=min(MERGE_SECONDS, left))", "merge_tree(repo, base, heads[number])", MERGE_TIME),
    ("a merge has the whole limit whatever is left of the total", "merge_tree(repo, base, heads[number], timeout=min(MERGE_SECONDS, left))",
     "merge_tree(repo, base, heads[number], timeout=MERGE_SECONDS)", MERGE_TIME),
    ("a slow merge with main stops the run", "        except GitTimeout as error:\n            print(f\"#{number}: not merged,", "        except KeyError as error:\n            print(f\"#{number}: not merged,", MERGE_TIME),
    ("a slow merge with main is merged as a clean one", "            unmerged.append(number)\n            continue\n        if not has_merge_base", "            unmerged.append(number)\n            against_main[number] = []\n            continue\n        if not has_merge_base", MERGE_TIME),
    ("the merges with main have no total time", "        if left <= 0:\n            print(f\"#{number}: not merged", "        if False:\n            print(f\"#{number}: not merged", MERGE_TIME),
    ("the pair merges have no total time", "        if done == max_pairs or left <= 0:\n", "        if done == max_pairs:\n", MERGE_TIME),
    ("a slow pair merge stops the run", "        except GitTimeout as error:\n            print(f\"pair #", "        except KeyError as error:\n            print(f\"pair #", MERGE_TIME),
    ("a pair merge has the whole limit whatever is left of the total", "merge_tree(repo, merged[a], merged[b], timeout=min(MERGE_SECONDS, left))",
     "merge_tree(repo, merged[a], merged[b], timeout=MERGE_SECONDS)", MERGE_TIME),
    ("the table is not made when only pull requests are not merged", "    if against_main or not_fetched or unmerged:\n", "    if against_main or not_fetched:\n", MERGE_TIME),
    ("a report of a pull request not merged and the rest clean says that no pair conflicts", "    elif not_fetched or unmerged or cut or left_out or no_base:\n",
     "    elif not_fetched or cut or left_out or no_base:\n", MERGE_TIME),
    ("a pair merge has no time limit","merge_tree(repo, merged[a], merged[b], timeout=min(MERGE_SECONDS, left))", "merge_tree(repo, merged[a], merged[b])", MERGE_TIME),
    ("the table has no row for a pull request not merged", "            if number in unmerged:\n", "            if False:\n", MERGE_TIME),
    ("the report does not name the pull requests not merged", "    if unmerged:\n        lines +=", "    if False:\n        lines +=", MERGE_TIME),
    ("main leaves the pull requests not merged out of the report", "cut, not_fetched, unmerged)\n", "cut, not_fetched)\n", MERGE_TIME),
    ("the list asks for every state", "pulls?state=open&base=main", "pulls?state=all&base=main", LIST),
    ("the list reads one page", '"api", "--paginate", ', '"api", ', LIST),
]

# (name, the exact text to replace once, its replacement): the workflow with one edit, and workflow_problems must report a problem.
WORKFLOW_PLANTS = [
    ("it runs on a push", "on:\n  # Hourly", "on:\n  push:\n    branches: [main]\n  # Hourly"),
    ("it has no schedule", '    - cron: "17 * * * *"\n', ""),
    ("it runs on a pull request event as well", "on:\n  # Hourly", "on:\n  pull_request_target:\n    types: [opened]\n  # Hourly"),
    ("it runs after another workflow", "on:\n  # Hourly", "on:\n  workflow_run:\n    workflows: [ci]\n    types: [completed]\n  # Hourly"),
    ("its trigger is on one line", "on:\n  # Hourly, at minute 17 and not on the hour, when the scheduler is busiest.\n  schedule:\n    - cron: \"17 * * * *\"\n",
     "on: [push]\n"),
    ("it runs daily", '    - cron: "17 * * * *"\n', '    - cron: "17 3 * * *"\n'),
    ("it runs twice an hour", '    - cron: "17 * * * *"\n', '    - cron: "17 * * * *"\n    - cron: "47 * * * *"\n'),
    ("it can write pull requests", "  pull-requests: read\n", "  pull-requests: write\n"),
    ("it can write the contents", "  contents: read\n", "  contents: write\n"),
    ("it can write everything", "permissions:\n  contents: read\n", "permissions: write-all\n  contents: read\n"),
    ("its checkout is a tag and not a hash", "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0", "actions/checkout@v6"),
    ("its checkout is a short hash", "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803", "actions/checkout@d23441a"),
    ("it cannot read pull requests", "  pull-requests: read\n", ""),
    ("it has no timeout", "    timeout-minutes: 15\n", ""),
    ("its checkout keeps the credential", "          persist-credentials: false\n", ""),
    ("its checkout is shallow", "          fetch-depth: 0\n", ""),
    ("a run line reads an expression", 'run: python3 tools/merge_check.py --repository "$REPOSITORY"', 'run: python3 tools/merge_check.py --repository "${{ github.repository }}"'),
    ("a run is not cancelled by the next", "  cancel-in-progress: true\n", "  cancel-in-progress: false\n"),
]


class Cases(unittest.TestCase):
    def test_every_case_passes_on_the_unchanged_module(self):
        module = load(SOURCE.read_text(encoding="utf-8"))
        for case in CASES:
            with self.subTest(case.__name__):
                self.assertEqual(case(module), [], case.__name__)

    def test_every_plant_is_caught_by_its_case(self):
        source = SOURCE.read_text(encoding="utf-8")
        for name, old, new, case_name in PLANTS:
            with self.subTest(name):
                self.assertEqual(source.count(old), 1, f"plant {name!r}: the text to replace is not in the module exactly once")
                planted = load(source.replace(old, new))
                try:
                    found = CASES_BY_NAME[case_name](planted)
                except Exception as error:  # a plant that makes the case crash is caught too
                    found = [repr(error)]
                self.assertNotEqual(found, [], f"plant {name!r} passed {case_name}")

    def test_every_workflow_plant_is_caught(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for name, old, new in WORKFLOW_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in the workflow exactly once")
                self.assertNotEqual(workflow_problems(text.replace(old, new)), [], f"plant {name!r} passed the workflow case")

    def test_the_module_and_its_cases_parse_as_python_3_10(self):
        ast.parse(SOURCE.read_text(encoding="utf-8"), feature_version=(3, 10))
        ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
