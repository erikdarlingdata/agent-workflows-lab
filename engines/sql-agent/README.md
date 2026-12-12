# SQL Server Agent: the missed-run alarm

This folder runs the `missed-run-alarm` component from a SQL Server Agent job. The job asks the run ledger which scheduled runs happened, runs `components/missed-run-alarm/alarm.py` on the answer, and fails when the alarm has something to say. The job failure is the alarm. It does not go through the workflow engine that the job watches, so it is still there when that engine is down.

| File | What it is |
|---|---|
| `run_alarm.py` | The job step. It follows the "Use" section of `components/missed-run-alarm/README.md`. Python 3.10 or later, standard library only. |
| `install_missed_run_alarm.sql` | Makes the job, its hourly schedule, and optionally a proxy. Safe to run again. |
| `tests/test_run_alarm.py` | The test. `tests/host.py`, `tests/fake_sqlcmd.py` and `tests/fake_alarm.py` support it. |
| `tests/proxy_check_test.sql` | A live test of the proxy rights check. The `sql` job of CI runs it on SQL Server 2022 in a Linux container, and you can run it by hand on a test instance (see the proxy paragraph below). |
| `tests/install_stops_test.sql` | A live test of the job batch and the proxy login batch of the install script, with a throwaway login that plants a job or a schedule first. The `sql` job of CI runs it, and you can run it by hand on a test instance. |

## What must be on the host

The job step runs a program on the machine that runs SQL Server Agent. The install script cannot put these there:

- **Python 3.10 or later.** The SQL Server database engine does not need it, and the lab SQL Server 2022 host had none. Without Python the job fails on every run with "The process could not be created for step 1", and the failure is in the job history. That is a loud failure, but it is not a check. The silent all-users install of Python 3.13 on Windows Server 2016 (`python-3.13.17-amd64.exe /quiet InstallAllUsers=1 PrependPath=1 Include_test=0`) puts `python.exe` in `C:\Program Files\Python313`. That path, with its space, works as `python_path`, because the step quotes it. On that Windows version PowerShell 5.1 fails to download the installer from python.org (`Could not create SSL/TLS secure channel`) until you run `[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12` in the same session.
- **sqlcmd**, the ODBC version that ships with the SQL Server client tools. `run_alarm.py` calls it with `-E`, `-b`, `-x`, `-y 0`, `-f 65001`, `-l` and `-t`, and with `-U` when you set `sql_login`. `-x` keeps a `$(name)` in a workflow name from being read as a variable. `-y 0` keeps sqlcmd from cutting the JSON at 256 characters, and with it sqlcmd prints no header line. There is no `-h -1`: sqlcmd version 17.0.100.6 stops with "Sqlcmd: The -h and the -y 0 options are mutually exclusive" and exit code 1, so a call with both options fails every read. The ODBC Driver 17 build 15.0.4298.1 refuses the joined forms `-h-1` and `-y0` the same way, and refuses `-W` with `-y`. `-f 65001` makes the output UTF-8, so a workflow name with a letter outside ASCII reaches `alarm.py` as written. The job ran against a real sqlcmd of version 17.0.100.6 with exactly this set of options, and `alarm.py` read the empty answer of the ledger with no header line before it. A workflow name with a letter outside ASCII was not run against a real sqlcmd, and the job did not run with any other sqlcmd version. `run_alarm.py` starts sqlcmd with the step's environment minus every variable whose name starts with `SQLCMD`, then sets `SQLCMDPASSWORD` when you set `sql_login`. A host or job account with `SQLCMDHEADERS` set would make sqlcmd refuse every `-y 0` call, and `SQLCMDINI` would run a script before each read, so the step ignores them. Set `SQLCMDPASSWORD` and no other `SQLCMD` variable in the account's environment, because nothing else reaches sqlcmd.
- **A folder** that holds `run_alarm.py`, `alarm.py` (copied from `components/missed-run-alarm/`), `alarm-host.json` and `schedules.json`, and a subfolder `state` for the files that the job writes. Keep the two apart: the job writes each file as `<name>.tmp` and then replaces the file, so the account that runs it needs to make and delete files in the folder where they are. The `state` subfolder is the only place that account needs to modify.

