# Windmill

This folder runs the morning check of `engines/morning-check/README.md` as one Windmill flow, `f/lab/morning_check`. It is the same wiring as `engines/n8n/workflows/morning-check.json`: the same steps of `engines/step-runner/`, the same Lite reads, in the same order, with the same values. Windmill holds no logic of the check. Each step calls the runner or Lite, and the flow branches only on `continue` and on whether Lite listed servers that each have a name.

It was built and run on Windmill Community Edition (CE) 1.899.0. The approval wait ends only on an answer that the runner step `approval-check-resume` accepts, or at `wait_until`. Then decide gets only the claims that this step verified (see "The approval wait in Windmill CE").

## Files

| File | What it is |
|---|---|
| `f/lab/morning_check.flow/flow.json` | The hand flow, in the folder layout of the wmill CLI. Each step names its script as `!inline <file>`. `push.py` no longer pushes it (#148 part 9). The scripts beside it are the ones that the built flows use. |
| `f/lab/morning_check.flow/runner_step.py` | Calls one step of the runner: `POST <runner-url>/steps/<step>` with the key header. Each of these is an answer to read, as in n8n: a refusal, a body that is cut short, is not JSON or is JSON nested too deep (at any status, 200 included), and a call with no answer. A call has no answer when no status line and headers came: the connection was refused or dropped, the time ran out first, or the reply is not HTTP. Only a call with no answer raises, and only when `raise_when_unreachable` is true, so that a Windmill retry calls it again. A retry is safe only when the request may not have reached the runner. Once the status line and the headers came, the runner got the request and may have written, so the step does not raise. A connection that drops after the runner got the request but before the status line and the headers still raises, so a step that writes must be safe to repeat. It uses no proxy and follows no redirect, so the key goes only to the runner's address (#485). |
| `f/lab/morning_check.flow/lite_call.py` | Calls one tool of Lite's MCP server and parses the text of the answer as JSON, as the n8n MCP Client step does. A call that fails, an answer that is not HTTP included, gives an error to read. It reads the answer in blocks of at most 64 KiB. It stops a byte past a cap of 8 MiB, so an answer over the cap is told from one that ends at it (#34). Such an answer gives an error that names the tool and the cap, with none of the answer's text. A body shorter than its Content-Length still gives `Lite did not answer: IncompleteRead`. An answer that is not a JSON object, or is nested too deep to parse, gives an error with none of its text. A JSON-RPC error gives only its code and its message. The code is kept when it is an integer whose absolute value is below 2^63. In the message, the token becomes `[hidden]` in any letter case, the message is cut to its first 200 characters, and then each character of the Unicode categories Cc, Cf, Cs, Co, Cn, Zl and Zp is written as `\uXXXX`, or `\U00XXXXXX` above U+FFFF. Those are the controls, the format characters, the surrogates, private use, unassigned code points and the line and paragraph separators. Some characters of other categories also show as nothing, such as U+3164, U+FE0F and U+2800, and they stay as they are. A result with `isError` true is an error of the tool, and its text can hold the token too. After the parse, each string in the text of each of its text blocks gets the same token step and the same escapes. The keys of an object in it get them too. Two keys that clean to one text keep one key. It holds the value of the later key in Lite's order, as `json.loads` keeps a key that is written twice. A text that is still a string after the parse is parsed once more, as `mc_common.unwrap` parses it. When that gives an object, the object is cleaned and written back with `json.dumps`. So both levels that `unwrap` reads are cleaned, and no step reads a third level. Nothing in it is cut, so a JSON text is still an object for the steps after it. `isError` is read with `is True`, as in LangGraph, so `1` or `"true"` is not an error here. The step "List servers" sets `is_error_fails` (#653). With it, a result that LangGraph's `LiteMCP` reads as a failed call is a failed call here too. Those are a result with `isError` true, content that is not a list or is missing, and content with no text block. So is a first text block whose text is not a string or is not JSON. The call then gives `{"error": {"message": ...}, "result_failed": true}`, and the message is the text that `read_servers` of LangGraph writes for the answer. That text starts from the first text block as Lite wrote it, before any parse. When that text is not a string, it is the `str` of Python, with the token hidden in each string first, as `token_walked` of LangGraph. Content that is not a list, content with no text block and a text that is not JSON give the fixed texts of LangGraph. Then come the token step, the escapes and the two cuts of LangGraph, at 300 characters and then at 200. Each cut leaves out whole an escape that it would split. This token step also finds the forms that LangGraph finds and the step below misses. Those are the token written twice in JSON or `%`-encoded twice. Any other result with `isError` false is Lite's data, and it stays as Lite gave it. With `is_error_fails`, each string of that data, the keys of an object too, gets the token step of LangGraph, so the step result holds no token on any path (#696). So does the message of a JSON-RPC error, also one next to a result. Only a list is read as the content of the result. Other content is left as Lite gave it, and nothing in it is parsed. It uses no proxy and follows no redirect, so the token goes only to Lite's address (#485). Before it sends a request, it refuses a token that is not text of printable ASCII with no space, on one line (#525). It refuses a token of more than 1,024 characters with the same message (#547). The token step builds its pattern from each character of the token, so a long token makes the step slow. It checks the token as it is, with no strip, so a space or a line break at either end is refused. `read_token` in `engines/step-runner/agents/claude_cli.py` strips the token first. `read_token` also checks the shape rule `TOKEN_SHAPE`, which refuses a quote, an apostrophe and a backslash and takes 1,024 characters at most, as this rule does. This rule takes the quote, the apostrophe and the backslash, because the token step finds the forms in which JSON and `repr` write them. The refusal holds no part of the token. The token step finds the token as it is, as a JSON string writes it, and as Python's `repr` writes it, each in any letter case. In the JSON form, a quote is `\"` or `\u0022`, a backslash is `\\` or `\u005c`, and a slash is `/`, `\/` or `\u002f`. Any other character is as it is or `\uXXXX`. In the `repr` form, a backslash is `\\`, and an apostrophe is `'` or `\'`. The token step also finds the token split by a run of format characters between any two of its characters (#620). The run can be raw, `\uXXXX`, `\UXXXXXXXX`, a JSON pair of surrogates or `%XX` bytes. In such an echo, each character can also be `\uXXXX`, `\UXXXXXXXX` or `%XX`, in either letter case of the character. A slash can also be `\/` there (#698). This is the finder `split_token_regex` of `engines/morning-check/mc_common.py`, with the `\/` of PR 714, and the test checks that the copy here builds the same patterns. The forms of JSON and `repr` come first, so an echo of a token that ends in a backslash is hidden whole. A token that holds a written form of a format character, such as the text `\u200b` or `\U200B`, gets no split finder, because a search can then take seconds. A text that mixes the forms, such as a JSON `\"` with a backslash as it is, is not found. Nor is a token written twice in JSON, or a run of format characters next to a JSON `\"` or `\\`. The script cannot import the token step of `engines/morning-check/mc_common.py`. Each script of the flow is inline and uses the standard library only, because the workers have no copy of the repository and a workspace script needs uv. |
| `f/lab/morning_check.flow/set_fields.py` | Hands on the value of its input. It is the Set step of n8n. |
| `f/lab/morning_check.flow/stop_run.py` | Fails the run with a message. It is the Stop and Error step of n8n. |
| `f/lab/morning_check.flow/engine_run.py` | Gives the id of the run and the resume link of the run. They are `$execution.id` and `$execution.resumeUrl` in n8n. |
| `f/lab/morning_check.flow/wait_step.py` | The step of each wait: it gets the signed link of the wait, makes the requests again for that link, and starts the job that ends the wait at `wait_until`. It uses no proxy and follows no redirect, so the key goes only to the runner's address, and the job's token only to Windmill's. When the runner gives the rebuild no answer, the step fails with the one error that its retry takes (see "The approval wait in Windmill CE"). |
| `f/lab/morning_check_daily.schedule.json` | The daily schedule at 07:00 UTC, saved switched off. |
| `f/lab/change_review_hourly.schedule.json` | The schedule of the change review flow at the start of each hour, UTC, saved switched off. |
| `push.py` | Pushes the flow built from each file of `workflows/`, the schedules and the variables through the Windmill HTTP API, with the standard library. The wmill CLI needs Node.js. |
| `tests/test_morning_check_flow*.py` | The test of the wiring, in twelve files (see "Test the wiring"). |
| `tests/flow_support.py` | The data, the checks, the plants and the fake servers that those files share. It holds no case and is not run alone. |
| `tests/fake_lite.py` | A fixture MCP server that answers the Lite tools of the check from one made-up night. |
| `tests/fake_claude.py` | A fixture for the claude CLI, so that a run spends no model money. |

## Set up a lab instance

The setup below is for Linux, and it was walked on Ubuntu 24.04 as a user that is not root. Windmill CE 1.899.0 has one CE file, `windmill-amd64`, for Linux on x86-64. Its release has no CE file for macOS, and its one Windows file is `windmill-ee.exe`, which is the Enterprise build. So on Windows or macOS, run every command of this README in an Ubuntu 24.04 terminal, such as WSL 2 on Windows. That is not walked here. Keep the instance on this computer only, and keep it apart from any other Windmill and any other Postgres. Every command here runs from the root of the repository unless it names a full path. The folder `~/windmill-lab` holds everything of the instance, outside the repository.

1. Install the system packages. Ubuntu has no `python`, only `python3`, so this README says `python3`. The runner needs `openssl` when its steps include `approval-check-resume`, as the steps file of the first run does. `apt-get install postgresql-16` also makes a default cluster `16/main` on port 5432 under the `postgres` user. That cluster is not the lab's, so leave it as it is:

   ```
   sudo apt-get update
   sudo apt-get install python3 postgresql-16 curl openssl
   ```

2. Get the binary and check it. The second line takes `windmill-amd64` from the release page, and the third line checks it against its SHA-256. The third line must print `OK`:

   ```
   mkdir -p ~/windmill-lab/bin ~/windmill-lab/work ~/windmill-lab/pgsock
   curl -fL -o ~/windmill-lab/bin/windmill https://github.com/windmill-labs/windmill/releases/download/v1.899.0/windmill-amd64
   echo "7cdc719b3a03836fcb9034fd2e39003ad9b7e63ec1800599d9cc75d8d218f089  $HOME/windmill-lab/bin/windmill" | sha256sum -c -
   chmod +x ~/windmill-lab/bin/windmill
   ```

3. Make a Postgres cluster of its own, with its own data folder and port 5433, listening on the loopback address only. The Postgres programs are not on the PATH, so the commands name them in full. Make the password file first. It is for the database user `windmill`, and the commands read it, so you type no password:

   ```
   install -m 600 /dev/null ~/windmill-lab/pg-password
   python3 -c "import secrets;print(secrets.token_hex(16))" > ~/windmill-lab/pg-password
   /usr/lib/postgresql/16/bin/initdb -D ~/windmill-lab/pg --auth-local=peer --auth-host=scram-sha-256
   echo "listen_addresses = '127.0.0.1'" >> ~/windmill-lab/pg/postgresql.conf
   echo "port = 5433" >> ~/windmill-lab/pg/postgresql.conf
   echo "unix_socket_directories = '$HOME/windmill-lab/pgsock'" >> ~/windmill-lab/pg/postgresql.conf
   /usr/lib/postgresql/16/bin/pg_ctl -D ~/windmill-lab/pg -l ~/windmill-lab/pg.log start
   ```

   `unix_socket_directories` is a folder of yours because the default folder belongs to the `postgres` user. You are the superuser of this cluster, and you reach it through that folder.

4. Make the roles and the database as the superuser, before the first start of the server. A user that only owns the database is not enough. The first migration of Windmill needs the roles `windmill_user` and `windmill_admin`, and a user without `CREATEROLE` cannot make them. The server then stops with `role "windmill_admin" does not exist` and leaves the database half migrated. If that happened, drop the database and run this step again:

   ```
   echo "CREATE ROLE windmill WITH LOGIN PASSWORD '$(cat ~/windmill-lab/pg-password)'; CREATE ROLE windmill_user; CREATE ROLE windmill_admin WITH BYPASSRLS; GRANT windmill_user TO windmill_admin; GRANT windmill_admin TO windmill; GRANT windmill_user TO windmill; CREATE DATABASE windmill OWNER windmill;" | psql -h ~/windmill-lab/pgsock -p 5433 -d postgres
   ```

   `DATABASE_URL` has the form `postgres://windmill:<password>@127.0.0.1:5433/windmill`. Put it in a file that only you read, with the password from the password file:

   ```
   install -m 600 /dev/null ~/windmill-lab/database-url
   echo "postgres://windmill:$(cat ~/windmill-lab/pg-password)@127.0.0.1:5433/windmill" > ~/windmill-lab/database-url
   ```

5. Start the server with `MODE=server`, and one or more workers with `MODE=worker`, from the same binary. Give each of them `DATABASE_URL`, `BASE_URL`, `BASE_INTERNAL_URL`, `WINDMILL_DIR`, `PYTHON_PATH`, `SERVER_BIND_ADDR=127.0.0.1`, `DISABLE_EMBEDDING=true` and `DISABLE_STATS=true`. Give the server a port of its own, such as `PORT=8011`. Then the server listens on the loopback address only. `BASE_URL` and `BASE_INTERNAL_URL` are then `http://127.0.0.1:8011`, and that is `<windmill-url>` in the sections below. Always set `SERVER_BIND_ADDR`, because this repository does not say which address Windmill takes without it. The worker opens an HTTP server too, on a port that it picks, so it needs `SERVER_BIND_ADDR` as the server does. `DISABLE_EMBEDDING` and `DISABLE_STATS` keep the instance from calling the internet. Without them, the first start of the server calls the Hugging Face model hub for an embeddings model and logs `Failed to get config.json from hugging face`. With both set to `true`, the logs of the server named no address but its own. CE 1.899.0 logs a warning that `BASE_INTERNAL_URL` is unnecessary and ignored unless the mode is `agent`, on both processes. The warning is expected, and the variable stays in the list.
6. `WINDMILL_DIR` must be a folder of this instance. Windmill keeps its job folders and caches there, and without it the jobs share `/tmp/windmill` with every other Windmill on the computer.
7. `PYTHON_PATH` names the Python that runs the steps, such as `/usr/bin/python3`. The workers do not need uv, because every script of this flow is inline in the flow. A workspace script needs uv to make its lock file, and without uv it never runs. The worker logs `ERROR` lines with `Executable uv not found on worker` at its start and for every Python job, and that is expected without uv. Right after a push, the dependency job of the flow fails with `Error locking flow modules: ... Executable uv not found on worker`, and the flow keeps that text in `lock_error_logs`, which the editor shows. The flow still runs.
8. Start each process with `env -i` and only the variables above, plus `HOME`, `PATH` and `LANG`. Then no credential of your shell reaches a job. A Python job sees only its own `WM_*` variables and these. Run the server and then the worker. Each one runs in the background, writes its own log, and leaves its PID in a file for the stop below:

   ```
   nohup env -i HOME="$HOME" PATH="$PATH" LANG=C.UTF-8 MODE=server SERVER_BIND_ADDR=127.0.0.1 PORT=8011 DATABASE_URL="$(cat ~/windmill-lab/database-url)" BASE_URL=http://127.0.0.1:8011 BASE_INTERNAL_URL=http://127.0.0.1:8011 WINDMILL_DIR="$HOME/windmill-lab/work" PYTHON_PATH=/usr/bin/python3 DISABLE_EMBEDDING=true DISABLE_STATS=true ~/windmill-lab/bin/windmill > ~/windmill-lab/server.log 2>&1 &
   echo $! > ~/windmill-lab/server.pid
   nohup env -i HOME="$HOME" PATH="$PATH" LANG=C.UTF-8 MODE=worker SERVER_BIND_ADDR=127.0.0.1 DATABASE_URL="$(cat ~/windmill-lab/database-url)" BASE_URL=http://127.0.0.1:8011 BASE_INTERNAL_URL=http://127.0.0.1:8011 WINDMILL_DIR="$HOME/windmill-lab/work" PYTHON_PATH=/usr/bin/python3 DISABLE_EMBEDDING=true DISABLE_STATS=true ~/windmill-lab/bin/windmill > ~/windmill-lab/worker.log 2>&1 &
   echo $! > ~/windmill-lab/worker.pid
   ```

   The `nohup` in front of each line keeps the two processes running when you close the terminal that started them. Without it, closing that terminal stops both, and the first run below asks for more terminals. `$!` is still the PID of the process, because `nohup` and `env` replace themselves with the binary. Do not put `setsid` there, because it can fork and then the PID file is wrong.

   The first start runs the migrations. Wait until this prints `CE`, which it does once the server answers, and go on after that. The answer has no line break, so `CE` sits just in front of your next prompt. Each of the two logs starts with the line `nohup: ignoring input`, which is harmless:

   ```
   curl -s http://127.0.0.1:8011/api/version
   ```
9. Open `<windmill-url>` in a browser. A fresh instance fills the login form with its default account, `admin@windmill.dev` and the password `changeme`. Sign in, and let the welcome dialog replace that account with an email and a password of your own (its "Root login" step), because anyone who can reach the instance can use the default one. Then make the workspace `lab` from the workspace list, and make an API token for the pushes (Windmill's documentation calls them "User tokens", in the settings of your account). Keep the token in the file `~/windmill-lab/api-token`, which the commands below read, with the token as its only line (make the file with `install -m 600 /dev/null ~/windmill-lab/api-token` first, then put the token in it).

If Postgres stops a big query with `could not load library .../llvmjit.so`, set `jit = off` in `postgresql.conf`.

To stop the instance, run the first line for the two processes and the second for Postgres:

```
kill $(cat ~/windmill-lab/server.pid) $(cat ~/windmill-lab/worker.pid)
/usr/lib/postgresql/16/bin/pg_ctl -D ~/windmill-lab/pg stop
```

## Push the flow

Set `WINDMILL_URL` to `<windmill-url>`, `WINDMILL_WORKSPACE` to `lab`, and `WINDMILL_TOKEN` to the API token. `push.py` carries the token and the values of the secret variables to the instance, so its calls never use a proxy, whatever `http_proxy` or the system settings say, and no check of the host is made: every address goes direct, because the lab runs on one computer. Then run from the root of the repository:

```
python3 engines/windmill/push.py push --dry-run
python3 engines/windmill/push.py push
```

The push makes the folder `lab`, one flow for each file of `workflows/` (today `morning-check.json`, `oncall.json` and `change-review.json`), and the schedules. `push.py` checks each file with `components/workflow-spec/check_workflow.py` and builds its flow with `workflow_flow.py`. A file that the checker or the builder refuses stops the push with its reason, before any call to Windmill. So does a `workflow` key that gives a flow name with anything but letters, digits and `_` (a `-` counts as `_`), and so do two files that give one flow path (`morning-check` and `morning_check`, or a copy that kept its key). The message names the file, or both files, and no call is made. The flow takes its name from the `workflow` key of the file (`morning-check` gives `f/lab/morning_check`), and the scripts of each flow are the files of `engines/windmill/f/lab/morning_check.flow`. The push no longer reads the hand `flow.json`. A flow that is new to Windmill, such as `f/lab/oncall`, is made with no schedule, and the push never adds a schedule for it. The schedules are the files `f/lab/*.schedule.json`, and today those are the morning check's and the change review's. A push sends only the schedules whose `script_path` is a flow of that push. `push --workflow <file>` pushes only the flow built from that one workflow file and its schedule, and it prints one line for each schedule that it leaves as it is. A schedule that is not there yet is made switched off. A schedule that is already there keeps its switch, so one that you switched on stays on after the next push, and the push prints its switch as it is, or `not read` when it could not read it. Wait a few seconds after a push before you start a run, because a run started at once can run the version before the push.

The flow reads four Windmill variables. It holds no address and no key. Put each value in a file outside the repository, and set it. The runner makes the key file `~/.step-runner/key` on its first start, so start the runner once before you set `f/lab/step_runner_key` (the first run in "Run it" does that in its step 3). With no key file, `push.py` prints one line that names the value file and says that it cannot be read, and it writes nothing:

```
python3 engines/windmill/push.py variable f/lab/step_runner_url --value-file <file that holds <runner-url>>
python3 engines/windmill/push.py variable f/lab/step_runner_key --value-file ~/.step-runner/key --secret
python3 engines/windmill/push.py variable f/lab/lite_mcp_url --value-file <file that holds <lite-mcp-url>>
python3 engines/windmill/push.py variable f/lab/lite_mcp_token --value-file <file that holds the Lite token> --secret
```

`push.py` leaves out the white space at the ends of the value file. For a key or a token, it reads the file as `utf-8-sig`, so a UTF-8 BOM at its start is left out too. Windows PowerShell 5.1 writes such a BOM. For a key or a token, it refuses a value with a line break inside, such as a banner line and then the token, and writes nothing (#525). A line break is each place where Python's `str.splitlines` splits: LF, CR, CRLF, VT, FF, FS, GS, RS, NEL, U+2028 and U+2029. It also refuses a key or a token that is not printable ASCII with no space, on one line, and writes nothing. That is the rule by which `lite_call.py` refuses the Lite token. So a value such as `Bearer <token>`, or one with a tab, a NUL or a zero-width space, is refused at the push, and not on each run. A key or a token of more than 1,024 characters is refused the same way, before anything is written (#547). The refusal names the path and the rule, and no part of the value. A value file that is not text in UTF-8 is refused with one line that names the path, and nothing is written. A value file that is missing, is a folder or cannot be read by this user is refused the same way, with one line that names the file, and nothing is written (#671).

| Variable | Used by |
|---|---|
| `f/lab/step_runner_url` | Every call of the runner. |
| `f/lab/step_runner_key` | Every call of the runner, as `X-Step-Runner-Key`. The runner makes the key, see `engines/step-runner/README.md`. |
| `f/lab/lite_mcp_url` | The seven Lite reads of the flow. Set it to the same Lite as `lite_mcp_url` of the runner config, which the investigation step uses. |
| `f/lab/lite_mcp_token` | The seven Lite reads, as a bearer token. |

`push.py` refuses `f/lab/step_runner_key` and `f/lab/lite_mcp_token` without `--secret`, and it never makes a secret variable plain. Without `--secret` it also refuses a path whose last part, after NFKC, casefold and the strip of spaces, has the skeleton of a key name. The skeleton reads `1`, `i` and `l` as one letter, and `0` as `o`. It reads `5` as `s`, and it leaves out each character that is not a letter or a digit. So `steprunnerkey`, `step.runner.key`, `step runner key`, `step-runner-key` and `LiteMcpToken` are refused. The rule also reads the last part with one file extension left out: a dot and 1 to 5 letters at the end, as in `lite_mcp_token.json`. A plural or a one-letter typo, such as `step_runner_keys` or `step_runner_kay`, stays plain. A rule for a plural or a one-letter typo would also refuse `lite_mcp_tokens`, and a rule for a one-letter typo would also refuse `site_mcp_token`. Both of these must stay plain. It also refuses a last part that holds a backslash, a character outside ASCII, a control character or a `%` escape, or that ends in a dot. A refused push writes nothing. When the instance gives no answer or an answer that is not HTTP, or `WINDMILL_URL` is not an address that it can use, `push.py` prints one line. That line holds neither the token nor the user or the password of the address. `push.py` follows no redirect, because urllib would send the token to the new address: a redirect gives one line. When the instance refuses a call, `push.py` prints the first 300 characters of the answer. It takes the token and the value out of the answer first, in each of the forms that follow. A letter or a hex digit can be in upper or lower case. Between two characters there can be a run of line breaks (LF or CR), spaces, tabs and NULs, and of the JSON escapes `\n`, `\r` and `\t` written as two characters. An echo in UTF-16 or UTF-32 has NULs between its characters. Each character can be as it is, as `json.dumps` writes it, or as `\uXXXX`. A NUL can also be `\x00`, as `repr` writes it. In an echo that is not plain, an apostrophe can also be `\'`, as `repr` writes it for a text with both kinds of quote. A character below U+0100 that is not printable, such as U+007F or U+0085, can also be `\xHH`. A character past U+FFFF can also be `\UXXXXXXXX`. `repr` writes both these ways (#684). It can also be `%`-encoded, byte by byte from UTF-8. It can also be an HTML entity: `&lt;`, `&gt;`, `&amp;`, `&quot;` or `&apos;`, or its number in decimal or in hex, such as `&#39;` or `&#x27;`. A space can also be `+`, and a slash can also be `\/`. A form of two or more characters, such as `\"`, `%22`, `\u0022`, `&quot;` or the escape `\n`, can also have a run of NULs between its characters, as an echo in UTF-16 or UTF-32 writes it. A character outside ASCII can also be its bytes in UTF-16 or UTF-32, with the NULs left out. When that leaves one ASCII character, as for U+4100, it is taken out only next to a NUL. So U+4100 in the value hides no `a` of an answer in UTF-8. A run of spaces, tabs, line breaks or NULs inside the token or the value can be any such run in the echo, or none. A token or a value of 8 bytes or more is also taken out as the hex of its UTF-8 bytes. It is also taken out in base64, standard or URL-safe, with or without padding, after any number of other bytes. The hex and the base64 can also have such a run between two characters. Of the base64, the characters that hold bits of the token or the value only are taken out. A character at either end that also holds bits of the bytes around it stays, and so does the padding. A token or a value shorter than 8 bytes is not taken out as hex or base64, because hex or base64 that short can be a part of other text. So the forms of `json.dumps`, `urllib.parse.quote`, `quote_plus`, `html.escape`, `bytes.hex` and the `base64` module are taken out. So are those of a JSON encoder that writes `\/` for a slash or `\u003c` for `<`. A JSON echo writes a backslash as `\\`, and a plain echo writes it as it is. For a token or a value with a backslash, `push.py` reads the echo both ways, each with a pattern of its own. In these two patterns, each backslash of an echo is read in one way only. In the pattern of a plain echo, a `\n` is a backslash and an `n`, and not a line break. The run just after a backslash of the token or the value is the one exception. That run reads the JSON escapes and the other JSON forms of a space, a tab, a line break or a NUL, as the pattern of a JSON echo does. It does so before a backslash too. A JSON echo of a JSON echo is taken out whole (#684). For an answer with two backslashes in a row, `push.py` also reads the token or the value as `json.dumps` escapes it, as a text of its own in a JSON echo. It also reads that text escaped once more, for JSON three times. These readings also take out a `repr` echo of a JSON string. When the answer holds the text `\u0000`, it also reads the token or the value with a NUL between each two characters, in a JSON echo. That is an echo in UTF-16 or UTF-32 that was read as UTF-8 and then written by `json.dumps`. These texts get no hex, no base64 and no reading in steps. Where no pattern matches, `push.py` also reads the echo of a token or a value with a backslash in the way that it read an echo before issue #403. In this reading, each backslash of the echo can be as it is or a half of `\\`, each run reads the JSON escapes, and each sign is as it is. So an echo that writes one backslash as it is and another as `\\` is taken out, such as a JSON echo of a JSON echo of a JSON echo. So is an echo that writes a backslash as it is and a line break as `\n`. This holds for any number of backslashes. A regular expression for this reading can try each of the 2 ** n ways to read n backslashes when a match fails. Before issue #403, each added backslash doubled the time, and 24 backslashes took 23 seconds. So `push.py` reads it in steps, one character of the token or the value at a time. For each character and each place in the echo, it keeps where the rest of the token or the value can end in the echo, so that it reads no such pair twice. It reads a run of spaces, tabs, line breaks, NULs and the JSON escapes `\n`, `\r` and `\t` in one step. It does so however long the run is. Inside the run, it stops only where the next character of the token or the value can start. One such place is a form in UTF-16 or UTF-32 that starts with a separator. U+0A41, for one, is a line break and an `A` in UTF-16-BE. Another such place is the backslash of an escape, read as a backslash of the token or the value. The time then grows with the length of the token or the value times the length of the echo. For the time, a run counts as one character, and each such place in it counts as one more. So an answer of 1,000,000 spaces after the first characters of the token or the value takes about as long as before issue #403. That is about 0.4 seconds on a busy box. It is the same after four times U+0A41 or four times U+4120. Take a cut echo of `aaaa\nq` in a run of 50,000 escapes `\n`, where each escape can be the backslash and the `n`. It takes about 0.5 seconds. Before issue #570, its time grew with the square of the length of the run. Then 20,000 such escapes took over 5 seconds. With these rules, a cut echo of 40 backslashes, JSON-quoted, takes about 0.15 seconds with the compile, most of it the compile of the split finder below. A cut echo of 100 backslashes takes about 0.1 seconds. With 8 backslashes and 40 pairs of a space and `&#32;`, a cut echo JSON-quoted three times takes about 0.4 seconds with the compile, and about 0.02 seconds once the pattern is compiled. Each `+`, `%` and `&` of an echo is read in one way only too. `quote` and `quote_plus` write a `+` as `%2b` and a `%` as `%25`. `quote` with `safe="/+"` writes a `+` as it is, but a `%` as `%25`. `html.escape` writes an `&` as `&amp;`, and `json.dumps` writes all three as they are. A form of a space, a tab, a line break or a NUL can start with each sign, as `+`, `%20` and `&#32;` do. A token or a value can have a space, a tab, a line break or a NUL inside it, and not only at its ends. Then `push.py` reads the echo with each of these signs of the text as it is, and again with that sign never as it is. Each mix of these choices has a pattern of its own. With a backslash too, a text with all three signs has 16 patterns. In a pattern where a sign is as it is, no space, tab, line break or NUL has a form that starts with that sign. So an echo that writes a `+` as it is and a space as `+` or `%20` is not taken out. Nor is an echo that writes an `&` as it is and a space as `&#32;`. A character outside ASCII in an echo in UTF-16 or UTF-32 can be one or two ASCII characters when the NULs are left out. Such a form is read as text as it is. So in UTF-16-LE, U+2B00 is read as a `+` as it is, and U+5C00 as a backslash as it is. A form like this is left out of a pattern in which it holds a sign that is never as it is. It is also left out of the pattern of a JSON echo when it holds a backslash. A character whose forms of this kind hold only spaces, tabs, line breaks and NULs is read as a separator. U+2020 is two spaces in UTF-16, and U+2009 is a tab and a space. The one ASCII character of U+4100 is taken out when a NUL comes after it, or else when a NUL comes before it. A run of separators is read between two characters of the text, and not inside the form of one character. So an echo with a line break between the two backslashes of a `\\` is not taken out. With these rules, a cut echo of 40 pairs of a space and a `&#32;` takes about 0.08 seconds, with the compile. With the pattern compiled, the match takes about 0.003 seconds. Before issue #410, each added pair doubled the time. Then 24 pairs took 4.6 seconds in UTF-8, and 10.3 seconds in UTF-16-LE. The entity of each other separator had such a run too. So did some characters outside ASCII in UTF-16 and UTF-32. Two of them are U+2020 and U+4100. A cut echo of 40 units of the worst run of each family of forms now matches in less than 0.01 seconds. A token or a value of the rule of a key also gets the split finder of `lite_call.py`, with the `\/` of a slash (#620, #698). `push.py` reads it at a place where no other pattern matches, as `lite_call.py` reads its own forms first. A token or a value that holds a written form of a format character gets no split finder, as in `lite_call.py`. Nor does a token or a value of more than 64 characters. The pattern of the finder grows by about 2,800 characters for each character, and `push.py` compiles it for each refused answer. At 160 characters the compile alone takes about 0.4 seconds. A part of the token or of the value is not taken out. A token or a value longer than 300 characters is found by its first 300 characters, and everything after them is hidden too. `push.py` looks for a NUL in the whole answer, but it matches the answer only as far as it needs for the 300 characters that it prints.

A server can cut or stall after the status line of a refusal, so that its body cannot be read. That gives the line of no answer too, with no traceback and without the reason phrase (#536). A Ctrl-C while `push.py` waits for such a body gives the traceback of the `KeyboardInterrupt` only, without the reason phrase. The line of no answer names the kind of the error, such as `ConnectionRefusedError`, and no other text of it. The kind is the name of the class, as `type` reads it. The line prints it only when it is the name of a built-in error or of an error of `ssl`, `urllib.error`, `http.client` or `socket`. It checks the name, not the class. So a class built by hand and named `OSError` prints `OSError`. That is safe, because only a name from that set is printed. `push.py` builds the set `KINDS` of these names from the modules at import. So Python 3.11 and 3.13 add the names of their new built-in errors. For any other name, such as a token as the name of a class built by hand, the line says `an error`. For an `ssl.SSLError` the line also names the reason that OpenSSL gives, such as `CERTIFICATE_VERIFY_FAILED`, when the reason is in the list `SSL_REASONS` of `push.py`. The list holds the reason that `_ssl` gives for each alert that a TLS server can send. It also holds the reason for a certificate that fails the check and for an address that does not answer in TLS. It holds the reasons for a cut connection, a record that is too long, and a CA file that is not a certificate. A reason that is not in the list is not printed, so a reason that holds the token cannot reach the line. The line of an address that `push.py` cannot use also names the kind in this way. `push.py` builds one TLS context for all its calls, at the first call, on each Python. So a CA store that cannot be loaded stops a push to an `http` address too, with the line of no answer. From Python 3.12, urllib itself loads the CA store as it builds an opener, so there such a push failed before #420 too.

An address that answers in plain text, not in TLS, does not always give a reason. On the Linux computers of the lab, Python 3.10 to 3.13 give `WRONG_VERSION_NUMBER`. Python 3.10 on GitHub's `ubuntu-latest` runner gives no reason (#532). That runner is Ubuntu 26.04 with OpenSSL 3.5.5. With no reason, the line names the kind only. In both cases the push refuses the call and sends nothing in clear. The test runs both cases on every computer. It runs once with the `_ssl` of the Python, and once with each of two stand-ins. One stand-in sets `WRONG_VERSION_NUMBER`, and the other sets no reason.

To run the check on the recorded night of `engines/lite-replay/`, start the replay from the root of the repository:

```
python3 engines/lite-replay/lite_replay.py --port <port>
```

Its default port is 5161. Then set both `f/lab/lite_mcp_url` and `lite_mcp_url` of the runner config to `<replay-url>`, the address that its first line prints. The runner config needs more than that one key for the replay, and "First run" below gives all four. The replay takes any bearer token, so `f/lab/lite_mcp_token` can keep its value. Run the check for the window of the night, `{"window_end": "2026-01-15T06:00:00Z"}`. Nothing in the flow changes. See `engines/lite-replay/README.md`, "Point an engine at it" and "Recorded model answers".

## Run it

Every run needs the run ledger, which is a table in a SQL Server: the flow calls `morning-check-run-ledger` at its start and at its end. With the real steps file, a computer with no SQL Server stops after the ledger start with `The ledger did not start the run: sqlcmd was not found on the PATH`, and nothing is read from Lite. "First run" below needs no SQL Server and no Lite. For a run with the real steps file, see "What you need" in `engines/n8n/README.md`: Lite, the run ledger, the claude CLI and the settings file of the fix test.

### First run, with no SQL Server

This run reads the recorded Lite of `engines/lite-replay`, and its model steps answer from the recorded answers of that night. It uses `engines/step-runner/steps-no-server.json`. That file is `engines/step-runner/steps.json` with `morning-check-run-ledger` and `fix-test` on a stub (the `fix-test` stub runs no query and answers that this steps file has no fix test, so a home that holds the fix test settings file of the full night gets a report that says no fix test ran a variant), and with the report step on `engines/morning-check/write_report.py`, which writes the real report with no ledger. See "First run" in `engines/langgraph/README.md`. Set up the instance first ("Set up a lab instance" above and "Push the flow"). Run each command from the root of the repository, in a terminal of its own where the text says so:

1. Start the recorded Lite in the first terminal. It stays running, and its first line names `http://127.0.0.1:5161/`:

   ```
   python3 engines/lite-replay/lite_replay.py
   ```

2. Make a runner config file outside the repository, with one command. It copies the runner's config to `~/first-run-config.json` and changes four keys in the copy. The runner starts `claude_command` from an empty folder, so the command gives it the full path of the repository. It leaves `python` as it is in these two keys, so the command gives the full path of the Python that runs it. The replay accepts any token, but its token command must print one:

   ```
   python3 -c "import json,os,pathlib,sys;r=os.getcwd();c=json.loads(pathlib.Path('engines/step-runner/config.json').read_text());c.update(lite_mcp_url='http://127.0.0.1:5161/',lite_token_command=[sys.executable,'-c','print('+repr('lab-token-7')+')'],claude_command=[sys.executable,os.path.join(r,'engines','lite-replay','replay_claude.py')],model='replay');pathlib.Path(os.path.expanduser('~/first-run-config.json')).write_text(json.dumps(c,indent=2))"
   ```

3. Make a folder for the stubs, and start the step runner in the second terminal with that config and the no-server steps file. The stubs read the environment variable `STUB_DIR` of the runner, which must name a folder that exists, and write `calls.jsonl` there with the body of each stub call. The runner makes its key file `~/.step-runner/key` on this first start, and it needs `openssl` on the PATH, which step 1 of the setup installed:

   ```
   mkdir -p ~/first-run-out
   STUB_DIR=~/first-run-out python3 engines/step-runner/step_runner.py --config ~/first-run-config.json --steps engines/step-runner/steps-no-server.json
   ```

   Its first line starts with `step runner on http://127.0.0.1:5199/`. It stays running. Run it on a machine where no other account can run programs (see "Start it" in `engines/step-runner/README.md`).

4. In the third terminal, put the three values of the variables in files outside the repository. The key is in `~/.step-runner/key` already:

   ```
   echo http://127.0.0.1:5199 > ~/first-run-runner-url.txt
   echo http://127.0.0.1:5161/ > ~/first-run-lite-url.txt
   echo lab-token-7 > ~/first-run-lite-token.txt
   ```

5. Set the three variables of `push.py` for this terminal, read the API token from its file, and push the flow and the four variables (see "Push the flow"):

   ```
   export WINDMILL_URL=http://127.0.0.1:8011 WINDMILL_WORKSPACE=lab
   export WINDMILL_TOKEN="$(cat ~/windmill-lab/api-token)"
   python3 engines/windmill/push.py push
   python3 engines/windmill/push.py variable f/lab/step_runner_url --value-file ~/first-run-runner-url.txt
   python3 engines/windmill/push.py variable f/lab/step_runner_key --value-file ~/.step-runner/key --secret
   python3 engines/windmill/push.py variable f/lab/lite_mcp_url --value-file ~/first-run-lite-url.txt
   python3 engines/windmill/push.py variable f/lab/lite_mcp_token --value-file ~/first-run-lite-token.txt --secret
   ```

   Wait a few seconds after the push, as "Push the flow" says. Each `variable` line prints `variable <path> set (secret: ...)`.

6. Start a run with the body of the recorded night. The replay holds one night, which ends at `2026-01-15T06:00:00Z`, and `window_end` is the only field that a first run needs. Read the token from a header file, so that it is in no command line:

   ```
   install -m 600 /dev/null ~/windmill-lab/api-header
   echo "Authorization: Bearer $(cat ~/windmill-lab/api-token)" > ~/windmill-lab/api-header
   curl -X POST -H @$HOME/windmill-lab/api-header -H "Content-Type: application/json" --data '{"window_end": "2026-01-15T06:00:00Z"}' http://127.0.0.1:8011/api/w/lab/jobs/run/f/f/lab/morning_check
   ```

   The answer is the id of the job. Open the job in the Windmill editor (Runs). Each field of the body has a fixed range, and the first step of the flow (`morning-check-run-window`) refuses a value outside it. `trigger` is `schedule` or `webhook`, and any other word is refused. `rerun` is a whole number from 1 to 9, left out for a first run. `window_hours` is the `window_hours` of `engines/morning-check/config.json`, 12, and left out takes that. `window_end` is on the hour of `window_end_hour_utc` of the same file, in UTC with a `Z`, and already past.

The job ends with `success`, and its result is `{"waited_for_approval": false}`. This is what the run did:

- It read the logs of the five servers of the recorded night from the replay. It ran the gate and the build of the findings on them.
- It investigated the two findings of the night (`blocking-lab-b` and `cpu_regression-lab-a`) on the recorded answers, and checked the numbers of those answers.
- "Build approvals" answered `precondition`, because a first run has no `~/.step-runner/fix-test.json`, so the flow took "No approval to wait for" and did not wait. The settings file and the wait are part of a run with the real steps file.
- It wrote the real report of the night. The report is in `engines/morning-check/reports/`, which `report_dir` in `engines/morning-check/config.json` sets and git ignores. The two files are `2026-01-15T06Z.md`, the text to read, and `2026-01-15T06Z.json`. It holds the two findings, each with the verdict `numbers supported`, and it lists `lab-d` under "Could not check". A report already in that folder from an earlier run stops the write. To run the night again, move the two files out and start the run again.
- The stub of the ledger answered in place of SQL Server. Its `finish_run` call always has the status `incomplete` on a first run, whatever the night. The report step of `steps-no-server.json` is `engines/morning-check/write_report.py`, and its answer has no `findings_complete`, so "Finish run" cannot send `succeeded` (see "How a run ends"). The gap of this night, `lab-d` stale, shows in the banner of the report and as `"findings_complete": false` in the report JSON, but it is not the reason for the stub's status. The stub keeps each call in `~/first-run-out/calls.jsonl`. No ledger row is written.

### A run with the real steps file

1. Start the runner from the root of the repository, as `engines/step-runner/README.md` says. It needs the same things as for n8n: Lite, the run ledger, the claude CLI and the settings file of the fix test. "What you need" in `engines/n8n/README.md` lists them.
2. Start a run in the Windmill editor, or with `POST <windmill-url>/api/w/lab/jobs/run/f/f/lab/morning_check` and the token, as the last step of the first run does. The body is the input of the run. Its fields are the ones of the n8n webhook: `window_end`, `window_hours` and `rerun` (see "Run it by webhook" in `engines/n8n/README.md`). Leave them all out for the latest window that has passed.
3. The report is in `engines/morning-check/reports/<run_key>.md`, as for n8n.

The input `trigger` is `webhook` unless a caller sends `schedule`. The schedule sends `schedule`. To start the daily runs, switch the schedule on in the editor (Schedules), or with `POST <windmill-url>/api/w/lab/schedules/setenabled/f/lab/morning_check_daily` and the body `{"enabled": true}`.

## How a run ends

The flow ends each run in the run ledger, as the n8n wiring does (see "The run ledger" in `engines/n8n/README.md`). After "Report path", "Finish run" calls `finish_run` with `run_status` `succeeded` only when the answer of "Write report" has `findings_complete` as the boolean true. Any other value gives `incomplete`, and so does an answer without the field (#418). When the build of the report left a gap, its list of findings has that gap, and its banner says so. The flow sends `build` to the report write as the whole answer of its runner step (`results.build_findings`, with `exit_code`). The write reads an `ok` build whose answer did not go on (its `continue` the text `true` or 1, or exit code 1 kept) as incomplete (#431), and also a build that left a server out of all four of its lists (#430) or named a server for only some categories. A clean night is `empty` with `continue` false at exit code 1, and it is complete. The banner names only a gap of the build. Other answers also end `incomplete`, and then the banner can say nothing. One is an answer without the field. Another is a second run for the night, whose write answers `already_done`, and whose report JSON on disk cannot be read or has no `findings_complete` (a report written before #431). The ledger step then gives false. In each case, the ledger and the missed-run alarm do not read that night as a clean one. When "Write report" did not go well, "Finish run, failed" sends `failed`, and "Report not written" stops the run. The test runs "Report written?" in Node.js for each of these answers, and it reads the call that the flow makes to the ledger. That test needs `node` on the PATH, and without it the test is skipped.

## The change review flow

The push builds `workflows/change-review.json` into the flow `f/lab/change_review`. The steps are the change review steps of `engines/step-runner/steps.json`. The schedule file `f/lab/change_review_hourly.schedule.json` starts the flow at the start of each hour, UTC, as the `trigger` of the workflow file gives it. The push saves it switched off, as it saves the schedule of the morning check. Its args are `trigger` set to `schedule` and `change_log_collectors` as `engines/change-review/config.json` gives them. A run with no `change_log_collectors` gets the collectors of the morning check at the gate. The test starts one run with the args of that file.

The file sets `report_before_start` to true in its ledger. A run can then stop before `start_after` and still write its run report. The builder follows the rule of `interpreter.py`, which `components/workflow-spec/README.md` gives. When a step at or before `start_after` stops the run with `ok` or `empty`, the flow runs a copy of `report`. That copy calls no `start_run` and no `finish_run`. Windmill takes each module id only once in a flow. So each id of the copy ends in `_at_` and the id of the step that stopped. In the copy, a step that did not run reads as null. A stop with any other status runs no report and fails the run. A step whose `on_false` is `end` runs no report either. When the key is false or left out, the flow has the shape it had before.

The test `tests/test_change_review_rows.py` runs the built flow on each case of `engines/change-review/tests/parity.json`. It uses the steps of the driver in that folder and its replay of Lite. Each row of the flow must match the row of the driver, with the engine name taken out. The test also checks the row of the driver against the fixture. Numbers match by value, because the flow runs its expressions in Node.js, which has one type of number. One more case starts the run as a schedule does. Its window answer and its `start_run` must hold `started_by` as `schedule` and a `scheduled_for` at the start of the hour. Each plant of `SCHEDULE_PLANTS` changes a copy of the schedule file, and the check of that file must fail on it. The plants of the args must also fail that run. Each plant of `FILE_PLANTS` changes one text of a copy of the workflow file, and one named case must fail on it. The cases of `report_before_start` in `tests/test_workflow_flow.py` run small files, and each plant of `REPORT_FIRST_PLANTS` must fail one of them. Both tests need `node`, and without it they are skipped.

## How it maps to the n8n wiring

The test pins each n8n node to its Windmill module, in `N8N_TO_WINDMILL`. The differences are these:

- Each step is a Python script. A Set step is `set_fields.py` with one JavaScript expression, and an If is a branch.
- A loop is a for-loop that runs one item at a time and stops at a failed item. The item of a loop is `flow_input.iter.value`.
- An Aggregate step has no module. Windmill gives the next step the list of the loop, or the result of the branch that ran, and the flow reads that.
- `$execution.id` is the id of the root flow job without its hyphens, from `engine_run.py`, because `run_window.py` takes 1 to 40 letters and digits.
- "Run window" also sends `engine: 'windmill'`, which n8n does not send. The test names it as a key of Windmill's own and checks its value.
- An expression must not hold `return`. Windmill runs an expression with `return` as the body of a function, so an arrow function with a block in it gives null. The test refuses `return`.
- An expression must not hold a semicolon outside a string or the text of a template. One-step preview flows on CE 1.899.0 gave null for a semicolon in a function body, in a regular expression and in a block comment (#606). They gave the value for a semicolon in a string in either quotes, in the text of a template, and in a string in `${...}`. Node.js runs all of these. The test refuses such a semicolon in any `expr` of the flow, as in a `stop_after_if` or a `retry_if`. By its own rule, not tried on CE, it also refuses one in a line comment or in the code of `${...}`. After the `}` of a block, the test reads a slash as the start of a regular expression, and after the `}` of an object as a division (#612). After a `}` whose kind it cannot tell, as at the end of a function body, and after `yield`, `await`, `of` or `let`, it cannot tell the two apart. There it reads the rest both ways and refuses a semicolon that either reading finds. It reads a hashbang at the start of an expression as a comment. A script reads `<!--` as a line comment, and `-->` too when only spaces and block comments stand before it on its line. A block comment that holds a line break ends a line. A module reads both as code. So the test reads each expression twice, once as a script and once as a module (#616, #640). In `a <<!-- b` a script starts no comment, as it reads `<<` first and then `!--`. If the slashes of either reading give more than 64 readings, the test refuses the expression as one that it could not read.
- "Write report" and "Write fix results" retry as in n8n: 3 tries, 2 seconds apart. Windmill retries a step only when it fails, so these two steps fail when the runner does not answer. After the last try the flow goes on, and their branch reads the error and stops the run with it.
- "Wait for approval" also retries, with the same tries and seconds. The n8n wiring has no such retry. Its Wait has one resume link for the run, so it makes no rebuild that can fail. The retry takes only a rebuild that the runner did not answer (#495). After the last try the run fails. No other step retries.
- Each call waits as long as n8n waits, and that is longer than the limit of the runner for the step.
- "Servers listed?" also tests that each row of `list_servers` names a server: an object whose `server_name` is text with a character that Python's `str.strip` keeps, as build-findings reads it. The branch tests that with a class of the characters that `str.strip` takes off, and not with `trim`, which differs on U+001C to U+001F, U+0085 and U+FEFF. The test names this test as Windmill's own. A list with a row that names no server goes the false way, and "List servers failed" gives one record for each row, with the `server_name` of the row (null for a row that is not an object) and a gate error. So the flow throws at no step and calls Lite for no server, and build-findings refuses the list, as it refuses the records that `read_servers` of LangGraph gives such a row. n8n reads such a row as a server named null, or a number as text, and reads Lite for it.
- "Log record" writes the step's own line of the log read, as `step_stop_line` of LangGraph gives it: the non-blank messages of the step's output joined with `; `, else the last non-blank line of `stderr_tail`, else the error, else a fixed text. An `error` that is an object with a `message` gives that message, in both engines, which `step_stop_line` of LangGraph does not read. It writes the line with the escapes of `lite_call.py`, then cuts it to 1224 characters, which is 200 plus the 1024 characters of the longest token (#10). The cut is not 200 because `lite_to_gate` hides the token first and cuts the message at 200 after that, and a cut at 200 before it would leave a token that starts near character 170 in two parts, one of which the message shows. `Cn` follows the Unicode version of each runtime. So Node.js 22 with Unicode 17 leaves some code points raw that Python 3.12 escapes. An escape that does not fit is left out whole, and a character past U+FFFF counts as one. This is the rule of LangGraph's log read. n8n only cuts the text, to 1224 code points, with `Array.from(...).slice(0, 1224).join('')`. The test plants a plain `.slice(0, 1224)` cut in place of the escapes, and checks the rest of the value. The token of Lite is not in scope in this step, so the token is not hidden here.
- "List servers failed" writes an answer with no servers in the text of `read_servers` of LangGraph (#632). A status that is not text, such as a list, an object, a number or a boolean, gives `list_servers has a status that is not text`. A null, missing or empty status gives `Lite listed no servers`. The status word and the message get the escapes of "Log record". Then the word is cut to 40 characters and the message to 200. The token of Lite is not in scope in this step either, so the flow cannot hide it. So the cut leaves out whole a word that it would split, a run of printable ASCII with no space. The same rule leaves out an escape whole. A token then reaches build-findings whole, and that step hides the token as it is, in any letter case, in its reasons. It does not hide the JSON or `%XX` forms of the token, which LangGraph hides (#648). But `lite_call` hides the token in each string of a result that it reads as data, and in the message of a refusal, as LangGraph hides it (#696). So the record gets no such form from Lite. For an answer that Lite gave as JSON, the text differs from LangGraph's in these ways only. Lite's text can hold the token, or the cut can fall inside a word. And the class `Cn` follows the Unicode version of each runtime, as for "Log record". So Node.js can leave raw a code point that Python escapes. For each answer that `LiteMCP` of LangGraph reads as a failed call, `lite_call` gives the text of LangGraph (#653). Those are an answer with `isError` true, content that is not a list or is missing, and content with no text block. So is a first text block whose text is not a string or is not JSON. `lite_call` hides the token in that text as LangGraph hides it. The record is `list_servers answered error:` and that text, the same as in LangGraph. So an answer with `isError` true reads no server, even when its text holds a list of servers. Three answers still differ. A call that failed gives `list_servers failed:` and the text of `lite_call`. LangGraph writes `list_servers answered error:` and its own text, such as `Lite answered 500 to list_servers`. An answer with an `error` key next to its result, even a null one, is a refusal here, and LangGraph reads the result. When a block that is not text comes before the first text block, the flow reads no server. LangGraph reads the first text block. The section "Collection health" of the report shows the record as it is. The n8n workflow writes the same text, but #653 checks it for the answers that `lite_call` reads as failed calls.
- The approval wait is the same loop in both engines (part 2 of #285). n8n goes back into its Wait through "Wait state", and Windmill through the loop `wait_loop`. "Check resume" is `check_resume`, "Resume?" is the end of a round (`wait_end`), and both Decide inputs are "Decide input", which reads the last round. Its `resume_check` comes from the last round in which a call came in.
- n8n has one resume link for the run. CE makes a new link for each wait, so each wait makes the requests again for its link, and "Check resume", "Decide input" and "Write fix results" get the requests or the link of the last wait.
- n8n's Wait ends at `wait_until`. CE takes only a fixed timeout, so each wait starts a job that cancels it at `wait_until`, and `wait_end` checks the clock.
- n8n's Wait checks the token's signature and passes the header to "Check resume". A CE link ends the wait on any call and passes only the body, so `check_resume` sends `authorization` null and the body.
- "Answer came?" has no module. A CE wait that the cancel or the timeout ended gives an error object with no token. `check_resume` refuses it, `wait_end` gives `answered` and `came_in` false, and at `wait_until` the loop ends with no claims, as n8n's "Decide input, no answer" gives none.
- The two "Answer the approver" steps have no module. CE answers `201` to every call of the link before any step runs, and n8n answers `200` or `403`. The `403` body of n8n holds the `status` and `reasons` of check-resume, and `wait_end` keeps the same two fields for the run. The test checks that the two are written the same.
- The test names each of these differences, with its reason, in `N8N_ONLY`, `OTHER_KIND`, `CALL_VALUE_EXCEPTIONS`, `CALL_OWN_KEYS`, `SET_VALUE_EXCEPTIONS`, `SET_OWN_KEYS`, `WAIT_DIFFERENCES` and `WAIT_RETRY_IF`.

## The approval wait in Windmill CE

"Wait for approval" is the first step of the loop `wait_loop`. Each round of the loop is one wait, in four steps:

1. "Wait for approval" (`wait_step.py`) gets the signed resume link of its own job. CE makes this link only when the step runs, and it makes a new link each time. The step has `morning-check-build-approvals` make the requests again for this link, with the `now` of the first build. So the request IDs and `wait_until` stay the same, and the approval file names the link of this wait. The step fails the run unless each request made again is the first build's request of the same ID, in every field but two. `request.resume_url` must be the link of this wait. `reused` is true on every rebuild, and no later step reads it. Then the step starts a job at `wait_until` that calls the cancel link of this wait. The flow suspends after the step.
2. "Answer" keeps the body of the call that ended the wait. CE gives it only to the step right after the wait. With `continue_on_disapprove_timeout`, CE 1.899.0 gives `{"error": {"name": "SuspendedDisapproved", ...}}` after a call of the cancel link, and `{"error": {"name": "SuspendedTimedOut", ...}}` after the timeout. Neither holds a token.
3. "Check resume" calls `approval-check-resume` with `authorization` null, that body, and the requests of this wait. CE passes no request header to the flow, so the token comes from the body. `sign_approval.py` sends it in the header and in the body.
4. "Answer counts or wait_until passed?" (`wait_end`) ends the loop when `resume` is true, or when the clock is at or after `wait_until`. If not, the loop runs again, and a new wait starts at a new link. A refused claim, a `precondition` and a call that failed all go back to the wait. `wait_end` keeps the `status` and `reasons` of check-resume, so the run shows why an answer did not count. It also keeps `came_in`, which is false when the body is an error object as in step 2, and `resume_check`, the output of check-resume. It keeps `checked` too, which is false when the answer was refused for its size before check-resume ran.

"Decide input" also gives decide `wait_ran_out` (#576), true when the last round did not resume the run and its `deadline_passed` is true: the loop's own end at `wait_until`, never a field of a body. A request with no answer is then `expired` even when the clock of decide is more than 60 seconds behind the clock of the flow. n8n's "Decide input, no answer" gives the same flag as whether its Wait ran, and "Decide input, signed" gives none. "Decide input" reads the last round. Its `jwt_payload` is the claims that check-resume verified, and its `authorization` is `Bearer` and the token of the body. Both are null unless `resume` was true. So decide gets claims only through check-resume, and decide checks again that the token holds those claims. Its `resume_check` is the check of the last round in which a call came in and its check ran, or null when there is none. The check of the last round would be a trap (#426). The deadline job ends the last wait with its cancel, and check-resume runs on that round too. With a setup problem, check-resume says `precondition` before it reads a token. So a night that nobody answered would read as answers that the setup could not check.

An answer refused for its size before the check ran is no check (GW28). So the check before it stays the one that decide gets. The 413 of the runner carries `refused` with the value `body_too_large` (GW29). The refusal of `runner_step.py` for the limit of the built flow carries the outcome `body_too_large` in its output. The hand flow sets no limit, but it reads both answers in the same way. Any other answer with no output is a check that gave no answer, and decide gets null for it, as in n8n.

Which calls came in. The `resume_check` of decide is the same check as n8n's, not the same calls. In n8n, the Wait checks the signature of the token in the header itself. It refuses a call with no valid token before "Check resume" runs. CE passes no header to the flow, and no step before `check_resume` reads the token. So in Windmill each call of the resume link came in, unless its body is an `error` object. These are the gaps:

- A call with no token comes in, where the n8n Wait refuses it. So its check takes the place of the check of an earlier call. When the earlier check said `precondition` and this one did not, the fixes report loses its refused line. In n8n the report keeps that line. That can happen with no change to the setup. Without openssl on the PATH, check-resume says `ok` for a call with no token, because it refuses that call before it needs openssl.
- A token that the n8n Wait refuses also comes in, such as a token that another key signed, or a token with `alg` `none`.
- A body with an `error` object does not come in, also when a caller sends it with a token. In n8n, that call counts when its header holds a valid token. Only the `resume_check` of "Decide input" reads `came_in`. So check-resume can still verify that token, and the wait ends.
- `came_in` reads only a body that CE gives as an object. So the cancel object sent as JSON text comes in. CE 1.899.0 gives the cancel and the timeout as the objects named above, so only a caller with the link can send that text.

No rule that reads only the body gives n8n's calls. A call with the token in the header alone and a call with no token can give the flow the same body. Of the two, n8n counts only the first. A rule that counts only a body with a token, as `answered` reads it, drops the first. With the approver key file unreadable, that loses the refused line that n8n gives. To tell a token that the key signed from one that it did not, the flow needs a check of the signature. With a setup problem, check-resume says `precondition` for both, so its answer cannot tell them apart. So `came_in` keeps this rule, with the gaps above (#436).

How a round handles some cases:

- A call of check-resume that failed: `wait_end` keeps `error` as its status and the error of the call as its reason, as n8n does.
- No token: `answered` is false when the body of the round holds no token as check-resume reads it, as for a wait that ran out. A token must be text of three base64url parts, the pattern that check-resume uses. So a count of refusals can leave out the rounds that nobody answered. One body still differs. When a body names `token` twice, `JSON.parse` keeps the last one, so `answered` can be true, but check-resume refuses the body.
- A late start: when `wait_until` is less than 5 seconds away or has passed, the deadline job starts 5 seconds after the wait step. This gives the flow time to suspend before the cancel, and the end moves by 5 seconds at most.
- A short outage of the runner (#495): when the runner gives the rebuild no answer, the wait step fails with `RunnerDidNotAnswer`. No status line and headers came, so the runner may not have got the request. The retry of the step runs it again 2 seconds later, as a new job, at most 2 more times. Its `retry_if` takes only that error by its name. Each try has the link of its own job, and the requests are made again for that link.
- A refusal of the runner fails the run at once, with no retry. So do an answer that is not JSON and every other failure of the wait step.
- An outage close to `wait_until`: the wait step raises `RunnerDidNotAnswer` only when its retry starts 5 seconds or more before `wait_until`. So the deadline job of the retried wait is at `wait_until`, as for a wait that started in time. A slow rebuild in that try is a late start, as above. A later outage fails the run.
- A body that CE gives as JSON text: `wait_end` reads the token from the parsed text, as check-resume does. So `authorization` is never `Bearer undefined`.

One end for the wait. CE 1.899.0 does not take an expression for the timeout of a wait. It refuses a flow that has one: `422 ... invalid type: map, expected u32`. So the timeout stays at 7260 seconds (the `expires_in_minutes` of `engines/morning-check/config.json` plus one minute), which is the longest that one wait can last. The job that each wait starts at `wait_until` ends that wait at that time. Then the deadline check sends the run to decide with no answer, and decide says `expired`. If the wait has ended already, Windmill refuses the call of that job, and nothing changes.

A token for an earlier wait. The `aud` of the token is the link that it was signed for. The requests of each wait name the link of that wait. So check-resume refuses a token that was signed for an earlier wait, and decide would refuse it too.

What CE still cannot do:

- The link answers `201` to every call, before any step runs. So `sign_approval.py` prints `HTTP 201` also for a token that is refused, where n8n answers `403` with the `status` and `reasons` of check-resume. The approver sees a refusal only in the run (the `reasons` of "Check resume"), or because the approval file names a new link.
- Each answer that does not count starts a new wait at a new link. A token for the old link no longer counts, so the approver must sign again from the new approval file. Anyone who has the link can make it change in this way until `wait_until`, but cannot approve.
- Nothing limits the count of rounds. Each answer that does not count before `wait_until` makes the requests again, and it starts one more deadline job at `wait_until`. A job of an ended wait calls a stale cancel link, and Windmill refuses that call.
- The token stays in the results of the run. "Answer" keeps the body of each round with its token. The round that counted keeps `Bearer` and the token in `wait_end` and in "Decide input". A user of the workspace who can see the run can read them. The token is for the link of a wait that has ended (its `aud`). The fix test claims each request once, so the token cannot run a fix twice.
- Approval by a signed-in user, with a required group, is an Enterprise Edition (EE) feature. The link for it answers `401` with no sign-in, and `400` for a signed-in user.
- The job at `wait_until` holds the cancel link of its wait. A user of the workspace who can see that job can end the wait early. Then the loop starts a new wait, unless `wait_until` has passed.

## Test the wiring

The test is twelve files in `tests/`. Each runs alone, and CI runs each file on its own under a time limit for the file:

| File | What it holds |
| --- | --- |
| `test_morning_check_flow.py` | The flow itself against the n8n export, the flow plants, the end status, the fake Lite, and the check that the plants files below are parts 1 to 3 once each. |
| `test_morning_check_flow_resume.py` | The token, the resume check and the server rows. |
| `test_morning_check_flow_scripts.py` | The scripts of the modules. |
| `test_morning_check_flow_wait_step.py` | `wait_step.py` and its retry. |
| `test_morning_check_flow_list_servers.py` | The status of "List servers", and the rows of `list_servers_parity.json`, the generated inputs with the text that LangGraph writes, which `lite_call.py` and the flow are checked against (LangGraph's own test of the same file is `engines/langgraph/tests/test_list_servers_parity.py`, #7). |
| `test_morning_check_flow_semicolons.py` | The semicolon scan and "Log record". |
| `test_morning_check_flow_push_keys.py` | The key shapes and the raw server cases of `push.py`. |
| `test_morning_check_flow_push.py` | The cases of `push.py`, including the timed ones. |
| `test_morning_check_flow_split_token.py` | A token split by format characters or written as escapes, in `lite_call.py` and `push.py` (#620, #698), and the plants of the split finder of `lite_call.py`. |
| `test_morning_check_flow_push_plants_1.py` to `_3.py` | The plants of the checks of `push.py`, one part each. Part k runs the plants at the indexes k - 1, k + 2, k + 5 and so on of `PUSH_PLANTS`. |

To add a plant of the checks of `push.py`, append one tuple to `PUSH_PLANTS` in `tests/flow_support.py`. It falls into a part by its index, and no file changes. The docstring of `flow_support.py` says what to add when the parts grow long on Windows.

To run the whole test:

```
for f in engines/windmill/tests/test_morning_check_flow*.py
do
  python3 "$f" || exit 1
done
```

Together the files read the flow next to the n8n export. They check these things:

- Every n8n node has its module, or a reason why it has none, and every n8n connection runs in the same order.
- Each step of a loop is in its loop. Each step of the n8n way back into the Wait is in `wait_loop`.
- Each If is a branch with the same test and the same two ways. "Servers listed?" adds its own test of the rows.
- Each call sends the same values and waits as long. The values are the n8n text in the words of the flow.
- Each Set step gives the same fields.
- The stops, the retries, the wait, the variables and the schedule.
- The loop around the wait (#285): the only way to decide with claims runs through "Check resume" with `resume` true. Every way back to the wait runs through the deadline check. Decide reads claims only from "Check resume". The wait ends at the `wait_until` of "Build approvals", which is where n8n's Wait ends too.
- The files of this folder name no address and hold no key. The scan for a key-like text reads every line of every file. In `tests/list_servers_parity.json` the generated rows hold the test token (`test-lite-token-632`) beside letters and digits, so the scan takes the token and its escaped, percent and doubled forms out of each line of that one file first, then runs the same scan. The LangGraph check also requires that the file is exactly what its generator prints (`parity-fixture-generated` in `engines/langgraph/tests/test_list_servers_parity.py`).
 Each check also runs on a copy of the flow with one planted defect, and must fail. Some checks also run with one n8n node of the loop of the wait changed, and must fail. It runs `runner_step.py`, `lite_call.py`, `engine_run.py`, `wait_step.py`, `push.py` and `fake_lite.py` against fake servers on this computer.

It also runs `wait_step.py` as CE runs a module with a retry. A fake Windmill and a fake runner answer it, and the runner gives some rebuilds no answer. A try that fails runs again 2 seconds later as a new job. It does so while tries are left and the `retry_if` of the flow says yes, run in Node.js. A short outage must start the wait at the link of the last try, with its deadline job at `wait_until`. A refusal and an answer that is not JSON must fail at their first try. An outage less than 7 seconds before `wait_until` must fail too, and no case may start a deadline job after `wait_until`. Each plant of the retry, in the flow or in `wait_step.py`, must fail one of these cases. They need `node` too.

It also runs "List servers" and "Servers listed?" against a fake Lite, with each expression of the flow run in Node.js, and hands the list they give to the real build-findings. A row that names no server must not make the flow throw or call Lite with no server name, and build-findings must refuse the list. An answer with `isError` true must read no server, even with a list of servers in its text (#653). That test needs `node` on the PATH, and without it the test is skipped.

It also runs "Log record" in Node.js on answers of the log read with no collection log. The cases hold hidden characters, escapes at the cut and characters past U+FFFF. The stop-line cases cover the messages, the stderr tail, the error text and the error object, and the token cases run the line through `lite_to_gate` itself, with a token that starts before the cut at 200 and ends after it. These tests need `node` too, and without it they are skipped.

It also runs the `answered` of `wait_end` in Node.js on bodies of a round. For each body, `answered` must be true exactly when check-resume reads a token in it. The one body where the two differ, a body that names `token` twice, is a case of its own. This test needs `node` too.

It also runs `wait_end` and "Decide input" in Node.js on runs of rounds that the flow can make. Decide must get the check of the last round in which a call came in and its check ran, or null. It must never get the check of a round that the cancel or the timeout ended. After an answer refused for its size, it must get the check before that answer. Each plant of `resume_check` must fail one of these cases. Other runs pin each gap of `came_in` that the approval wait section names. In runs whose calls came in with no token that check-resume verified, decide must get no claims and no token. A plant that gives decide the claims and the token of such a call must fail one of them. One more case runs the check-resume of `components/approval-gate` itself, without openssl on the PATH and without the key file. These tests need `node` too.

It runs `runner_step.py` and `lite_call.py` with a proxy named in the environment, which does not leave out the loopback address. The proxy must get no request, and the runner and Lite must get the key and the token.

## What ran

All runs were on a lab instance of Windmill CE 1.899.0, on 2026-12-07 (UTC). Runs 1 to 4 read the fixture night. Its window ends at `2026-12-05T06:00:00Z`. Run 5 read a recorded night (see "The run on the recorded night").

No run on the lab instance used the retry of "Wait for approval" (#495). Only the cases of the test run it. CE 1.899.0 holds a schema for `retry_if`, and that schema gives the expression the variables `result` and `error`. The editor of CE writes `error.name` in its own default `retry_if`.

| Part | How it ran |
|---|---|
| Windmill: the flow, its branches, loops, retries, wait and schedule push | Live, on the lab instance. |
| The runner and the steps of `engines/morning-check/`, the gate, the number check and the variants check | Live code of this repository. |
| Lite | Fixture: `tests/fake_lite.py`. |
| The model, for the investigation and query variants | Fixture: `tests/fake_claude.py`, started by the runner's `claude_cli.py`. No model was called. The spend was 0 USD. |
| The run ledger | Fixture: the fake sqlcmd of `engines/morning-check/tests/`. |
| The fix test | Fixture sqlcmd (`components/fix-test/test-data/`). The token check ran live, with openssl and a test key. |

The runs:

1. A full run. The flow made 37 Lite calls. The report has 3 servers. One server stopped at the gate with "could not check", because its collector stopped 3 hours before the window end. The 2 findings of another server were investigated, and their numbers were supported. The CPU regression got one approval request. The wait was resumed through the signed link with "approve". Decide answered `waiting`, and the fixes report says `waiting: 1`.
2. A failure. The report folder was made read-only. "Write report" answered `error` (`PermissionError`). The flow ended the ledger run as `failed`, and "Report not written" failed the run with the message of the write.
3. A rerun. Restart at "Write report" answered `400`: restarting a flow at a step is EE only. A new run with the same input ran from the start: every Lite read and both investigations ran again. The ledger took the write claim again (attempt 2), and the report was written. The wait was ended through the signed cancel link, and decide answered `waiting`.
4. A run after `main` with the fix of #216 was merged into the branch. `query-variants` ran with no link to `check_variants.py` at the root of the repository.

The table is for runs 1 to 4. The fix test ran once, outside the flow, because decide never approves in CE. A one-step flow ran `runner_step.py` with the runner step `fix-test`, a request of run 1, and a token signed with the test key. It answered `ok`, and the variant returned the same rows as the original.

## The run on the recorded night

Run 5 used the replay server of a recorded night, `engines/lite-replay/`, before it was on `main` (pull request #227). It read the night `lab-night-1`. Its window ends at `2026-01-15T06:00:00Z`. Both `f/lab/lite_mcp_url` and `lite_mcp_url` of the runner config pointed at the replay. Nothing in the flow changed.

| Part | How it ran |
|---|---|
| Windmill, the runner and the steps | Live, as in runs 1 to 4. |
| Lite | The recording. Every Lite read of the flow and of the investigations got a recorded answer. |
| The model | Live: the claude CLI of this computer, with its own login and the model `sonnet`. |
| The run ledger | Fixture, as in runs 1 to 4. |
| The fix test | Not reached. |

The run made 3 model calls. The two investigations cost 0.088 and 0.071 USD. The query variants call cost 0.102 USD. One check call of the CLI before the run cost 0.026 USD. The total was 0.29 USD.

The report holds the night that the replay README describes. It has 5 servers, and `lab-d` stopped at the gate with 3 "could not check" entries. 10 reads found nothing, and 2 findings were investigated:

- `cpu_regression-lab-a`: the number check supported the numbers of the write-up.
- `blocking-lab-b`: the number check stopped the finding. The write-up named the list position `buckets[8]` of a tool answer, and the word "two". Lite's data holds neither.
- The query variants call for `cpu_regression-lab-a` stopped at its cost limit. The call cost 0.102 USD, and `components/query-variants/limits.json` allowed 0.05 USD at that time. Pull request #236 raised the limit on `main`. So no fix request was made, "Build approvals" answered `error`, and the flow took the way with no approval to wait for.

No n8n report of this night is in the repository, so this run is not compared with n8n finding for finding.

### The run on `main`'s replay

Run 6 read the same night from `engines/lite-replay/` on `main`, after `main` was merged into this branch. The parts ran as in run 5. `main` had no recorded model answers yet, so the claude CLI of this computer made the model calls again.

- The run made 3 model calls. The two investigations cost 0.084 and 0.056 USD, and the query variants call cost 0.054 USD. The total was 0.19 USD.
- The report has the same servers, gate results and findings as run 5.
- `cpu_regression-lab-a`: the number check supported the numbers of the write-up.
- `blocking-lab-b`: the number check stopped the finding again, on the list position `buckets[8]`.
- The query variants call finished under the new cost limit of `main`. The variants check passed, and the CPU regression got one fix request.
- The wait was resumed through the signed link with "approve". Decide answered `waiting`, and the fixes report says `waiting: 1`, as in run 1.

### The runs of the resume loop

Runs 7 to 10 ran on the lab instance on 2026-12-07 (UTC) with this flow, on the fixture night. The runner ran the code of `main` (54b09ce) with `expires_in_minutes` 4 in its copy of `engines/morning-check/config.json`, so `wait_until` was 5 minutes after "Build approvals".

| Part | How it ran |
|---|---|
| Windmill, the runner and the steps | Live, as in runs 1 to 4. |
| Lite, the model and the run ledger | Fixtures, as in runs 1 to 4. No model was called. The spend was 0 USD. |
| The answers | `sign_approval.py` with an encrypted copy of the lab test key. The copy was removed after the runs. |
| The fix test | Fixture sqlcmd (`components/fix-test/test-data/`). |

7. Three answers to one run (`01a24ee8-394b-bcd1-1169-daab655eb9f0`). A token signed with `--approver lab-aprover` got `HTTP 201`. Check resume refused it: "the token's sub is not the owner of the key". The run waited again at a new link (wait step `01a24ee8-7567-0c80-97a6-48e2345751b5`). A correct token for the first link, sent to the second link, got `HTTP 201`, and check resume refused it: "the token was not signed for the resume link of this request". A correct token for the third link resumed the run. Decide answered `approved`, and the fix test answered `ok`. Then "Write fix results" refused to write, because the flow gave it the link of the run and the approval file named the link of the last wait. This pull request now gives it the link of the last wait.
8. A wait that nobody answered (`01a24ee9-d152-299e-fe13-825be9d31145`), with the flow of run 7. `wait_until` was `05:16:27Z`. The job at `wait_until` (`01a24eea-042f-7679-90d8-56ac29f44c98`) started at `05:16:27.0` and ended the wait (`201`). The deadline check saw the time, and decide answered `expired` ("nobody answered before the request expired"). "Write fix results" refused as in run 7.
9. Run 7 again with the fixed flow (`01a24eeb-d13a-0d6e-47e1-0e205ec29ebd`). The wait steps were `01a24eeb-f6a1-c8f4-872b-763d24da96ec`, `01a24eec-0fb3-841b-05fb-6f631bc1af1b` and `01a24eec-25d5-b416-9528-f67c9f246a33`, each at its own link, with the same request `afd1cfebb8d1b5ee` and the same `wait_until`. Check resume refused the wrong approver (`01a24eec-0ebf-845e-d3e6-6a163d767f52`) and the token for the first link (`01a24eec-24cc-62de-6257-7f01c7ebee4b`). It accepted the correct token for the third link (`01a24eec-388b-0ea1-bc9b-1784245342a3`). Decide (`01a24eec-39d0-fb01-7788-a1807c8f5571`) answered `approved`, the fix test (`01a24eec-3aa8-ffc5-df7d-5dacb53c73a4`) answered `ok`, and the fixes report was written. The run took 28 seconds.
10. Run 8 again with the fixed flow (`01a24eec-42b7-b766-0b0e-4e293e04b9d9`). Nobody answered. `wait_until` was `05:19:05Z`. The job at `wait_until` (`01a24eec-6b7c-52e1-264c-3471f754c299`) started at `05:19:05.0` and ended the wait. Check resume found no token, and the deadline check ended the loop. Decide (`01a24ef1-020e-f11b-3848-86554ca420ab`) answered `expired`, and the fixes report was written.

Before the runs, a probe flow showed that CE 1.899.0 refuses an expression for the timeout of a wait, and that CE runs a job at a set time.

### Run 12, the end of a wait with the fix of #606

Run 11 ran the night `lab-night-1` with the flow of `main` 56ca100. It failed after a valid answer. CE gave `wait_end` null, because its input held a semicolon in a function body, and then its `stop_after_if` threw. Run 12 ran the same night with this flow, on 2026-12-08 (UTC). Its job is `01a254bc-ef62-5aee-5d5c-606cdaf23ddb`. The model answers were replayed, and the ledger and the fix test were fixtures. One signed answer resumed the run. `wait_end` gave an object, the loop ended after one round, and decide answered `approved`. The fixes report was written. The fix test answered `error`, because the fixture harness holds other variants than this night.

### Time per run

Read from the jobs of the lab instance. The time to the report is from the start of the flow to the end of "Write report". The rest of a run is the approval wait.

| Run | Model | To the report | In all |
|---|---|---|---|
| 1, 3, 4, 9, 10 | fixture | 9 to 10 s | up to 21 min, all of it the wait |
| 5 | `sonnet` | 153 s | 153 s, with no wait |
| 6 | `sonnet` | 110 s | 119 s |

Pull request #223 built the flow in 2 hours 10 minutes, from its first push to its merge.

## Limits

- CE reruns a flow from the start only. A rerun runs every read and every investigation again, so a night with findings spends the model money again before the write claim stops it.
- A second run for a night that already has its report, such as a webhook sent twice, gets a new job id. So `run_window.py` makes a new ledger run key, and every read and investigation runs again. Then the write claim of the night (`write-report:<window>`, `engines/morning-check/ledger_step.py`) answers `already_done`, and nothing is written. n8n does the same with a new execution id.
- When a worker stops sending its ping during a step, Windmill puts that job back in the queue. The step then runs again from its start, so a step that changes something can run twice. This was not tested on the lab instance.
- Approval proves who holds the approver's key, as in n8n. But CE answers every call of the link with `201`. Each answer that does not count moves the wait to a new link (see "The approval wait in Windmill CE").
- An outage of the runner that outlasts the 3 tries of "Wait for approval" still fails the run. So does an outage less than 7 seconds before `wait_until`. Then the run has no decide and no fixes record, and the ledger already says succeeded.
- One wait lasts at most 7260 seconds, because CE takes only a fixed timeout. The job at `wait_until` ends it earlier. If that job does not run (no worker), a wait after a refused answer can last 7260 seconds from its start. Then decide says `expired`.
- A token or a value with a backslash, a `+`, a `%`, an `&` and a space inside it has 16 patterns. For 300 such characters, the compile takes about 0.4 seconds. For an answer with a NUL, it takes about a second, which is close to the bound of 1 second of the timed cases. The reading of a backslash in both ways adds about 0.01 seconds to each of these times. The timed cases count the CPU time of their own process, and the best of 3 tries, so other jobs on the box do not fail them. The variables of the lab are addresses and tokens, which hold no such mix.
- In an echo in UTF-16 or UTF-32, a character outside ASCII can have a form that holds a backslash, such as U+5C00. The pattern of a JSON echo and the reading of a backslash in both ways do not read that form as a backslash, and the pattern of a plain echo reads a JSON escape only in the run just after a backslash. So a JSON or `repr` echo, in UTF-16 or UTF-32, of a value that holds U+5C00 is shown, and not hidden, when it writes a line break, a tab, a backslash or a NUL of the value as an escape such as `\n`. That form is left out on purpose, because with it read, a cut echo of 40 pairs of U+5C00 and an `n` takes over 5 seconds, as before issue #403. A value that starts with a backslash or U+5C00 is the exception: a part of such an echo can then be hidden, from a backslash on. The variables of the lab hold no such character.
- A token or a value of more than 64 characters, split by format characters, is not found in the answer of a refusal to `push.py`. `lite_call.py` has no such limit.
- A split token written twice, such as `\\u200b` after a second JSON pass, is not found in `lite_call.py` or `push.py`. `hidden_token` of `mc_common.py` finds it by a search with one level undone, and this engine has no such search. The variables of the lab hold no format character.
- `trigger` is an input of the flow, so a caller can send `schedule`. n8n sets the trigger kind with a constant step after each trigger.
- Runs 1 to 3 had a link to `check_variants.py` at the root of the repository, because of issue #216. A fourth run, on `main` with the fix of #216, ran `query-variants` with no link.

## For a component change

These would need a change outside `engines/windmill/`, so they are notes for a pull request of the components. None is open now.

Settled on `main`:

- A way to put the resume link of the wait into the approval file when the wait starts, because Windmill makes that link only then. PR 300 settled it in this folder: each wait has `morning-check-build-approvals` make the requests again for the link of that wait (see "The approval wait in Windmill CE").
- A ledger run key prefix that is not `n8n-` (#321). `run_window.py` takes `engine`, and the flow sends `windmill`, so its ledger run keys start with `windmill-`.
- The token of the approval in the body of the POST, because Windmill passes no header (#250). PR 280 settled it: `approval-check-resume` reads the token in the body, and `sign_approval.py` sends it there. Since PR 300, the flow sends the token from the body to that step and waits again when the step refuses it, and decide gets claims that the step checked, in place of the engine.
- A write-up that names a list position of a tool answer, such as `buckets[8]` in runs 5 and 6. Issue #249 settled it in PR 254. Issue #263 finished it in PR 267. In the `field` of an evidence item, the morning check puts `[]` in place of a list position. So `buckets[8]` in a `field` holds no number of the report. In the summary or the `why` of a fix it is still read. The investigation prompt also asks for every number in digits. A number word at the start of a sentence can still stop a finding, and rule 4 of the prompt asks for digits there too (PR 279).
