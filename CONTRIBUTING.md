# Contributing

This repository takes two kinds of contribution: components and reviews.

## Components

A component is one step of an agent workflow that does not depend on the workflow engine. The same component works in n8n, Mistral Workflows, Microsoft Agent Framework, Logic Apps, a Claude Code routine, or a SQL Agent job. The engine only calls the component and passes its output to the next step.

Each component is one of these kinds:

| Kind | What it does | Example |
|---|---|---|
| Fixed step | Runs the same code on every run. | Read the deadlocks from last night. |
| Gate | Decides if the workflow continues, stops, or waits. | Stop with "could not check" when collection is not healthy. |
| Agent step | Gives one task to a model, with a fixed prompt, a list of tools and a cost limit. | Explain one blocking chain. |
| Check | Tests the output of another step. | List each number in a report that is not in the data. |

### What a component folder holds

Each component is a folder under `components/`, named in lowercase with hyphens. The folder holds these files:

- A `README.md` made from `components/_template/README.md`. This file is the contract of the component.
- The code, in T-SQL or in Python 3.10 or later. Python code uses only the standard library, so that students have nothing to install.
- A test that fails on a known defect. A test that passes on broken code does not count.

### Rules for components

1. A component never imports or names a workflow engine. Its input and its output are JSON or a result set. The wiring for an engine goes under `engines/<engine>/`.
2. An agent step names no model in its contract. It can name the model that it was tested with.
3. The status word says whether the component could do its job: `ok`, `empty`, `unavailable`, `not_collected`, `precondition` or `error`. A component that did its job returns `ok` or `empty`, even when what it found stops the run. What it found goes in `continue` and in a field that the contract names, such as `unsupported`, `alarm` or `reasons`. For example, a number check that finds an invented number returns `ok` with `continue` set to false. A gate or a check returns `continue`, and a fixed step does not need it. A gate that judges another step's read reports the status of that read. A component that could not do its job never returns `ok` or `empty`.
4. If a component changes anything, a second run with the same input must change nothing more. The contract names the key that makes the second run safe.
5. A component asks for the fewest permissions that it needs, and the contract lists them. An agent step gets read-only tools.
6. Tests run against the StackOverflow2013 database or against test data in the component folder.
7. T-SQL follows the style guide in `CLAUDE.md`.

## Public safety

The repository is public and is the student download. Every file and every commit message must be safe for anyone to read.

Never commit any of these things from a client or from any other real system:

- Host, server or instance names, IP addresses, URLs and tenant IDs.
- Database, schema, table, procedure, job, login and application names.
- Query text, query plans and code.
- Timings, row counts and other numbers measured there.
- Names of people, ticket numbers and the name of the client.
- Credentials of any kind.

To contribute a lesson from the field, rebuild it. Write the component against StackOverflow2013 or against the system views, with test values. If you cannot make the lesson general, do not commit it.

Keep a deny list of the names from your client in a file outside the repository, one name on each line. Never commit the deny list. Before each commit, stage your changes and run this check from the root of the repository:

```
python tools/deny_check.py <path to your deny list> <path to your commit message or pull request body file>
```

The check reads the staged changes and each file that you name after the deny list. If it prints `Clean`, the commit is clean. If it prints a hit, remove that text before you commit. The output gives the place, the line and the number of the deny list entry, never the name itself.

The check needs Git 2.28 or later. An older Git makes it stop with exit code 2 on every run, which is loud, so it never reads as clean. Run `git --version` to see which one you have.

Do not use `grep` for this check. If PowerShell or Notepad saves the deny list as UTF-16, `grep` prints nothing, and a leak reads as clean. The check reads a UTF-16 deny list right in every case only when it has a BOM, which Notepad and PowerShell write. Without one, a list of names with no Latin-1 character and no line break can read as garbage, and then a name is not found.

Never run lab code on the server of a client. Test on your own test instance. If you have no test instance, write that in the pull request, and the reviewer runs the test.

## Reviews

### Pull request reviews

Three contributors build the lab: `field-1`, `field-2` and `erik-session`. Nobody owns an area. The owner gives each field contributor a brief. One field contributor who did not write a pull request reviews it. A pull request of a kind that "Branches and pull requests" lists gets a second reviewer as well.

Pull requests from forks are accepted, and they are untrusted: the author is not one of the three contributors, can push to the branch at any time, and writes the pull request body and every file in it. A review names the head that it read in its `Head reviewed:` line, and it counts for that head only. The merge is pinned to that head (see "Branches and pull requests"), so a push after the review never merges on that review.

Read the diff and run the test of the component. Then post one review:

```
gh pr review <number> -R erikdarlingdata/agent-workflows-lab --comment --body-file <file>
```

GitHub does not let an account approve its own pull request, so every review is a comment review, and each review carries a signature.