The install script warns when `python_path` or `run_alarm.py` does not exist, and still makes the job, so the host can be finished after.

## Files in the folder

`alarm-host.json` holds the settings. A path that is not absolute is taken from the folder of this file. A setting that `run_alarm.py` does not know stops the check, so a misspelled limit is never ignored.

```json
{
  "server": "<server or server\\instance>",
  "database": "AgentWorkflowsLab",
  "state": "state\\state.json",
  "sent": "state\\sent.json",
  "input": "state\\input.json",
  "output": "state\\last-output.json",
  "log": "state\\alarm.log"
}
```

| Setting | Default | Meaning |
|---|---|---|
| `server` | none, required | The instance that holds the ledger. `localhost` works for the instance on the machine that runs the job. |
| `database` | `AgentWorkflowsLab` | The database that holds the ledger. |
| `sqlcmd` | `sqlcmd` | The program name, found on `PATH`, or a list that starts with the program. |
| `sql_login` | `null` | `null` uses Windows authentication (`-E`). A login name uses `-U`. sqlcmd reads the password from the environment variable `SQLCMDPASSWORD`, which `run_alarm.py` never copies to a command line. With `sql_login` set and `SQLCMDPASSWORD` missing or empty, the check stops with `precondition` before any call, because sqlcmd would stop to ask for a password on a console that is not there. |
| `schedules`, `state`, `sent`, `input`, `output`, `log` | `schedules.json`, `state.json`, `sent.json`, `input.json`, `last-output.json`, `alarm.log` | The files in "What the job keeps". The defaults put `state`, `sent`, `input`, `output` and `log` in the folder itself, which a proxy may only read (see "The proxy"). With a proxy, set those five to paths under `state\`, as in the example above, or each check stops with a `PermissionError`. `schedules` is only read, so it stays in the folder. |
| `alarm_script` | `alarm.py` | The path of `alarm.py`. |
| `python` | the Python that runs `run_alarm.py` | The Python that runs `alarm.py`. |
| `sqlcmd_login_seconds`, `sqlcmd_query_seconds` | 15, 30 | The `-l` and `-t` of every sqlcmd call. |
| `sqlcmd_grace_seconds` | 10 | Added to the two above for the limit on the whole sqlcmd process. |
| `alarm_timeout_seconds` | 60 | The limit on the `alarm.py` process. |
| `first_lookback_seconds` | 3600 | How far back the first check looks, when `state.json` does not exist yet. |

`schedules.json` is the list of schedules that the alarm judges against. A person keeps it by hand, on the host, because the alarm must not read it from the engine that it watches. It is a JSON list in the format of `components/missed-run-alarm/README.md`, and `enabled` is copied by hand:

```json
[
  {"workflow": "morning-check", "daily_at": ["07:00"], "utc_offset": "Z", "due_within_seconds": 3600, "enabled": true}
]
```

`due_within_seconds` of 3600 covers a morning check that runs five investigations of 400 seconds each. Until the workflow's trigger is on, set `enabled` to `false`, or set `paused_until`. Otherwise the alarm reports each morning as `missed`. With `enabled` `false` and no `paused_until`, the first check raises one `schedule_off` alarm and the job fails once. The checks after it print `REPEAT schedule_off` and exit 0, because `sent.json` holds it. With `paused_until` the alarm raises no `schedule_off` until that time.

## Install

1. Install Python 3.10 or later for all users on the host (the installer's default folder under `C:\Program Files` is writable by administrators only), and make the folder and the subfolder `state`. Step 2 locks them, and the four files are copied in after that. Do not put the folder or Python directly under a drive root such as `C:\`. A folder made there is open to every signed-in account on a default Windows 10 or 11 host.
2. Lock the folder, as an administrator, before the files are copied in and before the install script runs. The job runs whatever the files in the folder name, so an account that can change the folder or a file in it can change what the job runs. With `proxy_account` set to `none` that code runs as the SQL Server Agent service account, which is a member of sysadmin. Only the account that runs the job, SYSTEM and administrators may change anything here. Replace `<job account>` with the account that runs the step: the SQL Server Agent service account with `none`, or the proxy account. `*S-1-5-18` is SYSTEM and `*S-1-5-32-544` is Administrators, and a SID works on a Windows in any language.

```
icacls C:\ProgramData\AlarmHost /inheritance:r
icacls C:\ProgramData\AlarmHost /setowner "*S-1-5-32-544" /T
icacls C:\ProgramData\AlarmHost /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "<job account>:(OI)(CI)RX"
icacls C:\ProgramData\AlarmHost\state /grant "<job account>:(OI)(CI)M"
```

   On Linux, give the folder and the files to root and take write away from the group and from every account. No folder above the install may be writable by a group or every account either, unless it has the sticky bit and root owns it. Replace `<job account>` with the account that runs the step, and copy the files in after the folder is made:

```
chown root:root /opt/AlarmHost
chmod 755 /opt/AlarmHost
chown <job account> /opt/AlarmHost/state
chown root:root /opt/AlarmHost/run_alarm.py /opt/AlarmHost/alarm.py /opt/AlarmHost/alarm-host.json /opt/AlarmHost/schedules.json
chmod 644 /opt/AlarmHost/run_alarm.py /opt/AlarmHost/alarm.py /opt/AlarmHost/alarm-host.json /opt/AlarmHost/schedules.json
```

   `C:\ProgramData` is not safe by itself: a folder made there lets every signed-in account create files in it until `/inheritance:r` takes that off. Run `icacls C:\ProgramData\AlarmHost` to look at the result, and on a host that is already set up. The list holds SYSTEM, Administrators and the job account, and no `Users`, `Authenticated Users` or `Everyone`, and no other account with `(F)`, `(M)`, `(W)`, `(WD)` or `(AD)`. The job account may hold `(M)` on `state`. Copy the four files in after these commands, so that they inherit the rights. With `proxy_account` set to a proxy, the account has read on the folder and modify on `state` only, as "The proxy" says.
3. Install the run ledger in `AgentWorkflowsLab` (`components/run-ledger/install.sql`), if it is not there.
4. Run the install script in `AgentWorkflowsLab`, as a member of sysadmin. Only sysadmin can make a proxy, and the script makes `sa` the owner of the job. The script runs DDL in `AgentWorkflowsLab`, which fires any DDL trigger that a `db_owner` of that database made there, so a `db_owner` of the lab database counts as the installer. Keep that role to people you trust with `sa`.

With a proxy, use the PowerShell wrapper. It asks for the password when `proxy_password` is not set in the environment, refuses an empty answer with exit code 1, gives the password to sqlcmd only through the environment of the sqlcmd process, and exits with the exit code of sqlcmd:

```
powershell -NoProfile -ExecutionPolicy Bypass -File engines\sql-agent\install_missed_run_alarm.ps1 ^
    -Server <server> -PythonPath "C:\Program Files\Python312\python.exe" -AlarmFolder "C:\ProgramData\AlarmHost" -ProxyAccount "<DOMAIN\name>"
