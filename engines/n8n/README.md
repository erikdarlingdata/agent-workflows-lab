# n8n

This folder runs the morning check on a self-hosted n8n in Docker, and holds the tests of its wiring. It also holds the spike workflows, and records what the spike found.

## Install

First install Docker: Docker Desktop on Windows and macOS, or the Docker Engine on Linux. On Linux, add your user to the `docker` group with `sudo usermod -aG docker $USER`, then log out and in again, so that `docker` runs without `sudo`. Check that `docker version` answers for both the client and the server. The commands below that wait for n8n and call the workflow use `curl`, which a fresh Ubuntu 24.04 does not have, so on Linux run `sudo apt-get install -y curl` too (Windows 10 and later and macOS have it).

The commands of this README that start Python write `python3` for Linux and macOS and `py -3.12` for Windows. See "Install" in `engines/langgraph/README.md` for how to get Python. The runner and the steps use the standard library only, so no virtual environment is needed here.

If you want the first run with no SQL Server (see "First run"), read that section before you run the commands below.

n8n 2.50.7 needs Node.js 24 or later. Docker removes that requirement, so the lab runs n8n in a container. Run these commands one at a time. In Git Bash, put `MSYS_NO_PATHCONV=1` before each `docker` command that has a container path, so that Git Bash does not change the path.

```
docker pull docker.n8n.io/n8nio/n8n:2.50.7
docker volume create n8n_lab_data
docker run -d --name n8n-lab -p 127.0.0.1:5678:5678 -v n8n_lab_data:/home/node/.n8n -v <full path to this folder>/lite-relay.js:/relay/lite-relay.js:ro -e GENERIC_TIMEZONE=America/New_York -e TZ=America/New_York -e N8N_DIAGNOSTICS_ENABLED=false -e N8N_PERSONALIZATION_ENABLED=false --entrypoint tini docker.n8n.io/n8nio/n8n:2.50.7 -- sh -c "node /relay/lite-relay.js & exec /docker-entrypoint.sh"
```

Set `GENERIC_TIMEZONE` and `TZ` to your time zone. The morning check sets its own zone to UTC (see "Turn the schedule on"). The port mapping `127.0.0.1:5678` keeps n8n on this computer only. The volume `n8n_lab_data` holds the n8n database, so waiting runs survive a restart.

The last part of the command starts the relay for Lite and then n8n, in the same container. The relay starts again each time the container starts.

The `docker run` line above is for Docker Desktop (Windows and macOS), where the container reaches the host by the name `host.docker.internal` and the proxy of Docker Desktop turns that into the loopback of the host.

### Linux

The Docker Engine on Linux has no name `host.docker.internal` unless the container is started with it. Even with `--add-host=host.docker.internal:host-gateway`, the name is the address of the Docker bridge, and the runner and the recorded Lite listen on `127.0.0.1` only, so the container gets `Connection refused`. A walk on a clean Ubuntu 24.04 machine found one way that works, host networking. In place of `-p 127.0.0.1:5678:5678`, give `--network host` and `--add-host=host.docker.internal:127.0.0.1`. Run the `docker pull` and `docker volume create` lines above, then this line in place of the `docker run` line:

```
docker run -d --name n8n-lab --network host --add-host=host.docker.internal:127.0.0.1 -v n8n_lab_data:/home/node/.n8n -e GENERIC_TIMEZONE=America/New_York -e TZ=America/New_York -e N8N_DIAGNOSTICS_ENABLED=false -e N8N_PERSONALIZATION_ENABLED=false docker.n8n.io/n8nio/n8n:2.50.7
```

Two things change with host networking:

- This line starts no relay. The container shares the network of the host, so the steps of n8n reach Lite, or the recorded Lite of "First run", directly at `127.0.0.1:5151`. A relay here would do nothing, and it could take `127.0.0.1:5151` before the recorded Lite does, so that the recorded Lite stops with `[Errno 98] Address already in use`. Start Lite or the recorded Lite before the container, so that the first run finds it.
- The mapping `127.0.0.1:5678` no longer limits n8n to this computer. n8n listens on every address of the host, so the webhook key (see "The webhook key file") is the only guard of the webhook, and until the owner account exists, the form that makes the owner account is open to every computer that reaches port 5678, so make the owner account right after n8n is ready. Do not use this line on a computer that other people reach over a network, and close port 5678 in the firewall.

### Wait until n8n is ready

After `docker run`, n8n runs its database migrations. The port answers well before they end, and a `docker exec n8n ...` command that starts during them runs the migrations a second time and can fail with `There was an error running database migrations` (a walk saw `SQLITE_ERROR: duplicate column name: identityId`), and then the workflows that you imported are missing. So before any `docker exec` command, wait until this prints `200`. Run it again every few seconds until it does. In a Command Prompt and in PowerShell, write `curl.exe`:

```
curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:5678/healthz/readiness
curl.exe -s -o NUL -w "%{http_code}" http://127.0.0.1:5678/healthz/readiness
```

The first line is for Linux, macOS and Git Bash, and the second for a Command Prompt and PowerShell. `docker logs n8n-lab` says `Editor is now accessible` when n8n is ready too.

Then open `http://localhost:5678` in a browser and fill in the form to make the owner account. The editor steps of this README need it. The `docker exec` commands do not.

## Why the relay exists

Lite listens on localhost only. It answers `400` to a request with any other `Host` header, such as `host.docker.internal`, which is the name a container uses for the host. The relay listens on `127.0.0.1:5151` inside the n8n container and passes each connection to Lite. So n8n calls `http://127.0.0.1:5151/`, and Lite sees a localhost `Host` header. Lite still asks for its token.

## First run

Every run of the morning check needs the run ledger, which is a table in a SQL Server (see "The run ledger"). A computer with no SQL Server stops at the second step of the workflow, "Ledger start failed", with the message `The ledger did not start the run: sqlcmd was not found on the PATH`, whatever the night and the window. This section gives a first run with no SQL Server, no Lite and no model login. It reads the recorded Lite of `engines/lite-replay`, and the two model steps answer from recorded answers. It ends with the real report of the recorded night.

The runner starts with `engines/step-runner/steps-no-server.json`, which is `engines/step-runner/steps.json` with two stubs: `morning-check-run-ledger` and `fix-test` run `engines/langgraph/tests/stub_step.py`. The report step `morning-check-write-report-with-ledger` runs `engines/morning-check/write_report.py`, which writes the same report with no ledger claim. So the run has no ledger row, the missed-run alarm has nothing to check, and the fix test is not run. Only a home with a fix test settings file (`~/.step-runner/fix-test.json`, from the full night) makes the night ask for an approval, and call `fix-test` for each approved request. The stub then answers `precondition` with the reason "this steps file has no fix test", so the report of the fixes says "No fix test ran a variant." and no query ran. For the real ledger, see "The run ledger".

The order below is the order of the sections that it names. Run each command from the root of the repository, in a terminal of its own where the text says so. The commands are for Linux and macOS, and Windows has its own lines.

1. Start the recorded Lite in the first terminal. It stays running. The port is `5151`, the port that the workflow calls (through the relay on Docker Desktop, and directly on Linux), so the workflow needs no change. Lite itself must not be running, because it uses that port. (`engines/lite-replay/README.md` starts the replay on `5161` and changes the endpoints in a copy of the workflow. This README uses `5151` so that no file is copied or changed.)

   ```
   python3 engines/lite-replay/lite_replay.py --port 5151
   ```

   On Windows, in a Command Prompt or in PowerShell, run `py -3.12 engines\lite-replay\lite_replay.py --port 5151`. The first line says the night, the number of tools and the address:

   ```
   lite-replay: night lab-night-1, 30 tools, listening on http://127.0.0.1:5151/ (test data only)
   ```

2. Make a runner config file outside the repository, with one command. It copies the runner's config to `~/n8n-first-run-config.json` and changes four keys in the copy. The runner starts `claude_command` from an empty folder, so the command gives it the full path of the repository, and both Python paths are full paths of the Python that runs this command. The replay accepts any token, but its token command must print one:

   ```
   python3 -c "import json,os,pathlib,sys;r=os.getcwd();c=json.loads(pathlib.Path('engines/step-runner/config.json').read_text());c.update(lite_mcp_url='http://127.0.0.1:5151/',lite_token_command=[sys.executable,'-c','print('+repr('lab-token-7')+')'],claude_command=[sys.executable,os.path.join(r,'engines','lite-replay','replay_claude.py')],model='replay');pathlib.Path(os.path.expanduser('~/n8n-first-run-config.json')).write_text(json.dumps(c,indent=2))"
   ```

   On Windows, start the command with `py -3.12 -c` in place of `python3 -c`. It works in a Command Prompt and in PowerShell, and `~` is your user folder there.