Start the review with one of these verdict lines: `Verdict: merge`, `Verdict: fix first`, or `Verdict: do not merge`. Give `Verdict: fix first` when the review finds a Blocker or a High. Give `Verdict: do not merge` only when the approach is wrong. Otherwise give `Verdict: merge`, and list each Medium for the author to fix in the pull request or in an issue, and each Low for the pull request only; a Low is not filed as an issue and does not hold the merge. A later review of a new head reads only the new commits and the earlier findings. There too, only a Blocker or a High holds the merge. On the second line, sign the review with your contributor name, for example `Reviewer: field-1`. On a line of its own (the third line by habit, and the filter below accepts it on any line), name the commit that you reviewed, in full: `Head reviewed: <the 40 characters of the head commit>`. Get it with `gh pr view <number> -R erikdarlingdata/agent-workflows-lab --json headRefOid --jq .headRefOid`. Then list the findings. For each finding, give the file, the line, the problem and the fix.

A review counts only when all of these are true:

- Its author has write access to the repository. A review from any other account is read as no review.
- Its `Head reviewed:` line names the current head commit of the pull request. A review of an older head, and a review with no such line, is read as no review. When the author pushes again, the pull request needs a new review.
- Its `Reviewer:` line names a field contributor (`field-1` or `field-2`) who did not write the pull request, or `erik-session` as the second reviewer of a pull request that a field contributor wrote. Every contributor posts from the same account, so the account check above cannot tell a reviewer from the writer of the pull request.

To see the reviews that count for a pull request, run this command. It lists each review that counts, with its verdict line:

```
gh pr view <number> -R erikdarlingdata/agent-workflows-lab --json headRefOid,reviews --jq '.headRefOid as $head | [.reviews[] | select(.author.login | IN("erikdarlingdata")) | select(.body | split("\n") | map(rtrimstr("\r")) | any(. == "Head reviewed: " + $head)) | {author: .author.login, reviewer: ([.body | split("\n")[] | rtrimstr("\r") | select(startswith("Reviewer: "))][0]), submitted: .submittedAt, verdict: (.body | split("\n")[0] | rtrimstr("\r"))}]'
```

The list in `IN(...)` holds the logins that have write access. Today that is `erikdarlingdata`, the owner of the repository (`gh api repos/erikdarlingdata/agent-workflows-lab --jq .owner.login` prints it). List the other logins that have write access with `gh api repos/erikdarlingdata/agent-workflows-lab/collaborators --jq '.[] | select(.permissions.push) | .login'`, and add each one to the list. An empty result means that the pull request has no review that counts.

Check these things in this order:

1. Public safety, from the list above.
2. The component names no engine and no model.
3. The status words are correct. The status says whether the step could check, and `continue` with a named field says what it found. A step that fails to check never says `ok` or `empty`.
4. A second run changes nothing more.
5. The permissions are the fewest that the component needs.
6. The test fails on the defect that it names.
7. The T-SQL follows the style guide.

### Field reviews

If you know a way that the design of the lab breaks in practice, open an issue with the label `field-review`. Describe the failure in general terms: what the workflow did, what the right result was, and how often you saw it. Use no details from the client.

## Branches and pull requests

- Make a branch from `main`. Name it `component/<name>` for a component, `engine/<name>` for engine wiring, or `docs/<slug>` for a document.
- Put one component in each pull request.
- Open the pull request as a draft. Add the label `component` and the label of your contributor name (`field-1`, `field-2` or `erik-session`).
- Mark the pull request ready when the test passes and the deny list check is clean.
- Write no attribution trailer in a commit message, a pull request body, a review, an issue or a comment: no `Co-Authored-By` line, no session link and no "Generated with" line. Start each pull request body, issue and comment with a `Contributor:` line that names the author instead (a review starts with its verdict line and is signed by its `Reviewer:` line). GitHub's default squash message copies the trailers of the branch's commits, so whoever merges writes the squash message without them.
- Never push to `main` and never force-push. A pull request merges only when all of these are true:
  - Its own CI is green: the `ci-ok` check. A draft pull request reports `ci-draft`, which does not count.
  - When the `timed-imports` check ran for the pull request, it is green too: it runs only for a pull request that changes a Python file, the requirements file the repeat installs, or either of its two workflows, and `ci-ok` does not include it.
  - It has a review that counts (see "Pull request reviews").
  - It has a second reviewer as well when it does one of these things (for a pull request that a field contributor wrote, the second reviewer is `erik-session`, because only one other field contributor can review it):
    - It changes code that handles a secret, a token or a key.
    - It writes to the ledger or to SQL Server.
    - It changes what a report says is true.
  - The latest verdict of each reviewer is `Verdict: merge`, in a review whose `Head reviewed:` line names the current head.

  The owner, erik-session, or a field contributor whom the owner has asked to merge it may merge it. Merge with the reviewed head pinned. Pass the commit that the counting reviews name in their `Head reviewed:` line:

  ```
  gh pr merge <number> -R erikdarlingdata/agent-workflows-lab --squash --match-head-commit <reviewed commit>
  ```

  `--squash` is the merge method, because this repository merges by squash and `gh` stops with an error in a shell with no terminal when no method is given.

  The check of the head above is a read made before the merge, and an author who pushes between that read and the merge would otherwise get the new commit merged on a review of the old one. With the head pinned, `gh` refuses the merge when the head is no longer that commit, and the pull request needs a new review.
- Never print, log or commit the GitHub token.
- If you cannot push to GitHub, make a patch with `git format-patch origin/main --stdout > <name>.patch` and give the patch to Erik.