```

With `none` or `remove`, no password is needed, and the same wrapper or plain sqlcmd works. Use `none` only on a test instance. The ODBC sqlcmd (mssql-tools) stops with "scripting variable not defined" on a variable that is set nowhere, even when the batch that holds it does not run, so with that client give `proxy_password` any text in the environment first, with the `set` command of a command prompt (the wrapper does this itself, and the text is never used). The Go sqlcmd does not stop:

```
sqlcmd -S <server> -d AgentWorkflowsLab -E -b -i engines/sql-agent/install_missed_run_alarm.sql ^
    -v python_path="C:\Program Files\Python312\python.exe" alarm_folder="C:\ProgramData\AlarmHost" proxy_account="none"
```

A single quote in `python_path`, `alarm_folder` or `proxy_account` ends a string in the script early and stops the install with a bare syntax error. Double each single quote in those three values (`O'Brien` is written `O''Brien`), in `-v` and in the wrapper's `-PythonPath`, `-AlarmFolder` and `-ProxyAccount`. The fourth variable, `proxy_password`, is not doubled: the wrapper refuses a password with a single quote, and the script cannot take one.

Give `alarm_folder` without a trailing backslash. In a command prompt, `alarm_folder="C:\ProgramData\Alarm Host\"` ends in a backslash before the closing quote, and sqlcmd reads that quote as part of the value. The wrapper strips the trailing backslash itself.