3. Make a folder for the stubs, then start the step runner in the second terminal with that config and the no-server steps file. The stubs read the environment variable `STUB_DIR`, which must name a folder that exists. With no `STUB_DIR`, the first stub step fails. The runner makes the key file `~/.step-runner/key` on its first start, and the credentials of step 6 need it. The PATH of this terminal must hold `openssl` (see "Start the runner"):

   ```
   mkdir -p ~/n8n-first-run-out
   STUB_DIR=~/n8n-first-run-out python3 engines/step-runner/step_runner.py --config ~/n8n-first-run-config.json --steps engines/step-runner/steps-no-server.json
   ```

   On Windows, `~` is not your user folder in the options of the runner: a Command Prompt passes it on unchanged, the runner finds no file of that name, and it stops at start with one line that names the path and a non-zero exit. So write `%USERPROFILE%` in a Command Prompt and `$env:USERPROFILE` in PowerShell. First put the folder of `openssl` on the PATH of this terminal. Git for Windows ships one in `C:\Program Files\Git\mingw64\bin`. In a Command Prompt, run:

   `set PATH=C:\Program Files\Git\mingw64\bin;%PATH%`

   In PowerShell, run:

   `$env:PATH = "C:\Program Files\Git\mingw64\bin;$env:PATH"`

   Then run these three lines one at a time, in a Command Prompt:

   ```
   mkdir "%USERPROFILE%\n8n-first-run-out"
   set STUB_DIR=%USERPROFILE%\n8n-first-run-out
   py -3.12 engines\step-runner\step_runner.py --config "%USERPROFILE%\n8n-first-run-config.json" --steps engines\step-runner\steps-no-server.json
   ```

   In PowerShell, run these three lines one at a time instead:

   ```
   mkdir $env:USERPROFILE\n8n-first-run-out
   $env:STUB_DIR = "$env:USERPROFILE\n8n-first-run-out"
   py -3.12 engines\step-runner\step_runner.py --config "$env:USERPROFILE\n8n-first-run-config.json" --steps engines\step-runner\steps-no-server.json
   ```

   Run the runner on a machine where no other account can run programs (see "Start it" in `engines/step-runner/README.md`). It prints one line to the error stream and stays running. It starts `step runner on http://127.0.0.1:5199/ in <the folder>, steps: ` and ends with `Key file: ` and the path of the key file. The list of steps holds `morning-check-run-ledger` and `morning-check-write-report-with-ledger`. A runner that has no `openssl` on the PATH writes one line that names the command and exits.

4. Install Docker and start the container (see "Install"), wait until it is ready, and make the owner account. Then check that the container reaches the runner (see "Start the runner"). On Linux, use the Linux `docker run` line, with the recorded Lite and the runner already running.

5. Make the webhook key file in a third terminal (see "The webhook key file").

6. Make the credentials in the editor (see "Make the two credentials" and "Check the connection to Lite"): `Step runner key` from the key file that step 3 made, `Morning check webhook key` from the webhook key file, `Lite MCP token`, which is of type Bearer Auth, with any value, such as `lab-token-7` (the replay takes any token), and `Approver key`, of type JWT Auth. Publishing in step 7 refuses a workflow with a missing credential, and the step "Wait for approval" names `Approver key`. The first run never reaches that step, so it never reads the value, but the credential must exist. Make it as "The approver key" says, with the public key of a throwaway pair from the two `openssl` commands of "Key setup" in `components/approval-gate/README.md`. Make the others in the editor under Credentials, Create credential, or as "Check the connection to Lite" says.

7. Load the workflow (see "Load it"): import it, choose the credentials in its steps, then publish it and restart the container.

8. Write the request of the recorded night. The replay holds one night, which ends at `2026-01-15T06:00:00Z`, and it answers a read only for that window. A call with no body takes the latest window that has passed, and the report of that window says `Servers: 5, collection healthy on 0` and lists every check under "Could not check", each with `no recording of get_collection_log` in its reason. It also stores a history of a later date than the recorded night, so a second run for the recorded night then says `History not updated: precondition` (see "The finding history"). So always send the window:

   ```
   echo '{"window_end": "2026-01-15T06:00:00Z"}' > ~/n8n-first-run-request.json
   ```

   On Windows, do not use `echo`. In a Command Prompt it keeps the single quotes in the file, and PowerShell 5.1 writes the file in UTF-16. Run this one line instead, in a Command Prompt or in PowerShell. It writes UTF-8, in your user folder:

   ```
   py -3.12 -c "import json,os,pathlib;pathlib.Path(os.path.expanduser('~/n8n-first-run-request.json')).write_text(json.dumps({'window_end':'2026-01-15T06:00:00Z'}),encoding='utf-8')"
   ```

9. Start the run:

   ```
   curl -X POST -H "@$HOME/.step-runner/webhook-header" -H 'Content-Type: application/json' -d "@$HOME/n8n-first-run-request.json" http://localhost:5678/webhook/morning-check
   ```

   On Windows, in a Command Prompt:

   ```
   curl.exe -X POST -H "@%USERPROFILE%\.step-runner\webhook-header" -H "Content-Type: application/json" -d "@%USERPROFILE%\n8n-first-run-request.json" http://localhost:5678/webhook/morning-check
   ```

   In PowerShell:

   ```
   curl.exe -X POST -H "@$env:USERPROFILE\.step-runner\webhook-header" -H "Content-Type: application/json" -d "@$env:USERPROFILE\n8n-first-run-request.json" http://localhost:5678/webhook/morning-check
   ```

The answer comes at once:

```
{"message":"Workflow was started"}
```

That says only that n8n took the call. The run takes from half a minute to a few minutes. Look at its result in the execution list of the editor, or with `tools/status.js` (see "Find the report"). A good run has the status `success`. The recorded night writes `engines/morning-check/reports/2026-01-15T06Z.md`, the text to read, and `2026-01-15T06Z.json`. The report holds the two findings of the night, `blocking-lab-b` and `cpu_regression-lab-a`, each with the verdict `numbers supported`, and lists `lab-d` under "Could not check". The ledger stub answered in place of SQL Server, so no ledger row exists, and the run did not wait for an approval, because that needs the settings file of the fix test (see "What you need"). A report already in that folder stops the write and changes nothing: to run the night again, see "Run it by webhook". With the ledger stub, a second run of the recorded night while its two files are still in the folder ends with the status `error` at "Report not written", because the file rule decides and there is no ledger claim to answer `already_done`. That is expected.

## Load the spike workflows

The spike workflows are not part of the first run, so skip this section until the morning check runs. Do it after "Make the two credentials", not before. Each spike webhook takes the credential `Morning check webhook key`, and `publish:workflow` refuses a workflow whose step names a credential that does not exist: on a first load each of the three `publish:workflow` lines fails with `Cannot publish workflow: Credential "Morning check webhook key" no longer exists. Update the node to use a different credential.` So run the `docker cp` and `import:workflow` lines, make the credential, choose it in the step "Start" of each of the three spike workflows (see below), and only then run the `unpublish:workflow`, `publish:workflow` and `restart` lines. If you ran them early, run the `publish:workflow` lines again after the credential is in place.

Run these commands from this folder, after the container is ready (see "Wait until n8n is ready"):

```
docker cp workflows n8n-lab:/tmp/spike-workflows
docker exec n8n-lab n8n import:workflow --separate --input=/tmp/spike-workflows
docker exec n8n-lab n8n unpublish:workflow --id=spkApproval00001
docker exec n8n-lab n8n unpublish:workflow --id=spkTimedWait0001
docker exec n8n-lab n8n unpublish:workflow --id=spkCrashStep0001
docker exec n8n-lab n8n publish:workflow --id=spkApproval00001
docker exec n8n-lab n8n publish:workflow --id=spkTimedWait0001
docker exec n8n-lab n8n publish:workflow --id=spkCrashStep0001
docker restart n8n-lab
```

A spike that you published before the webhook took the key keeps running as it was after a second import, and answers with no key. The three `unpublish:workflow` lines stop the old versions, and the restart after the `publish:workflow` lines makes n8n register the new ones. On a first load there is nothing to unpublish.

The commands work before anyone creates the n8n owner account. The editor needs the owner account (see "Install").

Each spike webhook takes the same header key as the webhook of the morning check, so that no other program on this computer can start a spike run (every run keeps its execution data). Make the credential `Morning check webhook key` first (see "Make the two credentials"). After the import, open the step "Start" of each of the three spike workflows in the editor and choose that credential in its Credential field, as for the Lite check below. Call a spike webhook only after that, with the key in a header file (see "The webhook key file").

If a production webhook answers `404` after `publish:workflow`, restart the container with `docker restart n8n-lab`. In one test, the running n8n registered the webhook only after a restart.

| Workflow | Start it with | What it does |
|---|---|---|
| `spike-approval.json` | `curl -H "@<the header file>" http://localhost:5678/webhook/spike-approval` | Records the resume URL, waits up to 3 minutes for a call to that URL, then sets `approved`. |
| `spike-timed-wait.json` | `curl -H "@<the header file>" http://localhost:5678/webhook/spike-timed-wait` | Waits 120 seconds, then sets `done`. |
| `spike-crash-step.json` | `curl -H "@<the header file>" http://localhost:5678/webhook/spike-crash-step` | Runs a Code step that sleeps 60 seconds, then sets `done`. |

The scripts in `tools/` read the n8n database without the editor. `tools/status.js` lists the newest runs and their status. `tools/nodes.js <run id>` lists the steps that one run completed. `tools/resumeurl.js <run id>` prints the resume URL that the approval workflow recorded. Copy them into the container and run them with the `node` of the container. The path to the SQLite module in the scripts is the path in the 2.50.7 image.

## Check the connection to Lite

The workflow `lite-mcp-check.json` calls the `list_servers` tool of Lite through the relay. It needs your Lite MCP token, and the token stays in the credential store of n8n.

1. Import and publish the workflow: `docker exec n8n-lab n8n import:workflow --input=/tmp/spike-workflows/lite-mcp-check.json`, then `docker exec n8n-lab n8n publish:workflow --id=liteMcpCheck0001`.
2. In the n8n editor, open the workflow "lab: Lite MCP check" and open the step "List servers from Lite".
3. In the field **Credential for Bearer Auth**, make a new credential named `Lite MCP token`. Paste your Lite MCP token into it and save it.
4. Open the step "Start" and choose the credential `Morning check webhook key` in its Credential field. The webhook takes the same key as the morning-check webhook (see "Make the two credentials"), so make that credential first.
5. Run `curl -H "@<the header file>" http://localhost:5678/webhook/lite-mcp-check` (see "The webhook key file"). The answer is the number of servers that Lite monitors, in the field `servers_listed`, and never the list. A Lite answer with no list of servers (an error status, or text that is not a list) gets `status` `error` and a `message` that holds only Lite's status word (`list_servers answered unavailable`, or `list_servers answered another status` when the status is not one of Lite's words), never Lite's own text of the answer and never a count. A call without the header, or with a wrong value, gets `403`.

