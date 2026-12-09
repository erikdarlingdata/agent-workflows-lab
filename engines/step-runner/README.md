# step-runner

A small HTTP server on the host that runs the components of the lab when a workflow engine calls it. It holds no logic of any step.

## Why it exists

- The n8n container has no Python, and the components are Python. The runner runs them on the host and gives n8n the JSON back.
- No API key may go into n8n. The agent step runs the Claude Code CLI (`claude -p`) of the host, which is already signed in. n8n never sees the Anthropic API key or the sign-in of the CLI. The credential store of n8n does hold the Lite token, the key of this runner and the webhook key, so a backup of the n8n volume holds secrets and is kept as one.
- The container reaches the host as `host.docker.internal`, and the runner listens on `127.0.0.1` only, so nothing else on the network can call it.
- A web page in the browser of the student can also reach `127.0.0.1`, and a plain-text POST from a page needs no permission. So the runner refuses every request that has an `Origin` header (n8n, curl and wget send none, and a browser always sends one), and every request whose `Host` header is not `127.0.0.1`, `localhost` or `host.docker.internal` with the port of the runner. The last check stops a page that points its own name at `127.0.0.1`.
- Those two checks stop browsers, not other programs. Every container on the same Docker Desktop reaches the runner the way n8n does, and on a shared jump host every signed-in user shares `127.0.0.1`. So every request must also carry a key, in the header `X-Step-Runner-Key`. A missing or wrong key gets `401` and nothing runs. The key is a random value that the runner makes on its first start. It is in a file that only the user who runs the runner can read, outside the repository (see "The key" below).

## Start it

Run it from the root of the repository, because the commands in `steps.json` are paths from there. The commands of this README say `python3`, which is what Linux and macOS call Python. On Windows write `python` where they say `python3`:

```
python3 engines/step-runner/step_runner.py
```

The model CLI of the agent step gets the whole environment of the runner (`agents/claude_cli.py`, where it builds `env`), so every variable in the shell that starts the runner reaches the model's process. Start the runner with a short environment: `HOME`, `PATH` and the names the CLI needs. The runner sets `STEP_RUNNER_CONFIG` for every step from the config file that it read, and takes the variable out of the environment of a step when it read none (it runs on its defaults), so the shell passes no value for it. On Linux, for example:

```
env -i HOME="$HOME" PATH="$PATH" python3 engines/step-runner/step_runner.py
```

The port is 5199, from `port` in `config.json`. `--port <n>` changes it, `--config <file>` reads another config file, and the runner stops at start with one line and a non-zero exit when that path is not a file (the line quotes the path and gives its full form when that differs, and it adds a hint when the path holds a `~` or a `%`, which the Windows Command Prompt or PowerShell can pass on as text, so give the whole path), where only a missing default `config.json` means the defaults. A config file that cannot be read, or that holds bad JSON or a bad value, stops the runner the same way with the path and the error class, and never a value from the file. A step started with `STEP_RUNNER_CONFIG` naming a file that is not there stops with one line too, except `lite_to_gate` and `build_findings`: they go on with Lite's text hidden, and the message that says the token could not be read names the missing file. `--steps <file>` reads another steps file and `--key-file <file>` reads another key file. The `Host` check uses the port that the runner listens on.

Stop it with Ctrl+C, or with SIGTERM or SIGINT (Ctrl+Break on Windows). The runner then kills every step that is running, and the processes each step started, before it exits. A step left running would be started a second time by the next runner, because the count of runs at once is only in memory. A runner that is killed hard, such as with `kill -9` or from the Task Manager, cannot do this and leaves its steps. A second runner on the same port cannot start while the first one lives.