The script stops with a message when SQL Server Agent is not running, when the instance has no CmdExec step type, when the database is not `AgentWorkflowsLab`, or when `dbo.run_ledger_read_runs` does not exist. It makes the job `missed-run-alarm` with one CmdExec step that runs `python -I run_alarm.py`, writes the step output to `job-output.txt` in the `state` subfolder, and sets the job to write a failure to the Windows Application log. `-I` keeps a file next to `run_alarm.py` from taking the place of a module of the standard library. The schedule runs every hour at minute 10. A rerun with the same values changes nothing, and an earlier run that stopped half way, with a job that has no step or no server, is finished by the next one. A rerun keeps the job history and whether the job is enabled, and prints a warning when the job or the schedule is disabled (the last row shows both flags). Before it changes anything the script stops, and takes over no job and attaches no schedule that it did not make, when a job named `missed-run-alarm` exists that is not owned by sa, has a step other than step 1, does not start at step 1 or deletes itself (50114), when a schedule named `missed-run-alarm hourly` exists that is not attached to the job `missed-run-alarm`, exists twice, is owned by a login that is not a member of sysadmin, or the job has a schedule of another name (50115), when `alarm_folder` makes the step output path (`alarm_folder` plus `\state\job-output.txt`) longer than the 200 characters that msdb keeps, counted in UTF-16 code units as msdb counts them (50117), when the proxy login exists but is disabled (50116: enable it or use another account, the script never enables a login), and when the login of `proxy_account` is not a Windows user (50120: a name with no domain that is also the name of a SQL login would otherwise have that SQL login's rights read, so write the account as `DOMAIN\user`). The job batch repeats the tests of the job and the schedule when it runs, several batches after the first checks, because a login with only a role in msdb can make a job or a schedule of these names in between. It reads the job once, by its name, and every later call to msdb in the batch takes the job by that id, so a job that is dropped and made again under the same name is not changed. An error inside a procedure of msdb ends the batch. It stops with 50118 when a job of this name exists that the script did not make (it changes nothing in it) and with 50119 when a schedule of this name exists that the job does not hold or that a login outside sysadmin owns. A rerun by another sysadmin passes: Agent gives a new schedule to the login that ran the script, and that login is a member of sysadmin. A schedule that is not attached to the job stops with 50115 whoever made it, and so does an attached one that a login outside sysadmin owns (an older version of this script attached a schedule without looking at its owner), and that includes one that an earlier run of this script made and then stopped before it attached it. Look at it in SQL Server Agent, then drop it or rename it (or, for a schedule of another name on the job, detach it from the job), and run the script again.

5. Start it once, and read the history:

```
EXECUTE msdb.dbo.sp_start_job @job_name = N'missed-run-alarm';
```

The history row of step 1 holds the lines that the step printed, and ends with `run_alarm: status=<word> alarms=<n> new=<n> exit=<code>`. Read `state\last-output.json` too: with a read that worked, `workflow_read_errors` in `state\input.json` holds `null` for each workflow. A step that prints `Sqlcmd:` or `The process could not be created` did not read the ledger, and the job failed on purpose.

### The proxy

With `proxy_account` set to `none`, the step runs as the SQL Server Agent service account. **That account is a member of sysadmin.** The alarm and every program it starts would have every right on the instance. Use `none` only on a test instance.

With `proxy_account` set to an existing Windows account, the script makes a credential and a proxy for it, lets the proxy run CmdExec steps, and gives the account's login `EXECUTE` on `dbo.run_ledger_read_runs` through the role `run_ledger_reader`. That role holds nothing else. The script stops when the account is a member of sysadmin or of any other server role, or holds CONTROL SERVER or any other server right that `public` does not hold (such as `IMPERSONATE ANY LOGIN`, which lets the account become a sysadmin login), or can impersonate any other login (`IMPERSONATE` or `CONTROL` on one login gives the same power), or holds `ALTER` on another login (the account could reset that login's password, so the same power again), or holds `ALTER`, `CONTROL` or `TAKE OWNERSHIP` on a user-defined server role (with `ALTER` the account can add itself to the role, with `TAKE OWNERSHIP` it can first take the role over with `ALTER AUTHORIZATION`, and a role can hold `CONTROL SERVER`), because a proxy would then protect nothing or give more than the alarm needs. It reads those rights by running as the account (`EXECUTE AS LOGIN`), so a right that comes through a Windows group is seen too. When it cannot run as the account, it stops with error 50112 and the account's name, and never goes on without the check. The usual cause is that SQL Server cannot read the Windows groups of the proxy account, for example on a domain it cannot reach, so `EXECUTE AS LOGIN` fails. Database roles of the account are not checked. A right on one securable of another kind (an endpoint, an availability group, a database) is not seen either, because the check reads server-class rights, the logins the account can impersonate and the user-defined server roles it can alter or own. The owner of an empty user-defined role counts too and the script stops, which is the safe direction. The two login tests read every kind of login, not only SQL, Windows and group logins: a login from a certificate or a key, and an external login such as a Microsoft Entra one, count too. The check passes the names of logins and roles to `HAS_PERMS_BY_NAME` through `QUOTENAME`, because a name with a dot in it answers 0 when it is not quoted, and an answer of NULL counts as a right and stops the script. When the script made the login of the account in this run and the check then stops (50108, 50110 or 50112), it drops that login again, so a refused account is not left with a login. A login that existed before the run is never dropped. The error 50110 names the rights it counted. A right that a right of `public` gives counts too: when `public` holds `VIEW SERVER STATE`, the rights that it gives (`VIEW SERVER PERFORMANCE STATE` and `VIEW SERVER SECURITY STATE` on SQL Server 2022) count for every account, so a plain account stops, and the names in the error say which rights did it. The script `tests/proxy_check_test.sql` runs the check batch on a test instance against throwaway logins: a plain login passes, and logins with `IMPERSONATE` on `sa`, `CONTROL` on `sa`, `ALTER`, `CONTROL` or `TAKE OWNERSHIP` on a server role that holds `CONTROL SERVER`, `ALTER` on a login made from a certificate, and `VIEW SERVER STATE` stop. It needs sysadmin, so run it on a test instance only, with `sqlcmd -S <server> -d master -E -b -i engines/sql-agent/tests/proxy_check_test.sql`. The last line it prints is `ALL CASES PASSED`. SQL makes each password and nothing prints it, and the script drops every login and role it made (they all start with `awl_pcheck_`), also when a check fails. `tests/test_run_alarm.py` reads the install script and the live script as text, and fails when an answer of the batch is not returned, not checked for NULL, or not part of the stop test, or when the live script's copy of the batch differs from the install script's. A second live script, `tests/install_stops_test.sql`, runs the job batch and the proxy login batch on a test instance, in `AgentWorkflowsLab`, as sysadmin. A throwaway login with only the msdb role `SQLAgentUserRole` makes a job or a schedule with the test names first, and the script checks that the job batch stops (50118, 50119) and leaves it unchanged, that a job replaced while the batch runs is not given to sa (50118), that a schedule the job holds but a login outside sysadmin owns stops (50119), that a plain install and a rerun both pass, and that a proxy account that is the name of a SQL login stops (50120) before any database user is made. It uses its own `awl_jtest_` names and drops them, and `tests/test_run_alarm.py` compares its copies with the install script. A rerun with a new `proxy_account` leaves the old account's database user in `run_ledger_reader`.

