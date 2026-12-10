Review pull request <repo> #<pr> at head <head_sha first 12 characters>.

The repository at that head is unpacked at <tree> (a plain folder, no git history).
The PR's whole change is in <diff> (git diff from its base to this head). Its commit list is in <commits>.

Rules for this review:
- Use only those three paths. Read nothing else on this machine. Use no network: no gh, curl or git fetch.
- Read the diff in slices with `sed -n` or `grep -n`. Read code under <tree> by offset/limit. Never read a whole large file.
- Run no builds and no tests.
- Never paste full test output. Grep for `[FAIL]|Total:`.
- Cap command output: pipe through `head`, `tail -n` or `grep`.
- If the context wall warns you, stop and write your report.
- Never end your turn to wait for a background notification.
- Budget: write your final report by 15 minutes or 80 tool calls, whichever comes first.

Before the findings, write a short Changes list (what each change does). Then the findings.
Your final message is the report, 400 words or fewer. Put each finding on its own line in this form:
- [blocker|should-fix|nit] path/file:line: trigger and effect, and how likely.
List Speculative items under their own heading. If you find nothing, say "No findings."