If the token is wrong, the run fails with "Could not connect to your MCP server. Authentication failed."

A check that you published before the webhook took the morning-check key (it answered with no key) keeps running as it was after a second import. Replace it: run `docker exec n8n-lab n8n unpublish:workflow --id=liteMcpCheck0001` before the `publish:workflow` of step 1, then restart n8n, and do step 4 again if the step "Start" has no credential. A webhook that answers `404` in the first seconds after a restart is not registered yet, so try again.

## Run the morning check

`workflows/morning-check.json` is the morning check of `engines/morning-check/README.md` as one n8n workflow, "lab: morning check". n8n holds no logic of the check. It calls the steps of the runner in `engines/step-runner/`, calls Lite for the finding reads, and branches only on `continue` and on whether the report was written.

### What you need

- The n8n container from the first section, with the credential `Lite MCP token` (see "Check the connection to Lite").
- Two more credentials of type Header Auth (see "Make the two credentials"): `Step runner key` and `Morning check webhook key`. The approval wait needs a third, `Approver key`, of type JWT Auth (see "The approver key").
- Lite running, with its MCP server on. The runner reads the Lite token for the agent steps and the collection log step with the token command of `engines/step-runner/config.json`. n8n never sees the Anthropic API key or the sign-in of the Claude Code CLI, and the workflow file holds no token. The credential store of n8n does hold the Lite token (`Lite MCP token`), the key of the runner (`Step runner key`) and the webhook key (`Morning check webhook key`), so a backup of the n8n volume holds secrets and is kept as one.
- The Claude Code CLI, signed in on the host, for the investigation step.
- Docker (see "Install").
- The run ledger (`components/run-ledger`) installed in a SQL Server database, and the `ledger_*` settings of the runner config that name it (see "The run ledger"). Every run needs it, the recorded Lite and the recorded model too: without it the run stops at "Ledger start failed" with `sqlcmd was not found on the PATH`. A student with no SQL Server uses the steps file of "First run" instead, and the ledger is then not tested.
- `components/number-check`, which is on `main`.
- The settings file of the fix test, `fix_test.settings_file` of `engines/morning-check/config.json` (`~/.step-runner/fix-test.json`), which `build_approvals.py` reads (see `engines/morning-check/README.md`). Without it the two approval steps answer `precondition`, and the report says so under "Fixes waiting for approval".

### Make the two credentials

The export holds only the name of each credential and a placeholder id, never a value. Make both in the n8n editor (Credentials, then Create credential, type Header Auth), and never put a value in a file of the repository.

| Credential name | Placeholder id in the export | Header name | Value | Used by |
|---|---|---|---|---|
| `Step runner key` | `stepRunnerKey0001` | `X-Step-Runner-Key` | The content of `~/.step-runner/key` (`%USERPROFILE%\.step-runner\key` on Windows). The runner makes that file on its first start, so start the runner once before you make this credential (see "Start the runner" and "The key" in `engines/step-runner/README.md`). | The twenty HTTP Request steps that call the runner. Without it every call gets `401`. |
| `Morning check webhook key` | `morningCheckHook001` | `X-Morning-Check-Key` | The random value in the file `~/.step-runner/webhook-header`, after `X-Morning-Check-Key: ` (see "The webhook key file"). Use the value of that file and never one that you printed with another command, so that the credential and the file hold the same value. | The steps "Run by webhook" of the morning check, "Start" of the Lite check and "Start" of each of the three spike workflows. Without the header n8n starts no run. |

After the import, open each of these steps and choose the credential in its Credential field: the webhook step, "Run window", "Read collection log", "Map to gate input", "Gate", "Build findings", "Investigate", "Check input", "Number check", "Variants input", "Query variants", "Query variants check", "Build approvals", "Finding history", "Write report", "Start run", "Finish run", "Finish run, failed", "Decide", "Fix test" and "Write fix results". The seven MCP Client steps use the credential `Lite MCP token` the same way.

### The webhook key file

A key that stands in a command (`curl -H "X-Morning-Check-Key: <value>"`) can be read by another user of the same computer while the command runs. So `curl` reads the header from a file: `curl -H @<file>` takes the lines of the file as headers. The file holds one line, `X-Morning-Check-Key: <the value of the credential Morning check webhook key>`, and nobody but you may read it. The command makes the folder `~/.step-runner` when it is not there yet (the runner makes it on its first start, which comes later in this README) and makes the value, so that the value is never typed in a command. Copy the value from the file into the credential, and keep the file where you keep the key of the runner, `~/.step-runner/webhook-header`.

On Linux and macOS, `os.open` makes the file for its owner alone (mode 600):

```
python3 -c "import os, secrets; os.makedirs(os.path.expanduser('~/.step-runner'), exist_ok=True); fd = os.open(os.path.expanduser('~/.step-runner/webhook-header'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.write(fd, ('X-Morning-Check-Key: ' + secrets.token_urlsafe(32) + chr(10)).encode()); os.close(fd)"
```

On Windows, the same command, started with `py -3.12 -c`, makes the file, and the mode of `os.open` does not limit who reads it, so take every other user off it afterwards (in a Command Prompt, where `%USERNAME%` is you):

```
py -3.12 -c "import os, secrets; os.makedirs(os.path.expanduser('~/.step-runner'), exist_ok=True); fd = os.open(os.path.expanduser('~/.step-runner/webhook-header'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.write(fd, ('X-Morning-Check-Key: ' + secrets.token_urlsafe(32) + chr(10)).encode()); os.close(fd)"
icacls "%USERPROFILE%\.step-runner\webhook-header" /inheritance:r /grant:r "%USERNAME%:(F)"
```

Then `curl.exe -H "@%USERPROFILE%\.step-runner\webhook-header" ...` on Windows, and `curl -H "@$HOME/.step-runner/webhook-header" ...` on Linux and macOS. Quote the path, so that a space in your user folder does not split it. In PowerShell 5.1 write `curl.exe`, because a bare `curl` there is `Invoke-WebRequest`, and in PowerShell write the path as `"@$env:USERPROFILE\.step-runner\webhook-header"`. The `curl` lines further down that name `<the header file>` follow the same two rules. `O_EXCL` makes the command refuse to replace a file that is already there, so a key you made earlier is never overwritten: delete the file to make a new one, and change the credential to the new value.

### Load it

Start the runner first (see "Start the runner"), so that its key file exists, and make the credentials (see "Make the two credentials"). `publish:workflow` refuses a workflow whose step names a credential that does not exist, as it does for the spike workflows (see "Load the spike workflows"). Run these two commands from this folder, after the container is ready:

```
docker cp workflows/morning-check.json n8n-lab:/tmp/morning-check.json
docker exec n8n-lab n8n import:workflow --input=/tmp/morning-check.json
```

Then open each step that "Make the two credentials" lists in the editor, and choose its credential. Then run these three commands:

```
docker exec n8n-lab n8n publish:workflow --id=morningCheck0001
docker restart n8n-lab
docker exec -u root n8n-lab rm -f /tmp/morning-check.json
```

`publish:workflow` also needs the credential `Approver key`, because the step "Wait for approval" names it, so make it as "The approver key" says before you run the command. A publish with no `Approver key` says `Credentials "Approver key" no longer exist`, and then you make it and run the command again. The first run never reaches the approval wait, so it never reads the value.

A second import of a changed file leaves the old version running. Run `docker exec n8n-lab n8n unpublish:workflow --id=morningCheck0001` before the `publish:workflow`, and restart. A webhook that answers `404` in the first seconds after a restart is not registered yet, so try again.

Publishing does not start daily runs: the schedule step is saved switched off.

### Start the runner

From the root of the repository, with the Python of the host (`python3` on Linux and macOS, `py -3.12` on Windows). Start it once before you make the credentials, because it makes the key file `~/.step-runner/key` on its first start, and the credential `Step runner key` holds that value. The runner stays running, so use a terminal of its own:

```
python3 engines/step-runner/step_runner.py
```

On Windows, run `py -3.12 engines\step-runner\step_runner.py`. This is the runner with the real steps file, which needs the run ledger. For a computer with no SQL Server, start it as "First run" says.