`proxy_account` is never empty: an empty identity is a syntax error in the credential batch. Use `none` for no proxy and `remove` to take the proxy off the step on purpose. `none` stops when the step already has a proxy, so a rerun of the example command does not move the step back to the Agent service account.

- The script never creates a Windows account. Make a low-rights local account first. It needs "Log on as a batch job", read access to the folder, and modify access to the subfolder `state` only. Leave the folder itself read-only for it.
- The password reaches the script through the environment of the sqlcmd process, never through `-v` or any other part of the command line: a value given with `-v` wins over the environment, so an empty one there becomes the secret. The script does not check that the password is set, because a check in the script puts the password in the text of its own statement (see "What shows the password" below). The check is a step before sqlcmd, and it is not optional: without it an empty or unset password reaches the credential, the install reports success, and every hourly run fails at the proxy logon, so the alarm is silent. The Go sqlcmd (v1.9.0) prints a warning and leaves the name of a variable that is set nowhere as its own text, and the credential would get that text as its secret, while the ODBC sqlcmd stops on it (a reviewer ran both). The wrapper was tested with a stand-in for sqlcmd that records its arguments and environment, not with either real client, and the command prompt check was not run at all, so run the install once on a test instance with the sqlcmd you use and read `sys.credentials` before you rely on it. `install_missed_run_alarm.ps1` is that step, and the documented way to install with a proxy: it takes `proxy_password` from the environment or asks for it with the input hidden, refuses an empty answer, and removes the variable from its own environment when sqlcmd ends (or puts back the value that was there). The password may not hold a single quote, and the wrapper refuses one.
- Without the wrapper, in a command prompt, set the variable with the `set` command and put a check on its own line before sqlcmd, so that the window closes before sqlcmd runs when the variable is not set (the refusal text closes with it): `if not defined proxy_password (echo Set proxy_password first & exit /b 1)`. Then run the sqlcmd command of step 4 with `proxy_account` set to the account and no `proxy_password` in it.
- **What shows the password.** The password is in one batch of the script, the one that holds `CREATE CREDENTIAL` or `ALTER CREDENTIAL`, and in no other batch, and the script never prints it. It is written there directly, not built in a string for `sp_executesql`, so the outer batch that sqlcmd sends holds nothing more. On a test instance, after two installs with a throwaway password (one that made the credential and one that changed it), these held no text with the password: the plan cache (`sys.dm_exec_cached_plans` with `sys.dm_exec_sql_text`), the query statistics (`sys.dm_exec_query_stats`) and Query Store (`sys.query_store_query_text`, with the capture mode set to `ALL` and the store flushed). Query Store did keep the text of the `IF EXISTS` that looks for the credential, with no secret in it. An Extended Events session on `sql_batch_completed` and `sql_statement_completed`, with the `sql_text` action, held no event with the password in it, for the install that made the credential and for the one that changed it. The batch has no test of the password: an earlier version compared it with an empty string in an `IF`, and the session held the password in the text of that statement and of the batch, so that check is now the step before sqlcmd. A trace was not tested. So run the install when no trace records batch text, or change the password of the account afterwards.
- A rerun with a new password updates the credential. A rerun with `proxy_account` set to `remove` takes the proxy off the step, and leaves the proxy and credential in place.