The PATH of the runner must hold `openssl` when its steps hold `fix-test` or `approval-check-resume`, because both check the signature of the approval token with it (#411). The runner checks this before it binds the port. With no `openssl` it writes one line to stderr that names the command and the two steps, and exits with code 1. On Windows, Git ships one in its `mingw64\bin` folder (for example `C:\Program Files\Git\mingw64\bin`), so put that folder on the PATH of the shell that starts the runner. A steps file with neither step starts with no `openssl`.

### The key

On the first start the runner makes a random key and writes it to `.step-runner/key` in the home folder of the user that runs it (`~/.step-runner/key`, `%USERPROFILE%\.step-runner\key` on Windows). The file is outside the repository, so it is never committed. On Linux and macOS its mode is `600`. On Windows the runner removes the inherited permissions and keeps only the current user. The next starts read the same file. To change the key, stop the runner, delete the file and start it again. The runner never prints the key.

Every request sends the key in the header `X-Step-Runner-Key`, and the runner compares it in constant time. A key that stands in a command line can be read by another user of the same computer while the command runs, so no command here holds it. Check that the container reaches the runner:

```
docker exec n8n-lab wget -O- http://host.docker.internal:5199/health
```

The command sends no key, so the answer you want is a `401` (wget prints the status line of the refusal): the runner checks the Origin and the Host of a call first, and then refuses a call with no key or a wrong key with `401`, so a `401` shows that the container reaches the runner. A message that wget cannot connect means that it does not. The `401` holds no step names. The runner prints its steps in one line when it starts: the names in `steps.json`, the three components and the six `morning-check-*` steps that `engines/morning-check/README.md` describes.

n8n sends the key from a Header Auth credential: a credential of type Header Auth that is named `Step runner key`, with the header name `X-Step-Runner-Key` and the key as the value, chosen as the authentication of the HTTP Request step. The credential stays in the n8n store, never in a workflow export. Every HTTP Request step of `engines/n8n/workflows/morning-check.json` uses it, and the export holds only the credential name and a placeholder id. `engines/n8n/README.md` says how to create it.

### Callers with no key

A caller with no key (or a wrong one) must not hold the runner (#475). The refusal comes from the head of the request: the runner
checks `Origin`, `Host` and the key before it reads the body.

**The rule.** A caller that has not shown the key never has more than 65536 bytes of its body read, in at most 5 seconds
(`DISCARD_BYTES`, `DISCARD_SECONDS`), on any refusal that comes before the key (`400` for the `Host`, `401`, `403`), and its
connection is not held past that. A body that is over `max_body_bytes`, or whose length cannot be read, is not read at all.
The rest of a body that was sent is left, so a refused caller that sent a lot more may see its connection reset instead of the
refusal. A caller that has shown the key keeps the drain of the `413` (below) and the full read of a body under
`max_body_bytes` before any other refusal. The `413` is for a caller with the key only, because the key is checked first: a caller with no key whose body is over
the cap gets the refusal of its own, and the cap is not told to it.

The head of a request is read whole before any of this, by the standard library: up to 100 header lines of 64 KiB each. So a
caller with no key can have about 6.4 MB of head held by one connection until the read timeout or the limits below close it,
and the cap of 32 connections is what bounds that, not the 64 KiB.

- Every read of the socket waits at most 30 seconds. The run time of a step is not a read, so a long run is not cut by it.
- At most 32 connections are open before their request has shown the key. When one more arrives, the oldest of them is
  closed, so a caller with the key, whose head arrives at once, is not the one left waiting. A connection that has not shown the
  key after 10 seconds is closed when the next connection arrives, so a head sent one byte at a time does not keep its place.
- The request line of a request is written to the console of the runner with its control characters as `\xNN` and each backslash
  doubled, so a caller cannot write escape sequences into it, make one line look like two, or send a backslash and `x1b` that
  reads as an escape.

## Call it from n8n

Add an HTTP Request step with these settings:

| Setting | Value |
|---|---|
| Method | `POST` |
| URL | `http://host.docker.internal:5199/steps/<name>`, such as `.../steps/collection-health-gate` |
| Body | JSON: the input of the step, exactly as the README of the component gives it |
| Timeout | Longer than `timeout_seconds` of the step in `steps.json`, such as 420000 ms for `investigation-step` |
| Authentication | Header Auth, with the header `X-Step-Runner-Key` and the key of the runner (see "The key") |
| One item at a time | Put a **Loop Over Items** step (batch size 1) in front of the HTTP Request step. Do not rely on the Batching option of the HTTP Request step: in n8n 2.50.7 the step starts the requests for all its items at once, and the runner answers `429` to every run of a step that is over its cap. |

The runner starts the command of the step with the body on standard input, and answers:

```json
{"status": "ok", "continue": true, "exit_code": 0, "output": {"...": "the JSON that the step wrote"}, "stderr_tail": ""}
```

- `status` and `continue` are on the top level of every answer, so a workflow with no step contract of its own reads them in one place. They are copied from `output` when `output` is an object whose `status` is one of the six words of CONTRIBUTING.md and whose `continue` is `true` or `false`. A gate exits `1` when it stops the workflow, and the answer is still `200` with `status` `ok` and `continue` `false`.
- Every other case gives `status` `error`, `continue` `false` and an `error` text with the reason: the step crashed or wrote no JSON, the output is not an object, it has no status word or no boolean `continue`, the exit code is not `0` while `continue` is `true`, or `status` is `error` while `continue` is `true`.
- `exit_code` is the exit code of the step.
- `output` is the standard output of the step parsed as JSON, or `null` when it was not JSON. It is also `null` when the output is an object whose `continue` is `true` and either the exit code is not `0` or `status` is not one of the six words (#320). An engine with a step contract of its own, as the morning check has, reads `output.continue` and never sees the exit code or the status word, so with `null` both readings stop. The answer keeps `status` `error`, `continue` `false` and the `error` text with the reason. Every other answer keeps its output whole, including an output that says `continue` is `false` and a partial build at exit code `0` that says `error` with `continue` `true`: the top level stops, and the output keeps its findings.
- `stderr_tail` is the last 2000 characters of standard error.

These answers mean the step did not run to the end. Treat each one as a stop. Every body has `status` (a word of CONTRIBUTING.md), `continue` set to `false`, and an `error` text, so a step set to "Never Error" or "Continue On Fail" reads a stop the same way as every other stop:

| Answer | When | Body |
|---|---|---|
| `400` | The `Host` header is not `127.0.0.1`, `localhost` or `host.docker.internal` with the port of the runner, or `Content-Length` is not made of ASCII digits only (`1_1`, `+5` and `1 2` are refused, and spaces or tabs at either end are dropped, so `12 ` reads as 12) or is given twice. Nothing runs. | `{"status": "error", "continue": false, "error": "..."}` |
| `401` | The `X-Step-Runner-Key` header is missing or wrong. Nothing runs, and at most the first 65536 bytes of the body are read (see "Callers with no key"). | The same. |
| `403` | The request has an `Origin` header. Nothing runs. | The same. |
| `404` | The name is not in `steps.json`. Only listed names run, so a request cannot choose a path or a command. | The same. |
| `411` | A POST has no `Content-Length` header, or one that is empty or only blanks. The runner reads a body by its length only, so it never reads a missing length as an empty body. Nothing runs. | The same. |
| `413` | `Content-Length` is over `max_body_bytes` of `config.json` (6000000 by default), and the request carries the key. The answer is sent before the body is read, and nothing runs. | The same, with `error` `the body is over <max_body_bytes> bytes (max_body_bytes of the runner config)`. |
| `429` | The step is already running as many times as `max_concurrent_runs` allows. Nothing runs. Try again later. | The same, with `status` `unavailable`. |
| `501` | A POST has a `Transfer-Encoding` header of any value (a chunked body, for one). The body is not read and nothing runs. Send the body with a `Content-Length`. | The same. |
| `503` | A file of the step is missing, such as a component that is not merged yet, or the command did not start. Every `.py` argument is looked for from the root of the repository, except the value after `--checks`, which is looked for in the `--component` folder. | `{"status": "error", "continue": false, "exit_code": null, "output": null, "stderr_tail": "", "error": "..."}` |
| `504` | The step ran past `timeout_seconds`. The runner killed the process and its child processes, and waited at most 10 more seconds for the output pipes to close. A process that left the tree and kept a pipe can no longer hold the answer. | The same, with the `error` text and the end of standard error. |

After a `413` the runner shuts its side of the connection, then reads and drops what the sender still sends until it closes, at most 100000000 bytes (`DRAIN_MAX_BYTES`) within 10 seconds (`DRAIN_SECONDS`), because Windows answers a connection closed with data unread with a reset, which can take the answer from the caller. The drain holds only that request's own thread, not a run slot, so other requests are answered meanwhile. Only a caller with the key reaches it, and the connection of that caller is not in the count of connections with no key, so the age and the cap of "Callers with no key" do not shut it.

`max_concurrent_runs` (1 by default, in `config.json`) is the most runs of one step at once. Each step has its own count, so a long investigation does not hold up the gate. A run over the count is refused with `429`, not queued.

Another way to call it, from the host. `curl -H @<file>` takes the lines of the file as headers, so the key stays out of the command. Make the header file from the key file (the runner makes `~/.step-runner/key` on its first start). On Linux and macOS, `os.open` makes the file for its owner alone (mode 600):

```
python3 -c "import os; d = os.path.expanduser('~/.step-runner'); fd = os.open(d + '/key-header', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, ('X-Step-Runner-Key: ' + open(d + '/key').read().strip() + chr(10)).encode()); os.close(fd)"
curl -X POST -H @$HOME/.step-runner/key-header --data @input.json http://127.0.0.1:5199/steps/collection-health-gate
```

On Windows, the mode of `os.open` does not limit who reads the file, so take every other user off it after the Python command (in a Command Prompt, where `%USERNAME%` is you), and give curl the path of the file:

```
icacls "%USERPROFILE%\.step-runner\key-header" /inheritance:r /grant:r "%USERNAME%:(F)"
curl -X POST -H @%USERPROFILE%\.step-runner\key-header --data @input.json http://127.0.0.1:5199/steps/collection-health-gate
```

After you change the key, run the Python command again: it replaces the header file.

## steps.json

Each entry has a `name`, a `command` as a list, and `timeout_seconds`. A command that starts with `python` runs with the Python that started the runner. Commands run in the folder where the runner started. Every step process gets `STEP_RUNNER_TIMEOUT_SECONDS`, the `timeout_seconds` of its entry, so a step can refuse a limit of its own that does not fit inside it. It also gets `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8` in its environment, so a Python step reads the body and writes its output as UTF-8 on Windows too. Without them it uses the ANSI code page, which garbles a value such as `Zürich` and fails on a character such as `→`. The runner writes the body as UTF-8 and decodes the output as UTF-8.

`steps-no-server.json` is `steps.json` for a computer with no SQL Server. `morning-check-run-ledger` and `fix-test` are on `engines/langgraph/tests/stub_step.py`. `morning-check-write-report-with-ledger` runs `engines/morning-check/write_report.py`, which writes the same report without the ledger. It is for the first run of an engine. See "First run" in `engines/langgraph/README.md`.

The runner passes its whole environment to every step, with no allow list of variables, and the step passes it on to the CLI. Take care with `ANTHROPIC_API_KEY`: when it is set in the environment of the runner, the CLI uses it in place of the signed-in login and bills that API account. Unset it before you start the runner if the run is meant to use the login.

`approval-check-resume` runs the `check-resume` command of `components/approval-gate`: an engine with no signed resume of its own calls it before it ends an approval wait, and ends the wait only when the output's `resume` is true (see that component's README, "Before the wait ends"). Its input is the Authorization header, the build step's `requests` for the wait and `body`, the body of the call that would resume the wait (the raw text, a parsed object or null, see the approval-gate README, "Before the wait ends"). It reads the approver's public key and its owner (`approver_key_owner`) from the fix test's settings file in the home folder of the account that started the runner, `~/.step-runner/fix-test.json`, the same file as the `fix-test` entry. Its limit of 45 seconds covers the 30 seconds of the one openssl call.

## The agent step

The calls of `agents/claude_cli.py` to Lite carry the Lite token, so the step's own calls (the tool list) go direct to the address in `lite_mcp_url`, never to a proxy, whatever `http_proxy` or the system settings say, and with no check of the host: the lab runs on one computer. The `claude` CLI makes the agent's Lite calls and gets the runner's environment, so the step adds the host of `lite_mcp_url` to `NO_PROXY` and `no_proxy` in the CLI's environment, after any value already there (an IPv6 host goes in with and without its brackets, and a value of just `*`, which already skips the proxy for every host, stays as it is). Those calls go direct, and the CLI's calls to the model API still use the proxy.

`investigation-step` runs `agents/claude_cli.py`, which reads the files of `components/investigation-step/` and runs `claude -p` in an empty temporary folder. It writes component-style JSON: `status` (`ok`, `unavailable`, `not_collected`, `precondition` or `error`), `continue`, `result` (the agent's answer, which matches `schema.json`), `cost_usd`, `duration_ms`, `num_turns`, `model`, `tool_data`, `tool_data_truncated` and `messages`.

- `continue` is `true` when the agent wrote up the finding, including a write-up that says "could not check". Then `status` is the word of the part that was not read (`unavailable`, `not_collected` or `precondition`), never `ok`, and the runner passes it on as the agent gave it.
- `status` `error` always has `continue` `false` and no write-up: `error` means there is no write-up. A write-up that lists a part that could not be checked, including a part whose tool answered `error` or that was not called, has the status `unavailable`, `not_collected` or `precondition`, and it keeps the write-up and `continue` `true`.
- These give `status` `error` and `continue` `false`: a stop at the cost limit or the time limit, more tool calls than `max_tool_calls`, CLI output that has no result or is not an object, an answer that does not pass the component's `validate` (which includes an `ok` answer that lists a part it could not check), and an answer that does not pass `check_echo` (a `finding_id`, `server`, `window_start` or `window_end` that is not the one of the input).
- Before anything else the runner calls the component's `check_all()` on the files and `check_input(doc)` on the input. A problem gives `precondition`, `continue` `false`, and the CLI does not start. So a tool added to `tools.json` that is not read-only, a missing value in `limits.json`, or a `max_cost_usd` above 2.0 stops the run.
- A tool of `tools.json` that Lite does not have gives `precondition` that names the tool, before the model call. Dropping it would let a part that was never read come back as "checked, nothing found".
- `max_tool_calls` is not a flag of the CLI (`claude --help` of 2.1.337 has none for turns or tool calls). The runner counts the `tool_use` events of the stream, including calls that were denied, and gives `error` with the count when there are more than the limit. For a step with tools the call of the CLI's own answer tool, `StructuredOutput`, is not counted, so a run of `max_tool_calls` calls and its answer is within the limit (#480). A step with no tools has the answer call as its only call, and counts it. The check comes after the run, so the cost of the extra calls is already spent. The cost limit and the time limit are what stop a run in progress.
- `claude_cli.py` returns `precondition` when `max_minutes` times 60, plus 30 seconds, is more than the time limit that the runner gives the step (`STEP_RUNNER_TIMEOUT_SECONDS`). The CLI runs in a process group of its own, which the kill at the limit of the runner does not reach, so it has to end first. With 400 seconds in `steps.json`, `max_minutes` can be 6 at most.
- A crash is caught in `main()` and written as `error` with `continue` `false`, with the class name of the exception and nothing else, so no token or header reaches the answer.
- `tool_data` is what Lite returned to the agent, so the number check can look for the numbers of the write-up in Lite's own answers and not in the agent's quotes. It has one entry for each completed call of a tool in `tools.json`, in the order the results came back: `tool` (the bare name), `input`, `result` (the parsed JSON when the result text is JSON, else the text, and the fixed text `a value nested too deeply to keep` when the content of the result block is an object nested deeper than 100 levels) and `is_error`. Calls of any other tool, and the structured-output call of the CLI, are left out.
- `tool_data` is capped at `max_tool_data_bytes` of the config (400000 by default). An entry goes in whole or not at all, and after the first entry that does not fit no later entry goes in, so a gap never hides between two entries. When that happens `tool_data_truncated` is `true`, an `ok` status becomes `unavailable` (a worse word of the agent, such as `precondition`, stays) and `continue` stays `true`: the write-up exists, but a number check against the cut data cannot be trusted, so the workflow must not read its answer as proof.
- Arrays and objects are counted to 100 levels in every value that the JSON parser hands over, on every Python that reads the value. An input nested deeper gives `precondition` with the reason "the input is nested too deeply: at most 100 levels of arrays and objects are read", and the CLI does not start. A result of the agent nested deeper gives `error`, with the same reason whether the nest comes as `structured_output` or as the text of the result, as long as the parser reads the line that holds it. An answer of Lite nested deeper than 100 levels is refused by `call_lite_tool` with a `RuntimeError`, so a step that reads Lite, such as `read_collection_log`, gives `error` with JSON on stdout. In `tool_data`, a tool result deeper than 100 levels stays text, and a call whose input is deeper is not data. The 100-level rule applies to what the JSON parser hands over. An event line nested deeper than the parser of that Python reads is not read at all: a line of a tool result then gives no entry, and the result line of the CLI then gives `error` with "the CLI wrote no result". That depth is about 9990 levels on Python 3.12.3 on Linux. On 3.9.6 the parser stopped at 995 levels, and on 3.14.6 it read 116213 levels. By reading, it is about 990 on 3.10 and 3.11. Other versions and platforms can differ. Such a line is skipped, and the step does not crash.
- When `call_lite_tool` raises for a call that Lite refused, or for an answer that is not a JSON object, the message holds Lite's own text: the error, cut to 200 characters, or the text block, cut to 120. An error that is an object gives its own strings, never its repr: the code when it is an integer, not a boolean, whose absolute value is below 2**63, and the message when it is text, joined by a space, as `refusal_text` in Windmill's `lite_call.py` does. An error object with neither gives `the error has no code or message`, and an error that is text is that text. In that text the token is first replaced by `[hidden]` in any letter case, when it is not empty. The token is also found, and the span from its first character to its last is hidden as it was written, when a run of format characters (Unicode category Cf: a raw U+200B, U+200D, U+FEFF or U+2060, the escapes of those as `shown` writes them or as JSON writes them, such as `\u200b`, `\U0000200b`, `\U000e0001` and `\udb40\udc01`, or their `%XX` UTF-8 bytes, such as `%E2%80%8B`, in either letter case of the hex) stands between any two of its characters, and when each character is written as itself, as `\u0074`, as `\U00000074` or as its `%XX` UTF-8 bytes, in either letter case of the character (#620). The `u` of an escape is read in its own letter case only: `\u` has 4 hex digits and `\U` has 8, so `\u000e0001` and `\U0066` are not escapes. The text next to the token is never changed. A token that is hex digits is found as the plain token at the last digit of an escape that the text holds (`cd` in `\u0b1cd`), or inside an escape of a format character (`1x` in `\U000e0001x`), but its split forms are not looked for from a place inside the written form of a format character, so that a run of escapes is read once. Not found, so left as written: a split token whose first characters stand inside such a form (`\U000e00`, then `01a2`, a raw zero width space and `b3c4d5` read as the escape `\U000e0001`, `a2`, a space and `b3c4d5`, so the token `01a2b3c4d5` is not in them, and the same for `\u` and `%XX` forms), a text that mixes the ways of writing the characters (`\u0066` and `%31` in one echo), a part of the token, base64 and hex bytes, HTML entities (`&#107;`), full-width letters, `%XX` written twice (`%252B`), an escape that JSON wrote twice (`\\u200b`), `\xad` as `repr` writes U+00AD and `\x54` for a character, a character that splits the token and is not in category Cf (U+034F, U+FE0F, U+3164, U+00A0, U+2800, U+0000, U+E000 and U+0378, raw or as an escape), and these split or escaped forms of a token that holds white space or a hidden character. Each of them needs a list or a decoder of its own, and only category Cf is read from the Unicode data of the running Python. Then each character of the Unicode categories Cc, Cf, Cs, Co, Cn, Zl and Zp is written as an escape (`\u000a` for a line feed, `\u202e`, and `\U000e0001` above U+FFFF), and the cut counts the characters after the escapes, with an escape that would pass it left out whole (#378). That holds for an escape that Lite's text already held too, as `cut_whole_escapes` in `mc_common.py` cuts. `lite_text` does it, a copy of `shown` in `engines/morning-check/mc_common.py` with the same rule, because the runner imports nothing from `engines/morning-check`. A test compares the two on every code point. An `HTTPError` of the call is raised as it is, and its reason phrase is Lite's text as Lite sent it: `read_collection_log` hides the token over its whole text and then writes its escapes.
- The token is replaced by `<token>` in everything the step writes, `tool_data` included. It is found in any letter case and in the split and escaped forms above, with the same search (`token_finder`) that hides it as `[hidden]` in a refused call (#639, #620). Two keys of one object can be the same once the token in each is replaced. They become one key, with `<token>` where the token was, and it keeps the value of the later key. A key that is the text `<token>` in Lite's own answer merges in the same way.
- The cost limit `max_cost_usd` goes to `--max-budget-usd`, and the CLI checks it between turns, not during one. A run can end a little above it.
- At the time limit `claude_cli.py` kills the CLI and every process it started. On Windows the CLI can start behind the `claude.cmd` wrapper, so it uses `taskkill /T /F`. Elsewhere it kills the process group. On Linux and macOS a stop of the runner sends SIGTERM to each step's group first and waits up to 5 seconds in all, then sends SIGKILL. `claude_cli.py` catches the SIGTERM and kills the CLI's tree, because the CLI is in a session of its own that the runner's kill does not reach (#492).
- The token command, each page of the tool list and the CLI share one time: the limit the runner gives the step, less 30 seconds for the kill. Each gets only what is left. The list stops at 20 pages and at a cursor Lite gave before. When no time is left before the CLI starts, the step answers `unavailable` and says so, not a timeout of the runner. A run by hand, with no `STEP_RUNNER_TIMEOUT_SECONDS`, has no shared time (#492). The runner's own calls to Lite (the list of tools and `call_lite_tool`) follow no redirect, so the token they send goes only to the address in `lite_mcp_url`. The CLI's own MCP client also sends the token to Lite, and this change does not cover how it handles a redirect. The runner reads at most `MAX_ANSWER_BYTES` (4 MiB, far above the largest page in `engines/lite-replay/nights`) of one answer of Lite, in the list of tools and in `call_lite_tool`. An answer over it is a `RuntimeError` and nothing of it is kept, so a step that reads it says `error` and never works from part of an answer. `call_lite_tool` takes the deadline of the step as `deadline`, and `read_collection_log` gives it the limit of `STEP_RUNNER_TIMEOUT_SECONDS` less the 30 seconds for the kill, so a slow Lite ends that step with a read error before the runner kills it.
- The CLI runs in an empty temporary folder, which is removed after the run.
- Lite not answering gives `unavailable` and no model call is made.

### A step with no tools

`query-variants` runs the same `agents/claude_cli.py` with `--component components/query-variants --checks check_variants.py`. Its `tools.json` has an empty list, so the runner treats it as a step with no tools:

- The CLI gets `--tools ""` (no built-in tool), `--strict-mcp-config` with an MCP config that holds no server, and neither `--allowedTools` nor `--disallowedTools`. An empty list after `--allowedTools` could be read by the CLI as its defaults, so the flag is left out. The only tool the model sees is the structured-output call of the CLI itself, which is why `max_tool_calls` of that component is 1.
- The token command is never run and Lite is never asked for its tools. The environment of the CLI gets no `LITE_MCP_TOKEN`, also when the runner's own environment has one: the runner drops it and adds the token only for a step that has tools. A call of any tool other than `StructuredOutput` gives `error`, `a step with no tools called <name>`.
- `--checks` names the check module of the component, `check_tools.py` unless set. The value must be a plain file name that ends in `.py`, in the component folder: a path, `..`, an absolute path or a name without `.py` gives `precondition`. The module must have `check_all()` and `check_input()`, and `validate()` or `SCHEMA_CHECK_LATER = True`. It may have `check_echo()`. A module with the flag and no `validate()` leaves the schema check to a later step, so the agent's JSON passes as it is with `status` `ok` and `continue` `true`, and the component's own check turns a mismatch into a reason. A module with neither gives `precondition`, so a module that loses `validate()` by mistake does not turn the schema check off. A module may have `TASK_INTRO`, the text in front of the input in the task.
- `max_turns` in `limits.json`, when it is there, goes to `--max-turns`. A run that needs more ends with `error`, and the message holds the reason the CLI lists in `errors`: `the agent run failed: error_max_turns: Reached maximum number of turns (8)`. When the result event of a failed run says why, the message ends with that reason: `the agent run failed: error_during_execution: <text>`. The reason is the `result` text of the event. When that gives nothing, it is the strings of its `errors` list, each cleaned the same way as the text below before it is joined with `; `, and any other item of the list is left out, as is an item that is blank after that. When the items joined as they came hold the token, the reason is taken from that join instead, so that a token with white space next to the `; ` is taken out whole. A run that the CLI marks `is_error` is a failed run also when its subtype is `success`, with or without a valid answer. The text has the token taken out first, every character that is not printable (line breaks, U+2028, U+2029 and format characters such as U+202E too) replaced by a space, and the white space at both ends taken off. The cut then leaves the whole message at most 300 characters, with the white space at the end of the cut text taken off again, so the text in front of the reason counts and the report, which cuts each line at 300, shows all of the message. A text that is empty, all white space after that, or not a string leaves the message as `the agent run failed: <subtype>`. A stop at the cost limit keeps its own message.
- The second entry, `query-variants-check`, runs `components/query-variants/check_variants.py`, which reads `{"input": ..., "output": ...}` on stdin: the input of the step and what the step wrote.

### Config

`config.json` holds the settings of the runner. The component names no model.

| Key | Default | Meaning |
|---|---|---|
| `port` | `5199` | The port of the runner on `127.0.0.1`. `--port` overrides it. |
| `max_concurrent_runs` | `1` | The most runs of one step at once. A run over it gets `429`. |
| `max_body_bytes` | `6000000` | The most that a request body may hold, in bytes. A request over it gets `413`. It must be a whole number from 1 to 100000000, and the runner refuses to start with any other value, with a message that names the setting and the bound. The default is over four times the build call of the morning check for five servers with four collectors each (about 1.45 million bytes, a run a minute over 12 hours, each run cut to the three fields the steps read). Raise it for a bigger fleet. |
| `model` | `sonnet` | The model given to `--model`. |
| `lite_mcp_url` | `http://127.0.0.1:5151/` | The MCP address of Lite, on the host, not through the relay of the container. |
| `mcp_server_name` | `lite` | The name of the server in the MCP config. It sets the tool names, `mcp__<name>__<tool>`. |
| `lite_token_command` | `null` | The command, as a list, that prints the Lite token. `null` means `PerformanceMonitorLite/current/PerformanceMonitorLite.exe --print-mcp-token` under the local application data folder of the user that runs the runner. The command must print one line of printable ASCII with no space, quote (`"`), apostrophe (`'`) or backslash, of 1,024 characters at most (#547), because repr or JSON can write each of those three as an escape, where a search for the token finds nothing. Any other output, such as a banner or a warning next to the token, a byte that is not ASCII, or a token of more than 1,024 characters, ends the step as `unavailable` with the fixed message `the Lite token command printed a token that is not one line of printable ASCII with no space, quote, apostrophe or backslash` (#474). |
| `claude_command` | `null` | The CLI as a list. `null` finds `claude` on the PATH. |
| `max_tool_data_bytes` | `400000` | The most that `tool_data` may hold, in bytes of JSON. Over it, `tool_data_truncated` is `true`. |

The token is read each time the step runs. It goes to the CLI only as the environment variable `LITE_MCP_TOKEN`, and the MCP config holds `Bearer ${LITE_MCP_TOKEN}`. It is never printed, logged, written to a file or put in the output.

### The flags of `claude -p`, and why

| Flag | Why |
|---|---|
| `-p --output-format stream-json --verbose` | One event for each line: every tool call and its result, then a final `result` event with the answer, the cost and the turn count. `stream-json` needs `--verbose`. The runner keeps the calls of the allowed Lite tools as `tool_data`, and counts the `tool_use` events for `max_tool_calls`. After the answer passes its checks, the runner compares the tools that the evidence cites with the calls of the run. A cited tool that has no call, that was called only for another server, or whose calls for the finding's server all failed, makes an `ok` write-up `unavailable`, with a message naming the tool, and the write-up is kept (#479). A call worked only when its result block has no `is_error` (which is how the CLI marks a call that the CLI denied or that did not answer) and its result text is a JSON object whose top-level `status` is missing or `ok` and that holds data, or whose `status` is `empty` (a read that found nothing). Data is a field other than `status`, `server`, `hours_back`, `error`, `message` and `detail` whose value is not null, an empty string, an empty list or an empty object. Every other result is a failed call, as the README of `investigation-step` lists them as "could not check": text that is not JSON, JSON that is not an object, an empty object, an object with only `server` and `hours_back`, an object with only `error`, `message` or `detail`, and an object with any other `status`, whether a word of Lite (`error`, `refused`, `invalid`, `unavailable`, `not_collected`, `precondition`) or an unknown one. Lite's answers are untrusted, so the prompt is not the only thing that holds the model to this. A call is for the finding's server when its `server_name` is that server or it gives none. A failed call for another server does not count against the tool, and a good call for another server does not make up for a failed call for this one or for no call for this one. A call worked only when its result block comes before the last call of the answer tool in the stream, so a call with no result block, or one made in the same message as the answer or after it, did not work: the answer could not have read it. A write-up that is worse than `ok` keeps its word, with the message beside it. |
| `--model <config>` | The model comes from the config. |
| `--json-schema <schema.json>` | The answer is structured, in the shape of the schema. The runner checks it again. |
| `--max-budget-usd <limits.json>` | The cost limit of the component. The CLI checks it between turns. |
| `--no-session-persistence` | Nothing is saved to disk. |
| `--permission-prompts none` | Nobody answers a prompt in a run with no person. Anything that would ask is denied. |
| `--tools ""` | No built-in tools: no files, no shell, no web. |
| `--strict-mcp-config --mcp-config <json>` | Lite is the only MCP server, and the CLI ignores every other one that the host has set up. |
| `--allowedTools mcp__lite__<tool>,...` | Exactly the tools in `tools.json`. |
| `--disallowedTools mcp__lite__<tool>,...` | Every other tool of Lite, from its list of tools, which the runner reads first. A tool name goes into this argument only when it is 1 to 64 ASCII letters, digits or underscores. Lite listing any other name ends the step as `unavailable`, before the command line is built, with the message `Lite listed a tool whose name is not 1 to 64 letters, digits or underscores, so no tool of Lite is used`, which does not repeat the name (#473). |
| `--system-prompt-file prompt.md` | The prompt of the component replaces the default one. The finding goes in on standard input. |
| `--setting-sources local` | The user settings and the user `CLAUDE.md` are not loaded, and with the empty working folder no `CLAUDE.md` is. `project` would load every `CLAUDE.md` from the working folder up, including the style guide at the root of the repository. |
| `--settings {"disableAllHooks": true}` | The hooks of the user do not run. |
| `--disable-slash-commands` | No skills or commands in the context. |

What the tests of the flags found, on the CLI version of the build day:

- `${LITE_MCP_TOKEN}` in a header of `--mcp-config` works. The CLI fills it in from its environment, and the config can be passed as a JSON string, so no temporary file is needed.
- `--safe-mode` turns off `--mcp-config` as well. The model then has no Lite tools, so the runner does not use it.
- Denying the other tools matters for the cost. With all 104 tools of Lite in the context, a run that only listed servers had about 61000 tokens of context and cost about $0.25. With the 103 other tools denied it had about 13000 and cost about $0.06. The settings, hooks and skills flags took the rest from about 20000 down to 13000 tokens.
- `--setting-sources project` did load the `CLAUDE.md` files. In the repository folder the same one-line question used about 13800 tokens of context, and in an empty folder with `local` about 4100. The help text of the flag only says "Comma-separated list of setting sources to load (user, project, local)", so the run was the test. `--bare` also skips `CLAUDE.md`, but it reads no signed-in login, only an API key, so the runner does not use it.
- The prompt goes in on standard input, because `--allowedTools`, `--tools` and `--mcp-config` take any number of values and would read a prompt placed after them as one of their values.

## Tests

```
python3 engines/step-runner/tests/test_step_runner.py
python3 engines/step-runner/tests/test_claude_cli.py
```

The first starts the server on a free port with a tiny fake step. It checks the `404`, the `401` for a missing or wrong key, the refusal of an `Origin` header and of a wrong `Host`, the `411` for a missing, empty or blank `Content-Length` (also on HTTP/1.0), the `501` for any `Transfer-Encoding`, the `400` for a length that is not ASCII digits or is given twice, the `413` from the header alone, the drain after that `413` (the answer and its end before any byte of the body is sent, the whole `413` and no reset for a sender that sends the whole body and reads late, in 50 calls with the drain held long and in 10 calls at the default drain time, a body of 16 MiB, larger than the socket buffers, sent whole and the `413` read, a sender that keeps its socket open closed after the drain time, the time bound of 10 seconds and the byte bound of 100000000 bytes, a body far past the byte bound not read whole, a valid request answered while refused senders are drained, and a sender that resets during the drain, which ends the drain with no traceback while the next request gets its `200`), the callers with no key (a connection that sends nothing, and one that stops in the head, closed by the read timeout, a body declared at 5 million bytes refused after the first 64 KiB, a slow sender refused when the 5 seconds are up, the connections over the cap of 32 closing the oldest, one of them mid-body, with no traceback on the console, while a caller with the key is answered and the count going back to 0, a caller with no key that closes right after its head leaving the count within a second, a connection older than 10 seconds closed when the next one arrives, the limits as a runner starts with them, a run longer than the read timeout that is not cut by it or by connections that arrive during it, the request line in the log with the control characters (DEL and the C1 edges too) and the backslash escaped, an over-cap body of a caller with no key that gets its own refusal within 2 seconds with the read time held at 30 and has no more read than the bound, a body of 1 MiB from a caller with the key that is read whole before the refusal of an unknown step with no reset, and the drain of a caller with the key that is not cut while other connections arrive), the same limit read from `max_body_bytes` of the settings and named in the `413` text, a body over the old limit of 1000000 bytes that runs under the default, the `429` while a run is held and the free slot after it, the status word and `continue` of every kind of 200 answer, the null output of a step that says `continue` true at a non-zero exit code, at exit code 0 with a status word that is not one of the six (`clean`, `OK`, `ok` with a trailing space, the full-width form of `ok`, the Kelvin sign form of `ok`, a status that is not text, or no status at all) and after a signal killed the step, the timeout and the kill of the step and of the child process it started, the `504` that comes although a process outside the tree holds the pipe, the limit in the environment of the step, that standard input reaches the step, the key file, a runner process that is stopped with a signal while a step runs, the settings of `config.json` (including the bound of `max_body_bytes`, 1 to 100000000, and the refusal that names it) and the steps file rules. The second checks the command builder (the flags, the allowed tools, the denied tools, the budget, the model and the MCP config with no token in it), the step output rules (including every check before the CLI starts, a tool that Lite lacks, an `ok` that lists a part it could not check, a write-up with a part that errored, a result for another finding, server or window, the count of tool calls, the time limit against the limit of the runner, and a token that a cut would split), the paged list of tools of Lite, the kill of the process tree with a fake that starts a child process, and `claude_cli.py` as a process with a fake token command, a fake Lite, and a fake CLI that prints `[]`. Neither test calls the real CLI.

### Ledger settings

| Key | Default | Meaning |
|---|---|---|
| `ledger_server` | `127.0.0.1` | The SQL Server that holds the run ledger. A real address goes in a config file outside the repository, which you start the runner with (`--config`). The runner gives the path to every step in `STEP_RUNNER_CONFIG`. |
| `ledger_database` | `AgentWorkflowsLab` | The database that holds the ledger. |
| `ledger_sqlcmd` | `null` | The sqlcmd to run. `null` takes the first one on the PATH. A SQL login needs a sqlcmd that takes the password from `SQLCMDPASSWORD`: the ODBC one does, and a Go one (v1.9.0) with a saved configuration did not. |
| `ledger_login` | `null` | The SQL login. `null` uses Windows authentication. |
| `ledger_password_command` | `null` | The command, as a list, whose first output line is the password. The password goes only in the environment of the sqlcmd child process. |