The PATH of the shell that starts the runner must hold `openssl`, because the fix test and the resume check use it (#411). The runner refuses to start without it, and says so in one line. On Windows, Git ships one in its `mingw64\bin` folder (for example `C:\Program Files\Git\mingw64\bin`), and PowerShell does not have that folder on its PATH unless you add it.

Check that the container reaches it with `docker exec n8n-lab wget -O- http://host.docker.internal:5199/health`. The command sends no key, so that the key never stands on a command line, where another user of the same computer can read it while the command runs. The answer you want is a `401` (wget prints the status line of the refusal): the runner checks the Origin and the Host of a call first, and then answers a call with no key or a wrong key with `401`, so a `401` already shows that the container reaches the runner. A Host that the runner does not take gets a `400` and not a `401`. On Linux with host networking (see "Linux"), wget prints `wget: server returned error: HTTP/1.0 401 Unauthorized` for the same answer. A message that wget cannot connect means that the container does not reach the runner. On Linux without host networking, the message is `wget: bad address 'host.docker.internal:5199'` (the container has no such name) or `can't connect to remote host` with the address of the bridge (the runner listens on `127.0.0.1` only). The `401` holds no step names. The runner prints its steps in one line when it starts, so read that line to see that it has every step of the morning check. Stop the runner with Ctrl+C when you are done.

### Run it by webhook

```
curl -X POST -H "@<the header file>" http://localhost:5678/webhook/morning-check
```

With the recorded Lite (see "First run"), send the window of the recorded night with it. The command above has no body, so the window is the latest one that has passed, and the recorded Lite answers only for `2026-01-15T06:00:00Z`: every server is then "could not check", and the history that the run stores is dated later than the recorded night, so the run of the recorded night after it says `History not updated: precondition` (see "The finding history"). The line with the body is step 9 of "First run".

The webhook needs that header, so that a web page in a browser on this computer cannot start a run: every run reads Lite and starts one model run for each finding.

The answer, `{"message":"Workflow was started"}`, comes at once, before the run starts. It says that n8n took the call and nothing more, and a `curl` line can never see a run that failed. The result of the run is in the execution list of n8n (Executions in the editor, or `tools/status.js`), and the report is in the folder in "Find the report". The run takes from half a minute to a few minutes, because every investigation is one model run. The body is optional JSON that changes the settings of this run:

| Field | Default | Meaning |
|---|---|---|
| `window_hours` | `12` (`window_hours` of `engines/morning-check/config.json`) | Left out, or the same number as `window_hours` of `engines/morning-check/config.json`. Any other number is refused and the run stops at "Run window failed", because the run key comes from the window end only, and a window of another length would be filed under the key of the full night. |
| `window_end` | The latest window end that has passed | A window to run again, such as `2026-12-04T06:00:00Z`. It needs `Z` or an offset, must be at `window_end_hour_utc` of `engines/morning-check/config.json` on the hour, and must have passed. Any other time is refused and the run stops at "Run window failed". |
| `rerun` | Left out | A whole number from 1 to 9. It adds `:r<n>` to the effect key of the report write (`write-report:<run_key>:r<n>`), so a night whose two files you moved out can be written again. Any other value is refused by "Run window", so the run stops at "Run window failed" and has no ledger row. A number that an earlier rerun of the night already used writes nothing when its files are still in the folder, and when they are gone the step answers `error` and says to send a number not used yet, unless that rerun stopped with a report that differs, which leaves its number free to write again. See "The run ledger". |

The run key is made from the window, such as `2026-12-05T06Z`, and cannot be set. A report on disk is never replaced. A second run of the same window has the same report key and changes nothing on disk. With the real ledger (not the stub of "First run"), the ledger says so before the file rule does: the claim `write-report:<run_key>` is already finished, so "Write report" answers `already_done`, writes nothing and the report path stays the one of the first run. A quiet night gives the same report again (the `run_at` line is not compared), so `differs` is false and the run ends well. A second run of a night with findings still runs the investigations (the model money is spent before the write claim), and then "Write report" answers `already_done`. To run a night again, move its two files (`<run_key>.md` and `<run_key>.json`) out of the report folder first and call the webhook with `rerun` set. Without the move, a rerun that must write finds the files and the file rule of `write_report.py` decides: the same report is `already_written`, and a different write-up is `differs` and the run stops at "Report not written".

The collectors the gate checks are `expected_collectors` in `engines/morning-check/config.json`: the step "Run window" returns them and "Settings" copies them, so there is no second list in the workflow, and "Server rows" copies it from "Settings" for each server. The limit of 5 findings for each run is `max_findings` in `engines/morning-check/config.json`, and the cost limit of one investigation is in `components/investigation-step/limits.json`.

### Find the report

The report is `engines/morning-check/reports/<run_key>.md`, with the same data as `<run_key>.json`. The folder is not committed. The last step of a good run, "Report path", holds the path.

`docker exec n8n-lab node /tmp/n8n-tools/status.js` shows the newest runs. Copy `tools/` in first, from this folder, with `docker cp tools n8n-lab:/tmp/n8n-tools`. A run that could not write its report ends with the status `error` at the step "Report not written", and `tools/nodes.js <run id>` shows that. A run whose fixes report could not be written ends with the status `error` at "Fixes not written", after the report and the ledger run were done. A run that could write a report always does, also when a step failed or the runner refused it. The report then says so: a server that did not pass the gate is "could not check" for its three reads, a step that did not answer is "investigation failed" or "numbers not verified" with its text, and a finding whose number check stopped it is marked STOPPED. Nothing that failed is shown as a clean morning.

### Turn the schedule on

The step "Every day at 07:00 UTC" is saved switched off. To turn it on, open the workflow in the editor, switch the step on and save. Without the editor, remove the line `"disabled": true` from that step in `workflows/morning-check.json`, then load the file again as above, with the unpublish. The hour is UTC: the workflow is saved with the time zone UTC in its settings, so `GENERIC_TIMEZONE` does not move it. The window ends at `window_end_hour_utc` of `engines/morning-check/config.json` (6), so the trigger hour must stay after it. In a local zone the run could read the day before, or read one window twice or none when summer time changes. From then on, every day at 07:00 UTC the runner and Lite must be running, and each run spends model money: one investigation for each finding, at most 5.

### The run ledger

Each run is recorded in the run ledger, in the database named by `ledger_database` of the runner config. The wiring only sends fields and branches on `continue`. The mapping of the ledger's answers is in `engines/morning-check/ledger_step.py`.

- A constant Set step after each trigger, "Trigger, schedule" and "Trigger, webhook", sets `trigger`. "Run window" sends it with `$execution.id` and the webhook's `rerun`. It answers `ledger_run_key` (`n8n-<execution id>-<time of the run>`, so each run has its own key), `scheduled_for` (the latest `schedule_at_utc` of `engines/morning-check/config.json` for a schedule run, and null for a webhook run), `started_by` (`schedule` or `manual`) and `rerun`.
- The ledger needs `sqlcmd` and a SQL Server on every run, also with the recorded Lite and the recorded model. A computer with no `sqlcmd` on the PATH stops the run at "Ledger start failed" with `The ledger did not start the run: sqlcmd was not found on the PATH`, on every night and every window, because "Start run" is the second step of the workflow. To install the ledger, see `components/run-ledger/README.md` ("Install") and "The full night against a test instance" in `engines/langgraph/README.md`. For a computer with no SQL Server, "First run" starts the runner with `engines/step-runner/steps-no-server.json`, where the two ledger steps are stubs: nothing is recorded and the ledger is not tested.
- "Start run" calls `start_run` right after "Settings". "Run started?" branches on `continue`. A refused start, an error or a timeout of the ledger stops the run at "Ledger start failed", before any server is read and before any model money.
- "Write report" calls `morning-check-write-report-with-ledger`, which claims `write-report:<run_key>[:r<n>]` (the run key of the window, such as `2026-12-05T06Z`) with `begin_step`, writes only for `go`, and ends the claim with `finish_step`. `already_done` writes nothing and the report says so, when both files of the night are in the report folder. When they are not, the step answers `error` and the run stops at "Report not written" after "Finish run, failed". `in_progress` and any error write nothing and stop at "Report not written". The step always asks `begin_step` to take over a claim that is older than 600 s, so an old claim is taken over and the report is written, and `stale` comes back only when two calls race for the same old claim.
- "Finish run" calls `finish_run` after "Report path", as `succeeded` only when the answer of "Write report" has `findings_complete` true, and as `incomplete` otherwise, an answer without the field included (the findings have a gap, which the report says in its banner, or the history failed, which the report says in its history line, #418, #494). "Write report" sends `build` as the whole answer of "Build findings" (`$('Build findings').first().json`, with its `exit_code`), so a build whose answer did not go on (its `continue` the text `true` or 1, or exit code 1 with the output kept) is incomplete even when its status says `ok` (#431), while a clean night, `empty` with `continue` false at exit code 1, is complete. It reads the field from "Write report", because "Report path" keeps no other field. For a second run of a night that the first run already wrote, the step answers the field from the report on disk and not from this run's build. The ledger and the missed-run alarm then do not read a night with a gap as a clean one. When "Write report" did not go well, "Finish run, failed" calls it as `failed` and the run then stops at "Report not written". A run that fails before "Start run", at "Run window failed", has no ledger row. If the finish call itself fails, "Run not finished" stops the run and the row stays `running`, which the missed-run alarm reads as a run that did not end.
- The schedule step fires at `schedule_at_utc` and the workflow runs in UTC (`settings.timezone` is `UTC`), so the `scheduled_for` of a schedule run is the time the trigger meant. The alarm compares it with its own `daily_at`. The wiring test checks both.
- The settings are keys of the runner config (`ledger_server`, `ledger_database`, `ledger_login`, `ledger_password_command`, `ledger_sqlcmd`, see `engines/step-runner/README.md`). The repo file holds placeholders only. Start the runner with `--config <your file outside the repository>`, and the runner gives that path to every step in `STEP_RUNNER_CONFIG`. A SQL login needs a `sqlcmd` that takes the password from `SQLCMDPASSWORD`, which is the ODBC `sqlcmd` named in `ledger_sqlcmd` (a Go `sqlcmd` with a saved configuration did not, see `engines/morning-check/README.md`), and `engines/morning-check/ledger_login.sql` makes a login that is a member of `run_ledger_writer` only.
- To see a run, call `run_ledger_read_runs` for `morning-check`. A good run is `succeeded` with its `write-report` step `finished`.

### The finding history

The report says what is new, back, chronic or resolved since the last run. The wiring holds no logic: "Finding history" calls the runner step `morning-check-finding-history` (`engines/morning-check/finding_history_step.py`) with `window_end`, the servers and their gates, the output of "Build findings" and the investigations. Both "All investigations" and "No investigations" feed the Set step "Investigations list", which feeds it, and it feeds "Write report". No If step reads its answer, because a history that failed never stops the report: "Write report" passes the answer of the step as `history`, and the report says "History not updated" with the reasons when the status is not `ok` or `empty`.

- The node's answer replaces the item, so "Write report" no longer finds `investigations` in `$json`. The Set step "Investigations list" has one array field, `investigations` = `{{ $json.investigations }}`, and always runs, because both ways to it end in it. "Finding history" and "Write report" both read `$('Investigations list').first().json.investigations`, so no expression repeats the condition of "Any finding?" or reads a step that may not have run. When "Build findings" has `continue` true there is at least one finding, so the loop gives "All investigations" at least one item.
- The history is stored in `engines/morning-check/reports/history/morning-check.json` (the folder is not committed), with the file of the night before as `morning-check.json.bak`: a rerun of the same night leaves the `.bak` alone, even when its history differs from the first run. When the stored file is missing and a `.bak` is there, the step answers `precondition` (copy the `.bak` back, or delete it to start a new history). The key is the window, not the ledger run key, so a rerun of a night is a rerun. A rerun of a night older than the newest stored one is refused and stores nothing.
- The wait of the node (60 s) is longer than the limit of the runner for the step (30 s), which the wiring test checks for every step.

### How it is built

- Every call of a step is an HTTP Request step to the runner with "Never Error" and "On Error: continue", so a refusal or a stopped runner is an answer to read, not a stop of the workflow. Each one sends the header `X-Step-Runner-Key` from the credential `Step runner key`.
- The window comes from the runner step `morning-check-run-window`, called by the step "Run window" before "Settings". It reads the clock and the config, and answers the latest window end that has passed (at `window_end_hour_utc`, on the hour), `window_hours` and the run key. "Window set?" sends a refusal to "Run window failed", which stops the run. "Settings" copies the three values and the expected collectors, and sets `run_at` to now. `window_hours` is the one of the config, and any other is refused there. The time of the run is never the end of the window, so a rerun of the same night gets the same key.
- The runner allows one run of a step at a time and answers `429` to a second one. The HTTP Request step of this n8n version starts the requests for all its items at once, and its batch size only paces the starts when an interval is set. So each call that runs per item sits inside a "Loop Over Items" step with one item for each loop: the log reads, the gate, the investigations with the check of the numbers, and the agent step of the variants with its check.
- The MCP Client steps read `list_servers`, `get_collector_schedules` and the three finding reads (`get_blocked_process_reports`, `get_deadlocks` and `get_query_store_regressions`) for each server, over the window from the step "Settings". "Read Query Store" sends `full_text` true, because `build_approvals` makes no request for a query text that Lite cut. The reads of a server that did not pass the gate are skipped, and `build_findings` lists them as could not check.
- Two more MCP Client steps, "Read server config" (`get_server_config`) and "Read Query Store health" (`get_query_store_health`), read the control of each server that passed. They ask for the server only, because neither has a window. "Server record" passes both to "Build findings" with the paged collection logs of the server, which the step "Group reads by server" already holds. `build_findings` turns them into the control of `clean-result-control`, and an empty read counts as clean only when the check says so. Both answers name the server by its display name when it has one, so "Server rows" takes `display_name` of `list_servers` next to `server`, and the steps after it carry it to "Server record". "Server record" and "Server record, gate stopped" both take `server` and `display_name` from `$('Loop over servers').item.json`, as "Gate result" takes `server`, so the two names are of the server of the same pass. A test of the wiring pins the one source. The wiring holds no logic for this.
- The collection log is read by the runner step `morning-check-read-collection-log`, which pages. The MCP Client step cannot page.
- The one Code step, "Group reads by server", only moves the records of the loop into one object for each server. Every other mapping is a field expression in a Set step, and every decision is in a step of the runner. The branches are `Window set?` (the `continue` of the window step), `Servers listed?` (the list holds at least one server), `Gate passed?` (the `continue` of the gate), `Any finding?` and `Number check possible?` (the `continue` of the step before), `Any variants input?` (see "The approval branch"), `Any approval?`, `Answer came?` (the `headers` of the Wait's item, see "The approval branch"), `Resume?` (the `continue` of "Check resume"), `Any approved?`, `Report written?`, `Run started?`, `Run finished?` and `Fixes written?`.
- A gate output names no server, so the pairing is made by the wiring. In the step "Gate result", `server` is `$('Loop over servers').item.json.server`, the server of the same pass of the loop, and `gate` is the output of the step "Gate" that ran just before it in that pass (`$json.output ?? $json`). Nothing else feeds "Gate result", and a test of the wiring pins both fields. `build_findings` then gets one `{server, gate}` for each pass, and it checks the window of each gate output against the window of the run.
- If `list_servers` fails, or Lite lists no server, the report is still written, with one entry that says the server list could not be read or that Lite listed no servers. When `list_servers` answers an envelope (such as `unavailable`), the entry carries Lite's status word and its message. For an answer that Lite gave as JSON, that is the text of `read_servers` of LangGraph (#632). The class `Cn` follows the Unicode version of each runtime, so Node.js can leave raw a code point that Python escapes. A status that is not text, such as a list, an object, a number or a boolean, gives `list_servers has a status that is not text`. The word and the message get the escapes of the morning-check steps. Then the word is cut to 40 characters and the message to 200. Only the credential store of n8n holds the token of Lite, so no expression can hide it. So the cut leaves out whole a word that it would split, a run of printable ASCII with no space. A token then reaches `build_findings` whole. `build_findings` hides the token as it is, in any letter case, in its reasons. It does not hide the JSON or `%XX` forms of the token, which LangGraph hides (#648). The section "Collection health" of the report shows the entry as it is, so a token in Lite's text shows there. A night with no server to read is never the same as a quiet night.

### The approval branch

The first half of the approval branch sits after "Investigations list" and before "Finding history". It builds the approval requests and puts them in the report. The second half sits after "Run finished": it waits for a signed answer, judges it, runs the fix test and records the fixes. The wiring holds no logic: HTTP Request steps for the runner, Split Out, Loop Over Items and Aggregate steps, Set steps, If steps and one Wait step.

1. "Variants input" calls `morning-check-variants-input` with `build` (the answer of "Build findings"), `investigations` (the list of "Investigations list") and `run_key` (of "Settings"), the three inputs that `engines/morning-check/README.md` names.
2. "Any variants input?" branches on `continue` being true, as every other If does. `prepare` gives `continue` true only when `variants_inputs` holds at least one item, and a Split Out of an empty list gives no item, so the loop never gets an empty list. A night whose requests are all reused from an earlier run of the same night answers `continue` false (the reused requests are no input for the agent), takes the false way, and still reaches "Build approvals", which rebuilds those requests with the link of this run.
3. True: "Each variants input" splits `output.variants_inputs`, and "Loop over variants inputs" (batch size 1) gives one item to each pass. "Query variants" (`query-variants`) sends only that item, as the README of the component says: never `sources` and never the settings. "Query variants check" (`query-variants-check`) sends `{ input, output }`, the item of the pass and what the agent step wrote (the `output` of the runner's answer, or the answer itself when the runner refused, which the check reads as `error` or the word of the runner). "Variants check record" pairs the check with the finding of the same pass, the way "Gate result" pairs a gate with its server: `finding_id` is `$('Loop over variants inputs').item.json.finding_id` and `check` is `$json.output ?? $json`. The loop's done output goes to "All variants checks", which collects the records into `variants_records` the way "All investigations" collects the investigations.
4. False: nothing is asked of the agent.
5. Both ways end in the Set step "Variants checks", which always runs, as "Investigations list" does. Its field `variants_checks` maps the records to the object that `build_approvals` reads, `{ finding_id: the output of the check }`, and is `{}` on the false way. No Code step does this: it is one field expression.
6. "Build approvals" calls `morning-check-build-approvals` with the same three inputs as "Variants input", then `variants_checks`, `resume_url` and `now`. It runs on both ways, so that the report lists the `no_request` reasons of a night with no input too. `now` is the time of the call in UTC with `Z`, one clock for every request of the run.
7. "Write report" gets the answer of "Build approvals" as `approvals`, as it is. "Finding history" is fed by "Build approvals".

`resume_url` is `{{ $execution.resumeUrl }}`. The Wait step has no webhook suffix, so this is the exact link that the signer posts to, and `approval_gate` keeps it in each request.

The runner calls the agent step for at most 240 s (`timeout_seconds` of `query-variants`), so its HTTP step waits 270 s. A pass costs one model run, and there is one pass for each finding that gets an input, which only a CPU regression with a proposed fix can, so at most `max_findings` of them.

8. After "Finish run" and "Run finished?" (so a ledger that could not end the run never leads to a wait), "Any approval?" branches on `$('Build approvals').first().json.output?.continue` being true. The item that enters it is the one of "Run finished", so it names the step. False: "No approval to wait for" ends the run, and no decide step runs on a first night with no request and no report folder.
9. True: the Set step "Wait state" keeps one field, `waiting_for_approval`, and then "Wait for approval" waits. Every way into the Wait goes through "Wait state", the first entry and the way back after a refused answer. A wait that ran out gives back the item that entered it, so a clean item has no `headers`, and "Answer came?" below reads that as no answer. The item that comes back from a refused answer still holds the headers of the call, so "Wait state" drops them. The Wait resumes on a POST to the link, with authentication JWT and the credential `Approver key`, no webhook suffix. It ends at a specified time, the `wait_until` of "Build approvals" (`$('Build approvals').first().json.output.wait_until`): the `expires_at` of the requests plus 60 seconds, so a wait that nobody answered ends after the limit of every request and the decide step answers `expired` and not `waiting`. One fixed time for the whole wait is what lets the run go back into the Wait: a time interval would start again on each return, and a refused answer would move the end. The Wait answers through Respond to Webhook steps (`responseMode` "Using Respond to Webhook node"), so the signer shows what the caller gets. A call with no token, a wrong key or `alg: none` is refused by n8n and the run keeps waiting. When the end comes with no call, n8n continues with the item that entered the Wait.
10. The Wait checks the signature of the token against the `Approver key` credential and does not read its claims. A token of the right key whose `sub` is not the key owner (the approver typed `--approver` wrong), or a token of an earlier try of the run, ends the Wait, and the decide step then answers `invalid` and the night's requests can no longer be approved. So the answer goes through the check first. "Answer came?" branches on `$json.headers` being there, and not on `continue` like every other If: n8n's Wait has one output for both ways it ends, and the only mark of a call is the `headers` of the webhook item. False, the end came with no call: "Decide input, no answer" gives the decide step its `requests` of "Build approvals", `null` for `jwt_payload` and `authorization`, and `resume_check`: the `output` of the last run of "Check resume" when it ran (an earlier pass refused an answer), `null` when it did not, in one field expression with no Code step (#285). True: "Check resume" calls `approval-check-resume` with `authorization` (`$json.headers.authorization ?? null`), `body` (`$json.body ?? null`) and the `requests` of "Build approvals", the three keys the component takes (`components/approval-gate/README.md`, "Before the wait ends"). The component reads one token, the header's or with no header the body's, and refuses an answer whose body holds another token than its header, as on the other engines (#521). One difference stays: n8n parses a JSON body before "Check resume" sees it, and `JSON.parse` keeps the last of two equal keys, so a body that names `token` twice with the header's token last is acted on in n8n, with the header's verified token, while the component refuses the same raw text with "the body of the answer has a key more than once", as LangGraph does. The Wait checks the JWT of the header itself, so an answer with no header never leaves the Wait. Its HTTP step waits 60 seconds, over the 45 of the entry and is not retried. "Resume?" branches on the `continue` of the answer. True: "Answer the approver, accepted" (Respond to Webhook, HTTP 200), then "Decide input, signed": `requests` of "Build approvals", `jwt_payload` the `output.jwt_payload` of "Check resume" (the claims the component verified), and `authorization` the header of the latest run of the Wait, or with no header `Bearer ` and the token in its body (#521). False, whatever the reason (a refused claim, a `precondition` such as an unreadable settings file, a call that threw): "Answer the approver, refused" (Respond to Webhook, HTTP 403) gives a body of `status` and `reasons`, the `status` and `reasons` of "Check resume" or the error text of a call that threw, so the approver can tell a setup fault from a refused claim, and then goes back to "Wait state" and the Wait. The run keeps waiting until `wait_until`. The approver sees `HTTP 200` for an answer that counted. For one that did not, the signer shows `HTTP 403` and exits 1, and the approver can sign again before `wait_until`. Both Decide inputs feed "Decide". The claims come only from "Check resume", which gets them only from a signature it checked, and the token only from the `Authorization` header, or with no header from the body, which is the one token that "Check resume" read and verified. No other step after the Wait reads `body` or `query`, which the caller writes. A run of `approval_decide.py` on the no-answer input, for a request whose limit had passed, answered status `ok`, `continue` false and the outcome `expired` with the reasons `no signed answer came back` and `nobody answered before the request expired`, and for a request still inside its limit `waiting`. Neither is a `precondition`. When a `precondition` of "Check resume" kept the wait and it then ran out, the decide step gives its reasons as `resume_refused_precondition`, and the fixes report says that the answers were refused. That holds only when the `precondition` was the last call of the wait, because `resume_check` is the output of the last run of "Check resume". A later refused claim (status `ok`, `resume` false) or a later call that threw gives no key, and a runner call that timed out (`resume_check` null) gives no line, so the report reads the night as a silent approver, as it did before. A check that ends in `error`, or answers with no status, does give the key with its reasons (one of the step's own when it has none), as a `precondition` does (#494).
11. "Decide" calls `morning-check-approval-decide` with that item. "Decide input, no answer" gives it `wait_ran_out` (#576), which is whether the Wait ran (`$('Wait for approval').isExecuted`): the workflow's own end of the wait, never a field of a body, header or query. A request with no answer is then `expired` even when the clock of the decide step is more than 60 seconds behind the clock of n8n. "Decide input, signed" gives no such key. "Any approved?" branches on its `continue`. True: "Each approved" splits `output.approved`, and "Loop over approved" (batch size 1) gives each entry to "Fix test" (`fix-test`) as it is, the five keys and nothing else. "Fix test record" pairs the runner's answer with `$('Loop over approved').item.json.request_id`, and "All fix tests" collects the records as `fix_tests`.
12. Both ways end in the Set step "Fix tests" (`fix_tests`, or `[]` on the false way), which feeds "Write fix results". It calls `morning-check-write-report` (without the ledger, whose `write-report:<window key>` claim belongs to the report) in the `fixes` mode with the window, `resume_url`, `decide` (the answer of "Decide" as it is) and `fix_tests`. A rejected, expired or refused request is recorded there too. Its answer goes to the If "Fixes written?", which branches on `continue` being true. True: the Set step "Fixes written" ends the branch. False: the stop step "Fixes not written" ends the n8n run as failed, with the messages of the write (or the error of a call that threw), so a fixes report that could not be written shows as a failed run and not as a quiet success. The result of each fix test whose variants ran, or may have run, is in `<result_dir>/<run_key>.fix-<request_id>.json`. A fix test that stopped before its variants, or crashed, keeps no file. A fix test that the runner killed after its claim keeps an empty file. A rerun of the night does not call the fix test again for a request that has this file. Its decide step reads the file as used and answers `invalid`. If the write answered `differs`, the record on disk stays, because `write_report` never replaces a record. If the write answered `error`, no record is on disk. A rerun answers `error` again until you delete or move the file that its message names. After that, a rerun writes the record, and for each request whose fix test result is in the result folder (the decide step answers `invalid` for it, because the approval was used once) the record shows that stored result, `approved`, marked as read from an earlier run of the night. The result file does not name who approved the earlier run, so that entry has no approver and no answer time, and the record never shows the answer of the rerun as its approval. A stored file that cannot be used is not written as a result: the entry says why, with status `error`. "Write fix results" also sends `resume_url` (`$execution.resumeUrl`, as "Build approvals" does). When a second run of the night replaced the approval file while this run waited, the file holds the other run's link, and this run's write answers `precondition` and writes nothing: the record of the night belongs to the run that owns the file. No finish call comes between: the ledger ended the run as `succeeded` before the wait, and the fix test has already run and claimed its request.
13. "Write report" and "Write fix results" retry up to 3 times, 2 seconds apart, because a write killed between its two files is completed by the same call again (`engines/morning-check/README.md`, `write_report.py`). The README gives no values, so these are chosen here. The retry helps a call that dropped before the runner answered. A run-ledger claim of "Write report" that is still `in_progress` is not taken over for 600 seconds. No other call is retried, and the fix test least of all.

The runner kills the fix test at 345 seconds (`timeout_seconds` of `fix-test`). That is the 300 seconds that the fix test gives its one sqlcmd call by default, the 30 seconds of its signature check with openssl, and 15 seconds for start-up, the claim and the result file. A step killed after its claim leaves an approval that cannot be used again. "Fix test" waits 375 seconds. If you raise `timeout_seconds` in the settings file of the fix test, raise both. The entry has no `--settings`, so the fix test reads its default, `~/.step-runner/fix-test.json`, which is the `fix_test.settings_file` of `engines/morning-check/config.json` that the decide step reads. A test pins that the two name the same file.

### The approver key

Make the credential `Approver key` in the editor (Credentials, Create credential, type JWT Auth). Key type: PEM key. Algorithm: RS256. Public key: the content of `key.pub.pem` that the approver made (see "Key setup" in `components/approval-gate/README.md`). Private key: blank, so n8n can verify a token and cannot make one. Never HS256: that credential would hold the secret that signs. The export holds only the name and a placeholder id (`approverKey0001`), so open "Wait for approval" after the import and choose the credential. A credential set to HS256 or `none` passes every file test, so only a live run covers it.

The approver signs and posts with `python3 components/approval-gate/sign_approval.py <the approval file> --approver <the key owner>`. The path of the file is in the report, under "Fixes waiting for approval", with the exact line. The signer shows each request, asks for `approve`, `reject` or `skip`, signs an RS256 token with the passphrase-protected key, and POSTs it to the link of the wait with `Authorization: Bearer <token>`.

What the approval does not prove: that the key holder is the named person, that the person read the payload, and that the host is clean. n8n checks no `aud`, `iss` or `exp`, so any token from that key passes n8n, and `answer` checks them. The raw token stays in the run data of n8n, so treat the run data as sensitive (see "What this does not prove" in `components/approval-gate/README.md`). The fix test checks the token's signature again, and runs only on the copy as a login that cannot change data (`components/fix-test/README.md`).

### Test the wiring

```
python3 engines/n8n/tests/test_morning_check_workflow.py
```

It reads `workflows/morning-check.json` and `workflows/lite-mcp-check.json` as data and does not start n8n. For the Lite check it checks the Header Auth and the credential of the webhook, that the answer is the last step's output, that a Lite answer with a list of servers goes to "Count servers" and any other answer goes to "List not answered", and that each of those two Set steps has exactly the keys and parameters of the export (no `disabled`, no JSON mode, no `ignoreConversionErrors`, no `onError`). It checks that every runner step named in the workflow is in `engines/step-runner/steps.json`, that every call of the runner sends the key from the credential `Step runner key`, that the webhook has Header Auth, that the empty server list goes to "List servers failed", that a refused window stops the run, that the workflow runs in UTC with a trigger hour after the window end, that the collectors come from "Run window", that every If but "Servers listed?", "Any approval?" and "Answer came?" branches only on `continue` being `true`, that each of the five loops has batch size 1 and holds its per-item steps, and that every step is reached and every If has both branches. It also checks the ledger wiring: each trigger passes through its constant step ("Trigger, schedule" or "Trigger, webhook"), "Start run" comes right after "Settings" with a refusal going to "Ledger start failed", "Write report" calls the step with the ledger, a good report goes through "Finish run" as `succeeded`, a report that was not written goes through "Finish run, failed", the schedule time equals `schedule_at_utc`, and the workflow zone is `UTC`.

The approval branch has one case for each rule, and each case runs on the export and on copies of it with one planted defect (more than fifty, in the test): the two per-item calls are inside a Loop Over Items of batch size 1, the agent step gets only the item of its pass, each check is paired with the finding of its own pass, "Any variants input?" branches on `continue` alone, has both branches, and a night of reused requests only still reaches "Build approvals", "Build approvals" gets the inputs of "Variants input" plus the checks and runs on both branches, `resume_url` is `$execution.resumeUrl`, "Write report" gets `approvals` from "Build approvals", "Read Query Store" sends `full_text` true, and every call that sends one object writes each key once and spreads nothing into it (a second `approvals` after the first would win in JavaScript and hide a refusal of "Build approvals" from the report, so the test reads each body by its keys and compares the whole body for "Write report", "Build approvals" and "Variants input". It does not read a JavaScript comment or a template literal, so a body that holds `/*`, `//` or a backtick fails its case). Each plant must fail the case that names it.

The second half has its own cases, run on the export and on copies with one planted defect (more than one hundred and eighty, in the test): the only path to "Decide" runs through "Any approval?" true and the Wait, and a path that carries a token runs through "Check resume" and "Resume?" true, every way into the Wait runs through "Wait state" (which keeps exactly one field, and that field is not `headers`), the Wait is a POST with JWT authentication, the credential `Approver key`, no suffix, an end at the `wait_until` of "Build approvals" (not a time interval) and an answer through Respond to Webhook, "Answer came?" branches on `headers` being there and its true way goes to "Check resume" alone, "Check resume" sends the three keys of the step (`authorization`, `body` and `requests`) with a timeout over the entry's and no retry, "Resume?" branches on `continue`, the refused answer is a 403 whose body is the `status` and `reasons` of "Check resume" (or the error text of a call that threw) and leads back to "Wait state" alone, "Decide input, signed" reads the claims only from "Check resume" and no other step after the Wait reads `body` or `query` (the two steps "Check resume" and "Decide input, signed" are the exempt ones), "Fix test" is reached only through "Any approved?" true inside a loop of batch size 1 and gets its entry as it is, each fix test is paired with the request of its pass, "Write fix results" is reached from both branches and every path after the Wait goes through it, its answer goes to "Fixes written?" and a write that did not go well ends at the stop "Fixes not written", only the two report writes retry, no node but the schedule trigger has `disabled`, every call of the runner is a POST, none of the five stop nodes has `onError` or `continueOnFail`, each of the 33 nodes that the approval branch added is pinned whole, so a key added, removed or changed anywhere in it fails (only `id` and `position` are left out), and the `fix-test` entry of `steps.json` is pinned whole, has a limit of at least the sqlcmd limit plus the openssl limit plus 15 seconds, and reads the settings file that `config.json` names.

Two more cases need no plant list of the workflow. `TokenPlaces` runs the expressions of "Check resume" and "Decide input, signed" with `node` (the case is skipped, with a message, when `node` is not on the PATH) for the six places of a token in an answer, and checks that Decide gets exactly the token that the component's `answer_token` reads, never another. `WebhookKeys` checks that every step with a `webhookId` of every export under `workflows/` (a Webhook, a Form Trigger or any other trigger that opens a URL, but not a Wait, which only resumes a run) has Header Auth with the credential `Morning check webhook key`, or that its workflow is named in this README under the heading "Webhooks that stay unpublished" with its unpublish line. No export is named there today.

### Run the on-call flow

`workflows/oncall.json` is the on-call flow of `engines/oncall/README.md` as one n8n workflow, "lab: on-call" (#133, design #126). It makes the same calls in the same order as `engines/oncall/tests/flow_driver.py`: the list call of Lite for each family (the one MCP Client step, "List requests"), then the steps of the runner, with the run ledger from the claim on (`start_run` right after "Claim" answers `claimed`, `begin_step` for `submit:<request_id>` with the lease of 900 seconds and the takeover of a stale claim, `finish_step`, `finish_run`). It holds no logic of the flow: each If branches on `continue` of the step before it, except "Already succeeded?" (the `decision` of `start_run`), "Mapped?" (whether the step before gave a `gate_input`), "Gate passed?" (`continue` of the step "Gate", which is not the step before it), "Ledger answered?" (the `status` of `begin_step`), "Key freed?" (the three outcomes after which the report surely did not go: `submit_refused`, `submit_not_served` and `bad_input`) and "Investigation failed?" (the investigation stops the run only on `error`, `precondition` or no answer). One end differs from the driver: when the runner times the submit out (it answers 504), "Never Error" makes n8n read the body of the 504 as the answer of the step, so the run ends `step_failed`, sends `finish_run` failed and leaves the key begun, while `flow_driver.py` raises at that point and sends no `finish_run`. The export keeps its end, because the ledger takes `failed` while a step is started (R5), and the wiring test pins it.

- Triggers: the webhook "Run by webhook" (path `oncall`, Header Auth with the credential `Morning check webhook key`, a poll-now signal whose body is not read) and "Every minute", saved switched off, with `poll_minutes` of `engines/oncall/config.json`. "Settings" holds `families` and `max_brief_bytes` of that file (the wiring test pins both) and the run key `n8n:<execution id>`.
- The ledger calls go to the step `run-ledger`, which now also takes `begin_step` and `finish_step` for an effect key that the engine names (`engines/morning-check/ledger_step.py`: `step_name`, `effect_key`, `stale_after_seconds` and `take_over_stale`; `effect_key`, `attempt` and `step_status`). `begin_step` goes on only for the decision `go`. The end of a run is `finish_run` in the new form (`stop`, `report` null, `outcomes`), so the ledger step picks the word.
- A stop before the claim ends with no ledger call. After `start_run` answers `started`, `restarted` or `resumed`, every stop ends through "Run end" and "End run". The two stops at `start_run` (the run key already ended as succeeded, or a failed call) end with no `finish_run`, as in the driver. A `finish_step` that the ledger refuses ends the run `ledger_failed` and sends `finish_run` failed, and the step key stays started (#193).
- Test the wiring: `python3 engines/n8n/tests/test_oncall_workflow.py`. It runs the export offline (`tests/n8n_offline.py`: the nodes in the order of the connections, each expression evaluated by `node`) with the real steps, the replay of Lite and the recorded model, against the rows of `engines/oncall/tests/parity.json` and the reference driver, and plants 47 defects, one changed node each, that the named case must catch. The ledger bodies go through `run_ledger` of `ledger_step.py` itself (only the `sqlcmd` call is a reader of the T-SQL that calls the recording stub), so a body of the wrong type is refused as the step refuses it, and the static rules require every If to be one condition, "boolean is true", combinator `and`, strict types, because the offline run reads only its left value. The run key is the one difference of the fixture (`n8n:` for `step-runner:`), and a text field that holds JSON is compared as a document, because JavaScript writes `3.0` as `3`. A whole number past 2 to the power 53 does not survive n8n: it holds a JSON number as a double, so the fixed text that n8n sends to Lite for an answer of that size names the rounded number, which the agent never wrote (no number in the recorded answers comes near that size).
- Live run, 2026-12-10, n8n 2.50.7 in Docker on Windows, against a lab Lite with investigation tools on and `mcp_data_detail` `maskLiterals` (R11), the runner with the real steps and the run ledger. To repeat it: load the workflow as "Load it" says, with `oncall.json` in place of `morning-check.json` and the id `oncallFlow000001` for `publish:workflow`, and check in the export that the three credentials of this export (`Step runner key` and `Morning check webhook key`, both Header Auth, and `Lite MCP token`, Bearer Auth) kept their ids. They did, so no step needed a choice. Then make a route for one server with Agent investigation set to Investigate and no destination (Lite makes this setting only in the route dialog), hold a lock until a blocked session waits on it, and call the webhook once Lite lists an open `blocking` request. The webhook answers at once (`responseMode` is `onReceived`), so read the run in the execution list. What the run showed: it ended `success` after 42 node runs, with no step of the investigation. It listed, picked and claimed the request, started the ledger run (`n8n:<execution id>`, `succeeded`, one attempt), read the three collection logs, and went through "Report", "Write report" and "Begin submit". The ledger holds the step `submit:<request_id>` as `finished` with one attempt and the lease of 900 seconds. Lite held one report for the request (`needs_person`, agent `lab-oncall`, state `reported`), and the local copy was moved to its final files `<request_id>.md` and `.json`. That is the order of the `collector-gap` row of `parity.json` (the steps, and the ledger calls from `start_run` to `finish_run`). The gate did not pass because of a defect of this export that no offline case could show: in n8n 2.50.7 `$json.logs[i]?.output` read undefined inside the callback of `map` for every `i`, so "Lite to gate input" sent the fixed "log read gave no answer" text for all three logs and the gate answered `unavailable` ("could not check") although all three logs were read. The export now writes `($json.logs[i] ?? {}).output`, which returned the element in n8n 2.50.7 on a copy of the same data, and the wiring test rejects an index read followed by `?.` (`INDEX_THEN_OPTIONAL`). Lite's R11 masking also cut the fixed text of the report at the apostrophe of "agent's" (Lite read the text between two apostrophes as a literal), so the stored summary ends at `agent'?'`.
- Second live run, 2026-12-10, the same setup after the fix of the first run (main at 391cd33), with the workflow imported again from `oncall.json` (unpublish, import, publish, restart, as "Load it" says). The three credentials kept their ids. The route and the lock were made as above, and the webhook was called once, after Lite listed the open `blocking` request. A request that an earlier run left open is picked first (`pick` takes the oldest open request), so expire it, or let it expire, before you repeat the run. What the run showed: it ended `success` after 48 node runs, and "Run ended" had the outcome `submitted`. In order: "List requests", "Pick", "Claim", "Start run" (`started`, run key `n8n:<execution id>`), "Window", the three "Read collection log" runs, "Lite to gate input", "Gate", "To finding", "Investigation", "Check input", "Number check", "Report", "Write report", "Begin submit" (`go`, one attempt), "Submit" (Lite answered `reported`, the two files moved to `<request_id>.md` and `.json`), "Finish step, finished" and "End run". Every one of them answered `ok` with `continue` true, and no step of the stop branches ran. This is the order of the `submitted-report` row of `parity.json`, with the same ledger calls. The gate answered `collection healthy` for all three sources, so the `?? {}` change of the first run's defect holds in n8n 2.50.7 (the gate now sees the logs). "Investigation" ran the model and answered `ok` with the verdict `real` and a summary that names the blocked session pair, the held lock and the reports that it counted, and says that a person should confirm whether the lock was meant. "Number check" checked 27 numbers and had no unsupported one. The ledger holds the run as `succeeded` with one attempt, and the step `submit:<request_id>` as `finished` with one attempt and the lease of 900 seconds. Lite held one report for the request (verdict `real`, agent `lab-oncall`, state `reported`), whose summary is the agent's summary whole, and not the fixed closing text "The summary that the agent wrote is not sent. A person must look at this request." That text replaces the summary only when the gate, the number check or the check of the cited evidence fails (`components/investigation-report/README.md`), so this run did not use it, and the apostrophe cut of the first run was not tried again. No defect of the export showed. Still not run live: a gate that answers "could not check" with all logs read, a number check that refuses a number, the withheld summary, the 504 of a submit that the runner times out, a second run of the same request (`already_submitted`), the schedule trigger, and the approval branch of the morning check.

### Run the change review

`workflows/change-review.json` is the change review of `engines/change-review/README.md` as one n8n workflow, "lab: change review", id `changeReview0001` for `publish:workflow` (#147, part 8). It makes the calls of `run_flow` in `engines/change-review/tests/flow_driver.py` in the same order with the same bodies: the run window, the list call of Lite (the MCP Client step "List servers") and the server list, then for each server the read of the changes, the gate of the `server_config` log, `change-candidates`, and for each set the claim, the sample reads, the two gates (each log read in a loop, then `morning-check-lite-to-gate` and the gate), `change-samples`, the significance check, `change-verdict`, `change-note` and the note step. 118 nodes. It holds no logic of the review: each If branches on `continue` of the step before it, except the ones that read a word of the engine ("Run starts first?", "Set to work?", "Gates passed?", "Checks passed?"). The loops are Loop Over Items (the servers, the sets, and one log-read loop for each gate), and the state of the run travels in one field, `st`, that the two nodes that close a loop pass on.

- Triggers: the webhook "Run by webhook" (path `change-review`, Header Auth with the credential `Morning check webhook key`, a body with an optional `window_end` that ends the window of the run) and "Every hour", saved switched off, with the cron `0 * * * *`: the run window of the engine takes `scheduled_for` as the start of the hour of the run, so the schedule has to fire at the start of an hour. The other credentials are those of the on-call export (`Step runner key`, `Lite MCP token`). The workflow is saved inactive. Every runner call has Never Error (so the body of a 4xx or 5xx is read as the answer of the step), and the key of the run is `n8n:<execution id>`.
- The ledger calls go to `run-ledger`, in three forms that the driver also sends. CR2: `start_run` is sent once, after `change-candidates`, at the first server that has a set which is not `too_recent`. An hour with no change, with only `too_recent` sets or with an empty server list sends nothing, and a stop at the run window sends nothing. CR2b: a server that stops `changes_not_watched`, on any of its three paths (a candidates answer with a cut window or a late start, the read of the changes, a missing gate input), sends `start_run` and then `finish_run` with that stop, so the ledger holds a failed run. CR2c: every other failure before the first set (a status that is not `ok` or `empty`, a step with no output, a failed server list) does the same. `finish_run` is sent in the new form (`stop`, `report`, `outcomes`), so `run-ledger` picks the word by its one table, as the on-call export does, and a note that was not written, or a held set, ends the run failed.
- CR5, the trigger of the run window: "Settings" sets `trigger` to `schedule` when "Every hour" ran and `webhook` otherwise, and the body of the run window carries it, so `cr_run_window.py` answers `started_by` `schedule` and `scheduled_for` (the start of the hour) for a scheduled run and `manual` and null for the rest. `start_run` carries both, `scheduled_for` only when the run window gave one (the three nodes that send it: "Sets, start run", "Stop, start run" and "List stop, start run").
- Test the wiring: `python3 engines/n8n/tests/test_change_review_workflow.py`. It runs the export offline (`tests/n8n_offline.py`) with the real steps, the replay of Lite of `lab-change-1` and the recording ledger stub of the driver, and compares each of the 20 rows of `engines/change-review/tests/parity.json` whole: the calls, the notes, the run report, the ledger, the outcome, the run status and the run key. The rows are played from the webhook trigger, and the run window body is compared without its `trigger` field, the one allowed difference there (each run must have sent `webhook`). Three cases start at "Every hour" (one for each node that sends `start_run`), check that the run window answers `scheduled_for` as the start of an hour and `started_by` `schedule`, that the `start_run` that the ledger got carries both, and that the rest is the fixture's row. Two more cases are not rows of the fixture: a key that an earlier attempt left failed (the claim gives attempt 2, and the note step must send it to `finish_step`) and a claim that answers `bad_input` on a night with two sets (the run ends at the first set, as the driver does). The static rules are the ones of the on-call test. It plants 33 defects, one changed node each, that the named case must catch, and prints for each what caught it. The allowed differences are two: JavaScript writes `3.0` as `3`, so on five rows (the ones that carry measured figures to a step) the export is compared with the reference driver run live, every JSON text read as a document and 3 equal to 3.0, and the `trigger` field of the run window body. Two defects have no plant because no row can show them: a loop over the servers that ends after the first server (the rows have one server), and a `report` that `finish_run` carries or drops after a stop (a stop that is not `ok` or `empty` already gives `failed` in the table, whatever the report holds).
- The four steps that this export calls and that `steps.json` did not list, `change-candidates`, `change-samples`, `change-verdict` and `change-note`, are in `engines/step-runner/steps.json` and `steps-no-server.json` now, each with the command of the README of its component and 60 seconds (the driver's table). The export's calls of these four wait 90 seconds.
- Not run live yet: only the offline run has run this export. The expressions are evaluated by `node` as the on-call test does, and the shapes that the on-call live run showed to break in n8n 2.50.7 are avoided (an index read followed by `?.`, a Never Error left off, an If with more than one condition), but three things are read as the offline run reads them and have not met n8n: `$('Node').first()` inside the two loops, the Split Out of an array of objects, and `$('Every hour').isExecuted` for a trigger that did not start the run. A first live run should be a night with no change (it must send no ledger call), then one with a set to review.

### Not wired yet

The missed-run alarm is not in this workflow. It runs outside n8n as a SQL Agent job (`engines/sql-agent`), and its row for the morning check is turned on when the n8n schedule is. No report under today's key (`<run_key>.md` for the window that ended today at `window_end_hour_utc`) means that the check did not run or did not finish: a run that never started, "Run window failed" and "Report not written" all leave no new report, and only the execution list of n8n shows which. A run that never starts, for example because the container was down at 07:00, leaves nothing behind, and no person is asked to approve anything. Nothing here has run in n8n yet: a live run must prove the Wait with a real signed token, the timeout path and the fix test on the copy.

## What the spike found

The spike ran on 2026-12-05 with n8n 2.50.7 in Docker Desktop on Windows.

### 1. Can a step call the MCP server of Lite?

This is not proven from end to end yet. From inside the n8n container, Lite answers through the relay at `http://127.0.0.1:5151/`. Without a token, Lite answers `401`. Without the relay, Lite answers `400`, because the `Host` header is `host.docker.internal`.

n8n 2.50.7 has an MCP Client step and an MCP Client Tool for agent steps. The MCP Client step in `lite-mcp-check.json` connected to Lite over Streamable HTTP through the relay. With a placeholder token, the run failed, and n8n reported that authentication failed. With a real token, on 12-05, the run called `list_servers` and returned the five test servers of the Lite instance. The section "Check the connection to Lite" gives the steps.

### 2. Can the workflow pause until a person approves?

Yes. The Wait step with "resume on webhook call" holds the run in the `waiting` status. Each run gets its own resume URL with a signature. A call to the URL without the signature gets `401` and `{"error":"Invalid token"}`. A waiting run survived `docker restart`, and its resume URL worked after the restart. The run then finished.

Do not use the limit of the Wait step as a timeout for an approval. When the limit ends with no answer, n8n continues to the next step, the same as after an approval. In the test, a run with no answer reached the `Approved` step at the end of its 3-minute limit, and its status was `success`. An approval gate needs a check after the Wait step. The check lets the run continue only if the resume call carried an approval from a person.

### 3. What happens when the worker stops in the middle of a run?

The result depends on where the run is when the worker stops.

- A run in a Wait step survives. A run that waited 120 seconds survived `docker kill` and finished at its planned time. Another run stayed in `waiting` through two kills and two restarts.
- A run in the middle of a step does not survive. After `docker kill` during the 60-second Code step, n8n marked the run `crashed` at its next start. The error says "Workflow did not finish, possible out-of-memory issue", which is wrong about the cause. Nothing retried the run. The retry is a button in the editor, and the spike did not test it.

n8n does not finish a step that a crash stopped. So a step that changes something must be safe to run a second time, and the workflow needs a check that reports crashed runs.

### 4. How long does the install take?

The image download took 52 seconds (20:30:09 to 20:31:01 ET), and the image is 2.18 GB. n8n 2.50.7 needs Node.js 24 or later. The test computer had Node.js 22, so the lab uses Docker, not npm.

The first version of the spike ran the relay in a second container that used the network of `n8n-lab`. That relay stopped working after each restart of `n8n-lab`, and a call to `127.0.0.1:5151` got "connection refused" until the relay restarted. The relay now runs inside the n8n container. After `docker restart n8n-lab`, Lite answered `401` through the relay with no other step.