## What the job refuses

Before it reads anything but the config, which names the other files, the job looks at who can change `run_alarm.py`, the config file, `alarm.py` and the schedules file, at the folder that holds each of them and, on Linux, at every folder above it (#488). It reads each path as the file it really is, with every link followed, and it names that real path. The job runs and reads the paths it checked: it reads the config by its real path, takes the folder of each setting from it, and runs `alarm.py` and reads the schedules file by the real paths it checked, so a link that is changed after the check changes nothing. It is a setup check: it finds a weak install before anyone uses it, and it cannot stop an account that already changed `run_alarm.py`, because that file then runs no check. If an account other than the one that runs the job, SYSTEM and administrators can change one, the job runs nothing. It prints one `precondition` document that names each file or folder and the reason, for example `refusing to run, the folder: it can be changed by AU: C:\ProgramData\AlarmHost`, and exits 1, so the job fails and the history shows why. It writes no file in the folder and calls no sqlcmd. The reason comes before the path in each line, so a long path never cuts it.

- On Windows it reads the rights with `icacls /save` and counts a grant of any right that changes a file or folder: write, add a file or folder, delete, change the rights, take ownership, and the generic write and all rights. A grant for SYSTEM, Administrators, the built-in administrator account, domain admins, enterprise admins, Creator Owner (an entry that only gives rights to the account that makes a file inside a folder, trusted as an entry and never as an owner), the account that installs Windows updates (by its whole SID, so a SID that only begins with it counts), or the account that runs the job does not count. An OWNER RIGHTS entry stands for the owner. A deny entry is ignored, so a deny that hides a grant still refuses. When `icacls` is missing, fails, or prints a right the job does not know, the job refuses and says that the rights could not be read.
- On other systems it refuses a file or folder that its group or every account can write, or that an owner other than root and the running account owns. It reads the real file, its folder and every folder above that, up to the root, because an account that can write a folder can rename the install away and put its own in its place, and a rename into a folder needs write on that folder. A folder above the install that a group or every account can write passes only when it has the sticky bit and root or the running account owns it, as `/tmp` does. The folder that holds the files has no such exception.
- On Windows it reads the real file and the folder that holds it, and no folder above. The root of a drive lets every account add folders, so reading each parent would refuse every install. Keep the install folder under a parent that only administrators can change, as the default location does.
- A file that is not there is named as missing, with no line about rights.
- On Windows it reads the owner of each file and folder as well, by SID. The owner can change the rights of what it owns, so it must be the account that runs the job, SYSTEM, Administrators, the built-in administrator account, domain admins, enterprise admins or the account that installs Windows updates (by its whole SID), and the job refuses with `its owner <owner> is not trusted` for any other. An owner that Windows does not give is refused with `its owner could not be read`. Make Administrators the owner with `/setowner`, as in the install.
- It does not look at `python`, at `sqlcmd`, or at the folder `state`, which the job writes. Keep `python` and `sqlcmd` in folders that administrators alone can change.

Run only one live schedule for a workflow on one ledger. The alarm picks the runs of a workflow by its name, and the morning check names its runs `morning-check` in every engine, so two engines that both run the same schedule make each night look like two runs and raise `ran_twice`. If one of them stops, the alarm reads `ok` because the other one ran. Turn off the schedule of the engine that you are not using.

## What the job does

One check, in this order:

1. Read `check_from` from `state.json`, and take `read_started`, the time before the first call.
2. For each workflow in `schedules.json`, call `dbo.run_ledger_read_runs` with sqlcmd. `@window_start` is `check_from` minus the longest `due_within_seconds`, and `@window_end` is `read_started` plus one hour.
3. Take `as_of`, write `input.json` with `judge_until` set to `read_started`, and run `alarm.py` as its own process. A time is judged only when its deadline is at or before `judge_until`: a run that finished while the check was reading is not in the records, and the next check, which starts at `read_started`, judges that time with the run in the records.
4. Print one line for each alarm, save `last-output.json`, add a line to `alarm.log`, remember the alarms in `sent.json`, and only then set `check_from` to `read_started`.

A call that fails gives `workflow_read_errors` for that workflow. No sqlcmd, or a login that fails, gives `read_error`, and the calls stop. A failed read is never sent as `"runs": []`, which the alarm would read as a missed run for every time that is due. sqlcmd runs with `-y 0` so it does not cut the JSON. A value that is cut anyway does not parse, and is a failed read.

### The exit code

| Exit code | When |
|---|---|
| 0 | The period was judged, and the alarms, if any, were all raised by an earlier check. |
| 1 | An alarm that `sent.json` does not hold. Or any status other than `ok` or `empty`: the run records could not be read, the input or a setting is not valid, `alarm.py` crashed, timed out or broke its exit code contract, or a result file could not be saved. |

An alarm is held back by its `code`, `workflow` and `scheduled_for`. A `schedule_off` is raised once while the schedule stays off, and raised again when it is switched off after it was on. Delete its entry from `sent.json` to raise an alarm again.

### What the job keeps

| File | What it holds |
|---|---|
| `state.json` | `check_from` of the next check. It moves only after a check that judged the period and saved its result. A check that failed leaves it, so the next one judges the same times again. A missing file starts the period `first_lookback_seconds` back, and on a fresh install the runs from before that look-back are never judged, by design (a first check that fails before it saves its result does not move the start: the next one counts back from its own time). That start applies only when `alarm.log` holds no line of a check that judged a period (status `ok` or `empty`). When it does, the times between that check and a fresh lookback would never be judged, so the check stops with `precondition` and a person writes `check_from` by hand. The safe value is the `check_from` of the last `ok` or `empty` line of `alarm.log`: the next check judges that period again, and an alarm that `sent.json` holds shows as `REPEAT`. A line written by this version also holds `read_started`, the time that check began, and that value skips nothing and judges nothing twice. A line from an earlier version has no `read_started`, so use its `check_from`. The message names both. A file that cannot be read stops the check, and is never guessed. |
| `sent.json` | The alarms raised so far. |
| `input.json`, `last-output.json` | The input and the output of the last check. Run `python alarm.py input.json` to see what the alarm saw. |
| `alarm.log` | One line for each check: the time, the status, the number of alarms and new alarms, the exit code, `check_from` and `read_started`. A line from an earlier version has no `read_started`. |
| `job-output.txt` | The lines that the step printed, added to at each run. |

## Where the alarm shows

- The **job history** of `missed-run-alarm` in SQL Server Agent. A failed run shows the step output. The history keeps only the first part of a long output, so read `job-output.txt` and `last-output.json` for the rest. Each time is judged once, so the check after an alarm exits 0 and the last outcome of the job shows success again. Read the history, not the last outcome. By default Agent keeps 100 history rows for each job, and this job writes two for each run, so the history holds about 50 hourly runs, or two days. After that only the Application log, `alarm.log` and `job-output.txt` hold the alarm.
- The **Windows Application log** of the host. The job is set to write an entry when it fails.
- The files in the folder, as above.

Nothing is sent by mail. Mail needs an operator and a Database Mail profile, which a new instance does not have. Once they exist, set the job's `@notify_level_email = 2` with an operator, and the same failure mails someone. Do that as soon as Database Mail exists: an alarm that goes to no person is found late or not at all.

## If the host cannot run Python

Run the same script from the Windows Task Scheduler of another machine, for example the machine that runs the workflow engine. It runs when the engine is down, and not when that machine is off.

- Copy the folder, and set `server` to the instance.
- **The password.** Task Scheduler has no environment for one task, so a password put there ends up in plain text in a user environment variable or a `.cmd` file. Keep it out of plain text in one of two ways. Best: leave `sql_login` unset, run the task as a Windows account that has a login in `run_ledger_reader` only, and let sqlcmd use Windows authentication, so no password is in any file (a group managed service account has none to keep). Or, with a SQL login that is a member of `run_ledger_reader` only, put the password in a file that only the task's account can read, and let a wrapper `.cmd` read it into the environment of the one process: `set /p SQLCMDPASSWORD=<"<install folder>\state\sql-password.txt"` and then the python line below. Neither way was run in Task Scheduler here.
- Make a task that runs `python -I run_alarm.py --config alarm-host.json` every hour, from the folder.
- Both clocks matter: `read_started` and `as_of` come from the clock of the machine that runs the script, and the run times come from the SQL Server clock. In the Agent job they are the same clock. Keep the clock of the other machine within a second of the server's, or a stray run that started just before `read_started` can be missed by two checks.
- The task reports the exit code. A result of `0x1` is the alarm. The task itself sends nothing, so route the Task Scheduler failure through the path that your site already watches.

## What this does not catch

- The instance is down. SQL Server Agent and the ledger go down with it. Performance Monitor Lite shows the instance as offline.
- The Agent host, or the Windows account of the proxy, is gone. The job then fails or never starts, and a person must look at the Agent job history.
- A disabled job or schedule. It raises nothing, because nothing runs. Nothing reads `last-output.json` today. A morning check that you build could read `as_of` in it and report when it is more than two hours old. The file is on the Agent host, at the path of the `output` setting of `alarm-host.json`, so that check has to run there or reach that folder.
- A `schedules.json` that is out of date. It is copied by hand, so a schedule that was changed in the engine stays as it was written here.

## Test

```
python engines/sql-agent/tests/test_run_alarm.py
```

It runs each case on a test host with a fake sqlcmd and the real `alarm.py` or a fake one: a good read, an empty read with nothing due and with a due time, a failed call for one workflow, no sqlcmd, a login that fails, a query timeout, a cut JSON value, a result that is not an object or has the wrong status, a sqlcmd call that never ends, each way that `alarm.py` can break its contract, a missing or unreadable state, sent or schedules file, a bad config, a result that cannot be saved, a repeated alarm, the keys that hold an alarm back, a schedule switched off and on again, the joined runs of two workflows, the clock order, a sqlcmd on `PATH`, and the exit code of the script as a process. Each case pins the exact printed lines, the exit code, the files, and the sqlcmd arguments.

Then it plants 105 defects in `run_alarm.py`, 20 in the fake sqlcmd and 2 in the test host, one at a time. Each names the case that must catch it, for example "the next period starts at as_of, not at the time before the first call" and "an alarm that was raised before is raised again". The test fails when a case does not pass without its defect, or when a planted defect passes its case.
