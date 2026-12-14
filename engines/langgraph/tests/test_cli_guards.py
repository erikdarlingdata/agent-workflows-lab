"""Guards of the commands of morning_check.py: `python engines/langgraph/tests/test_cli_guards.py`.

The checkpoint file holds the night's Lite answers and the approver's raw token, Lite's answers and the approval file are
untrusted, and a command that fails ends in one `stopped` line, not a traceback. It starts the real step runner with the
test steps file and nights of tests/test_checkpoints.py (a temporary folder of its own), runs each command of
morning_check.py as a separate process, and prints one FLAG line for each case. It exits 1 if one fails:
- checkpoint-private: `run` makes a checkpoint file that is not there with mode 0600, under a umask of 022, and its
  journal files too when they are there; a file that is there, owned by this account and readable by others is not
  narrowed in place by any command (#87): `run` moves the night to a new file at 0600 with one warning, `state` leaves it
  as it is with one line on stderr, and a private one is left alone with no warning. Windows has no mode: there the case
  reads what `icacls /save` writes for the file (the user's entry, no inherited entry, and no account but the user,
  System, Administrators and Owner Rights).
- checkpoint-folder (Windows): a folder that gives Authenticated Users read is refused for `run` and `resume` with one
  `stopped` line that names a folder under your own profile, no file is made and no step runs; after the entry is removed
  the same folder runs. checkpoint-limit-failure (Windows): a new file that icacls cannot limit (icacls missing, no SID)
  is deleted and refused. sddl-readers: which entries of a folder's rights give its files to other readers (all systems),
  including the rights to change the rights and to take ownership, and the built-in Administrator account (LA, trusted);
  and which rights of a file count as limited to its user.
- checkpoint-not-a-file (POSIX): a 0755 folder given as --checkpoints to `state` and to `run` keeps its mode and the
  command stops with one line (the engine narrows a regular file only).
- checkpoint-existing-file: a checkpoint file that is there is limited to the user on Windows, for `run` and `resume`: a
  file moved from an open folder into a private one loses the entries it brought (Windows only, real icacls), and the same
  branch with a fake icacls and whoami and os.name set to nt on every system (the limit call, a refusal when it fails, no
  call for `state` or a folder, and a folder on drive D, whose name line starts with `D:`, read by its DACL line).
  The same branch also covers a file that is there with an entry of its own for another account (reset, limited, read back,
  and refused when the entry stays or the reset fails; a real icacls case on Windows), and a folder name with a line break
  of Unicode or no name (the DACL is the second line).
  The same fake branch covers the owner (a folder or file owned by another account, or by an owner that is not read, is
  refused; the user, System, Administrators and the built-in Administrator account are clear), a leaf name that starts at
  U+0100 or above (Cyrillic, CJK, emoji) for a folder and a file, and a read-back call of icacls that fails (refused before
  SQLite connects).
- checkpoint-new-file: `run` on a checkpoint file that is there gives the night a new file, moved over the old name. A
  handle opened on the old file earlier (POSIX, mode 0644) does not see a made-up token that `resume` writes later, and the
  token is in the file; on Windows an open handle makes the replace fail, and `run` is refused and writes nothing. A
  stopped night's -wal file is read into the copy, and a connection still open on the old file (its -wal name is still
  there), a side file that is still there and a move that fails are each a refusal that leaves the old file, no stray file,
  and a later write of the open connection at the name. A side file that stays gives a line that names the file and the
  step, and a failed move one that shows its type name. The POSIX branch (run on every system, with a wrapped os that answers
  name "posix"): a different file at the new file's name when the move comes (another account that can write the folder,
  played by the same user), and a file at the checkpoint name that reads as owned by another account after the move, are
  each refused with the old file's rows in place.
- checkpoint-folder-posix: `run` and `resume` refuse a folder that its group or others can write (0775, 0777 and 1777) or
  that another account owns, with one line and no file made, and go on in 0700, 0755 and 1755. `state` is not checked. Each
  is run with a wrapped os that reads the mode and owner (every system) and, on POSIX, with the real mode. The line names
  the step "set the folder to 0700" only for a folder that this user owns: not for another account's 0700 folder, and not
  for another account's 0775 folder (whose mode is the reason, as the mode is checked first).
- replay-window: a --lite-replay answer that names another hours_back than the call asked for, and a call for a server that
  a tool's map of servers does not hold, are `error` answers, and so is an answer that names another server than the call's
  (its server name or display name; a schedule answer names its server in `server_name`); a map of servers is a dict with a
  key that is a server of the file's own list_servers, and in a file with no list_servers rows, the kinds of its values
  decide (a listed file also refuses a dict of objects that name another server, #86);
  no answer of the recorded night of engines/lite-replay is one (replay-recorded-night, a second FLAG line of this case).
- lite-required: `run` and `resume` with neither --lite-url nor --lite-replay exit 2 with "give --lite-url or
  --lite-replay", run no step (no ledger run is started), and make no checkpoint file; `state` needs no Lite.
- approval-file-refused: `resume --approval` with a file that is not there, a folder, text that is not JSON, UTF-16 JSON,
  and JSON that is not an object (null, a list, a string, nested 100000 deep) prints one `stopped` line that names
  --approval and the error's type, exits 1, runs no step, prints no traceback and none of the file's text, and the
  thread still waits for approval. The same for a JSON object over 65536 bytes, one with an integer past 64 bits and one
  nested 300 and 253 levels deep (the serializer of the checkpoint refuses it). An endless file (/dev/zero, and a fake
  file on every system) is read to 65537 bytes and refused with `is over 65536 bytes`.
  lite-required also checks that a --lite-replay file that is not there, or holds JSON that is not an object, is one
  `stopped` line.
- request-file-refused: the same for `run --request`.
- checkpoint-in-repo (#267): `run`, `resume` and `state` with a --checkpoints path that resolves inside the repository (also
  one that reaches it through `..`) print one `stopped` line that says the file lives outside the repository, exit 1, run no
  step and make no file; a path outside it still runs.
- in-repo-before-token (#123, C98.1): a path inside the repository with a Lite token that the shape rule refuses gives the
  repository's line, not the token's; the same token with a path outside the repository gives the token's line.
- in-repo-symlink-loop (#123, C92.2): a --checkpoints path through a symlink loop is not a traceback (inside_repo answers
  False for a loop outside the repository, which the case makes, and `state`, `run` and `resume` print one `stopped` line and no
  traceback). The line depends on the Python: where
  resolve() raises for a loop (3.10 to 3.12, and Windows 3.13) it says "cannot be resolved" with the error type, and where it
  raises nothing (3.13 on POSIX) it is SQLite's "Checkpoint file not opened: OperationalError". The case tries resolve() itself
  and wants the line of the branch it took. SKIP, and a pass, where no symlink can be made.
- resolve-oserror (#123, C92.2): with Path.resolve made to raise OSError, inside_repo answers False and checkpoint_file raises
  CheckpointRefused whose line says "cannot be resolved (OSError)".
- checkpoint-folder-root (#123, C6.1): run as root, a root-owned folder that others can write (1777) is refused by its mode
  and the line does not say "set the folder to 0700".
- json-file-limits: a file of exactly 65536 bytes (LISTEN_BODY_MAX) is read, one byte more is refused, and UTF-8 with a
  byte order mark is read.
- answer-cap: Lite's answer of exactly LITE_ANSWER_MAX_BYTES bytes is read, and one byte more, or twice the cap, is an
  `error` answer that names the cap and none of the answer; a chunked answer is held to the same cap; a body shorter than
  its Content-Length is an `error` answer that says IncompleteRead; cap+1 bytes with no Content-Length and the connection
  held open end at once (a whole read would wait out the 60 s timeout), and an endless stream is read only to near the cap
  (a stub server on 127.0.0.1 sends each). The largest size passed to `read` while a small-chunked answer is read is
  at most 65536 (the response is wrapped to record it).
- checkpoint-resume-new-file (#87): `resume` of a checkpoint file that other accounts could read gives the night a new file
  before the token is written, so an early handle (POSIX) or a second name for the old file never holds it; a file that was
  private already is resumed in place, `state` never moves the file, and a move that is refused is one `stopped` line, no
  token and the old file as it was (still readable, so a second resume moves it and never writes in place). The Windows rows
  read the rights before any change; the POSIX branch also runs on Windows
  with a wrapped os; the real-mode rows on a mode of 0644 run on Linux and macOS only. A move that comes on the first read
  (and not on the connect) is one refusal too: the read comes before the compare (#145).
- checkpoint-lock (#107): `run` and `resume` hold the lock of the folder for all of checkpoint_file, so a command that is held
  inside the gap between its connect and its first read is not overtaken by another command's move; the wait for the lock
  ends at a deadline with one `stopped` line, `state` takes no lock, and the lock is free after each command. The Windows
  branch runs on every system with a fake msvcrt (no lock file in a refused folder, the first byte locked and let go), and a
  FIFO or a link at the folder name is refused at once (Linux and macOS only). A file that a `run` made is in WAL mode, with
  its -shm name, when checkpoint_file returns (checkpoint-resume-new-file), so a second `run` cannot move it.
"""

import errno
import http.server
import json
import os
import re
import sqlite3
import stat
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_checkpoints as c  # noqa: E402
import test_offline as t  # noqa: E402

MARKER = "marker-secret-text"
NO_LITE = "give --lite-url or --lite-replay"


def engine(d, port, *args, checkpoints, lite=None):
    """One command of morning_check.py. `lite` is the thread whose replay file is given, or None for no Lite flag.
    Gives (exit code, the last stdout line as JSON or {}, stdout, stderr)."""
    cmd = [sys.executable, str(t.ENGINE / "interpreter.py"), "--workflow", str(t.ROOT / "workflows" / "morning-check.json"), *args, "--checkpoints", str(checkpoints), "--runner",
           f"http://127.0.0.1:{port}", "--key-file", str(d / "key"), "--steps", str(d / "steps.json")]
    if lite:
        cmd += ["--lite-replay", str(d / f"lite-{lite}.json")]
    p = subprocess.run(cmd, cwd=t.ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        doc = json.loads(last)
    except ValueError:
        doc = {}
    return p.returncode, doc, p.stdout, p.stderr


def icacls_listing(path):
    """What `icacls` prints for a file or folder, as the runner's key file test reads it."""
    return subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout


def acl_diagnosis(label, path):
    """Prints what a Windows run needs to read a refusal of the folder check (and a failed checkpoint-private): the rights
    `icacls` lists for path, the DACL line `icacls /save` writes (the line windows_folder_reason reads), and the user's name and
    SID that whoami gives. The part of a SID that names the machine is cut. Nothing prints off Windows."""
    if os.name != "nt":
        return
    cut = re.compile(r"S-1-5-21-\d+-\d+-\d+")
    saved = lab_folder("acl-diagnosis-") / "acl.txt"
    subprocess.run(["icacls", str(path), "/save", str(saved)], capture_output=True)
    lines = saved.read_bytes().decode("utf-16-le", "replace").splitlines() if saved.exists() else []
    who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.strip()
    print(f"ACL {label}: user={os.environ.get('USERNAME')} whoami={cut.sub('S-1-5-21-*', who)}")
    print(f"ACL {label}: icacls={cut.sub('S-1-5-21-*', ' | '.join(icacls_listing(path).split()))[:700]}")
    print(f"ACL {label}: sddl={cut.sub('S-1-5-21-*', lines[1] if len(lines) > 1 else '(none)')[:700]}")


def windows_sid():
    """The SID of the account that runs this test (whoami /user)."""
    who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout
    return who.strip().strip('"').split('","')[-1]


def dacl_of(path):
    """The DACL line `icacls /save` writes for path (the line after its name line), or None."""
    saved = lab_folder("acl-dacl-") / "acl.txt"
    subprocess.run(["icacls", str(path), "/save", str(saved)], capture_output=True)
    lines = saved.read_bytes().decode("utf-16-le", "replace").splitlines() if saved.exists() else []
    return lines[1] if len(lines) > 1 and lines[1].startswith("D:") else None


# Accounts that already own the machine: System, Administrators, Owner Rights (the account that owns the file) and Creator
# Owner. A file made in a folder that Python 3.13 made with mode 0o700 (tempfile.mkdtemp does) keeps the first three as
# entries of its own after `icacls /inheritance:r`, because that folder's rights are not marked auto-inherited, so its files get
# copies that are not marked inherited (the hosted runner showed it, #38).
MACHINE_OWNERS = ("SY", "BA", "OW", "CO", "S-1-5-18", "S-1-5-32-544", "S-1-3-4", "S-1-3-0")


def file_limited(sddl, user_sid):
    """True when the DACL of a file (as icacls /save writes it) is limited to the user: it lists the user, it has no
    inherited entry, and every allow entry is the user's or one of MACHINE_OWNERS. The built-in Administrator account
    (RID 500) is written LA, and counts as the user only when the user is that account."""
    if sddl is None:
        return False
    me = {user_sid} | ({"LA"} if user_sid.endswith("-500") else set())
    trustees = []
    for body in re.findall(r"\(([^()]*)\)", sddl):
        parts = body.split(";")
        if len(parts) != 6:
            return False
        kind, flags, trustee = parts[0], parts[1], parts[5]
        if "ID" in [flags[i:i + 2] for i in range(0, len(flags), 2)]:
            return False
        if kind in ("A", "OA"):
            trustees.append(trustee)
    return any(t in me for t in trustees) and all(t in me or t in MACHINE_OWNERS for t in trustees)


def limited_to_user(path):
    """file_limited for the file at path, by what icacls says about it now."""
    return file_limited(dacl_of(path), windows_sid())


def private(d, port):
    """L1: a new checkpoint file is private to the account, and one that is there is made so."""
    path = d / "private.sqlite"
    old = os.umask(0o022)
    try:
        rc, st, _, err = engine(d, port, "run", "--thread", "cpa", "--request", str(d / "request-cpa.json"),
                                checkpoints=path, lite="cpa")
    finally:
        os.umask(old)
    ran = rc == 0 and st.get("next") == ["wait_for_approval"]
    # A file that cannot be made (its folder is not there) is the SQLite error it was before the file was made first.
    rc0, st0, _, err0 = engine(d, port, "run", "--thread", "cpg", "--request", str(d / "request-cpa.json"),
                               checkpoints=d / "no-folder" / "c.sqlite", lite="cpa")
    said = st0.get("stopped", "")
    cannot_make = (rc0 == 1 and said == "Checkpoint file not opened: OperationalError: unable to open database file"
                   and "Traceback" not in err0)
    if os.name == "nt":
        # The file is limited to this account by SID: no inherited entry, its own entry, and no other account but those
        # that own the machine (file_limited: the folder of Python 3.13's mkdtemp leaves System and Administrators entries
        # of their own on it, so the entry count is not one there). The folder check that covers the -wal and -shm files
        # is the checkpoint-folder case.
        limited = limited_to_user(path)
        ok = ran and path.exists() and limited and cannot_make
        print(f"FLAG checkpoint-private {'PASS' if ok else 'FAIL'}: run={ran} file={path.exists()} limited={limited} "
              f"cannot_make={cannot_make} stderr={err[-120:]!r} (Windows has no mode, so the rights icacls lists are checked)")
        if not ok:
            acl_diagnosis("file", path)
            acl_diagnosis("folder", d)
        return ok
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in d.glob("private.sqlite*")}
    new_private = ran and bool(modes) and all(m == 0o600 for m in modes.values())
    # SQLite removes the -wal and -shm files when the engine closes the file, so the glob above sees only the main file.
    # Here this process holds the connection in WAL mode, and the side files are there.
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    held = d / "held.sqlite"
    old = os.umask(0o022)
    try:
        conn = mc.checkpoint_file(held, "run")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        side = {p.name: stat.S_IMODE(p.stat().st_mode) for p in d.glob("held.sqlite*")}
        conn.close()
    finally:
        os.umask(old)
    side_private = len(side) > 1 and all(m == 0o600 for m in side.values())
    # #87: no command narrows a readable file in place. `run` on a file that is there and owned by this account, at 0640,
    # moves the night to a new file (another inode, mode 0600) with one warning on stderr, and `state` leaves a 0644 file
    # as it is (same inode, same mode) with one line on stderr that the next run or resume gives the night a new file.
    kept = d / "kept.sqlite"
    kept.write_bytes(b"")
    kept.chmod(0o640)
    kept_before = (kept.stat().st_dev, kept.stat().st_ino)
    old = os.umask(0o022)
    try:
        rc2, _, _, err2 = engine(d, port, "run", "--thread", "cpb", "--request", str(d / "request-cpb.json"),
                                 checkpoints=kept, lite="cpb")
    finally:
        os.umask(old)
    narrowed = (rc2 == 0 and stat.S_IMODE(kept.stat().st_mode) == 0o600
                and (kept.stat().st_dev, kept.stat().st_ino) != kept_before and err2.count("warning:") == 1
                and "new file" in err2 and "0600" not in err2)
    kept.chmod(0o644)
    kept_before = (kept.stat().st_dev, kept.stat().st_ino)
    rc3, st3, _, err3 = engine(d, port, "state", "--thread", "cpb", checkpoints=kept)
    narrowed_by_state = (rc3 == 0 and st3 != {} and stat.S_IMODE(kept.stat().st_mode) == 0o644
                         and (kept.stat().st_dev, kept.stat().st_ino) == kept_before and err3.count("warning:") == 1
                         and "next run or resume" in err3)
    # A file that is private already is left alone, with no warning.
    kept.chmod(0o600)
    rc4, _, _, err4 = engine(d, port, "state", "--thread", "cpb", checkpoints=kept)
    quiet = rc4 == 0 and "warning" not in err4
    ok = new_private and side_private and narrowed and narrowed_by_state and quiet and cannot_make
    print(f"FLAG checkpoint-private {'PASS' if ok else 'FAIL'}: run={ran} modes={ {k: oct(v) for k, v in modes.items()} } "
          f"held_open={ {k: oct(v) for k, v in side.items()} } readable_moved_by_run={narrowed} "
          f"readable_kept_by_state={narrowed_by_state} private_file_quiet={quiet} cannot_make={cannot_make}")
    return ok


def checkpoint_folder(d, port):
    """L5 (Windows): a folder that gives read, write or the change of rights to an account other than the user, System and
    Administrators is refused for `run` and `resume` with one `stopped` line before SQLite connects, and the same folder without the entry is not."""
    if os.name != "nt":
        print("FLAG checkpoint-folder PASS: skipped, the folder rule is Windows only (checkpoint-private has the mode check)")
        return True
    folder = d / "open-folder"
    folder.mkdir()
    # Authenticated Users, by SID, may read what is made in the folder: what a folder under a drive root hands out.
    grant = subprocess.run(["icacls", str(folder), "/grant", "*S-1-5-11:(OI)(CI)(R)"], capture_output=True)
    path = folder / "c.sqlite"
    before = len(t.calls(d))
    rc, st, out, err = engine(d, port, "run", "--thread", "cpf", "--request", str(d / "request-cpa.json"),
                              checkpoints=path, lite="cpa")
    said = st.get("stopped", "")
    refused_run = (rc == 1 and said.startswith("Checkpoint file not opened") and "your own profile" in said
                   and not path.exists() and "Traceback" not in err and len(out.strip().splitlines()) == 1)
    path.write_bytes(b"")
    rc2, st2, _, err2 = engine(d, port, "resume", "--thread", "cpa", checkpoints=path, lite="cpa")
    refused_resume = (rc2 == 1 and st2.get("stopped", "").startswith("Checkpoint file not opened")
                      and "your own profile" in st2.get("stopped", "") and "Traceback" not in err2)
    steps = t.steps_of(t.calls(d)[before:])
    path.unlink()
    subprocess.run(["icacls", str(folder), "/remove", "*S-1-5-11"], capture_output=True)
    rc3, st3, _, _ = engine(d, port, "run", "--thread", "cpf", "--request", str(d / "request-cpa.json"),
                            checkpoints=path, lite="cpa")
    control = rc3 == 0 and st3.get("next") == ["wait_for_approval"]
    ok = grant.returncode == 0 and refused_run and refused_resume and steps == [] and control
    print(f"FLAG checkpoint-folder {'PASS' if ok else 'FAIL'}: granted={grant.returncode == 0} run_refused={refused_run} "
          f"resume_refused={refused_resume} steps={steps} after_removing_the_entry_runs={control} stopped={said[:140]!r}")
    if not ok:
        acl_diagnosis("folder", folder)
    return ok


def not_a_file(d, port):
    """A folder given as --checkpoints (a slip such as `--checkpoints ~`) is left as it is: its mode stays, the files inside
    stay readable, and the command stops with one line from SQLite. Only a regular file is narrowed."""
    if os.name == "nt":
        print("FLAG checkpoint-not-a-file PASS: skipped, the mode of a folder is POSIX only")
        return True
    folder = d / "slip-folder"
    folder.mkdir()
    folder.chmod(0o755)
    (folder / "inside.txt").write_text("x")
    bad = []
    commands = [(("state", "--thread", "cpa"), None),
                (("run", "--thread", "cpf", "--request", str(d / "request-cpa.json")), "cpa")]
    for args, lite in commands:
        rc, st, out, err = engine(d, port, *args, checkpoints=folder, lite=lite)
        mode = stat.S_IMODE(folder.stat().st_mode)
        if not (rc == 1 and st.get("stopped", "").startswith("Checkpoint file not opened") and "Traceback" not in err
                and len(out.strip().splitlines()) == 1 and mode == 0o755 and "warning" not in err
                and (folder / "inside.txt").read_text() == "x"):
            bad.append(f"{args[0]}: rc={rc} mode={oct(mode)} stopped={st.get('stopped', '')[:80]!r} err={err[-60:]!r}")
    print(f"FLAG checkpoint-not-a-file {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:400]}")
    return not bad


# What a private folder lists and what a folder that gives Authenticated Users read lists, as icacls /save writes it.
FAKE_SID = "S-1-5-21-1-2-3-1001"
FAKE_PRIVATE = f"D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{FAKE_SID})"
FAKE_OPEN = f"D:AI(A;OICI;0x1200a9;;;AU)(A;OICI;FA;;;SY)(A;OICI;FA;;;{FAKE_SID})"


class FakeWindows:
    """whoami and icacls as Windows prints them, for the code of morning_check.py that calls them through `subprocess`. It
    writes `name` and then `sddl` for icacls /save, answers `limit_code` to the call that limits a file, and records each
    call as [program, argument, ...]."""

    def __init__(self, name="folder", sddl=FAKE_PRIVATE, limit_code=0, file_sddl=None, reset_works=True, reset_code=0,
                 save_code=0, folder_owner=FAKE_SID, file_owner=FAKE_SID):
        """icacls /save writes the leaf name of the object, as the real one does (an empty line for a drive root).
        `file_sddl` is the rights of a file that is there: an `icacls /save` of a path that is not a folder writes them until
        `icacls /reset` runs, which gives the file the folder's rights (`sddl`) when `reset_works`, and leaves them as they
        are when it does not. `reset_code` is what the reset answers. `save_code` is what an `icacls /save` of a path that is
        not a folder answers (the read-back of a file): when it is not 0 no file is written. `folder_owner` and `file_owner`
        are what `owner_of` gives for a folder and for a file, as windows_owner of morning_check would read them."""
        self.name, self.sddl, self.limit_code, self.calls = name, sddl, limit_code, []
        self.file_sddl, self.reset_works, self.reset_code = file_sddl, reset_works, reset_code
        self.save_code, self.folder_owner, self.file_owner = save_code, folder_owner, file_owner

    def owner_of(self, path):
        """windows_owner of morning_check, for the fake: the owner of a folder or of a file, as SDDL writes it."""
        return self.folder_owner if os.path.isdir(str(path)) else self.file_owner

    def run(self, args, **kw):
        program = os.path.basename(str(args[0]).replace("\\", "/")).lower()
        self.calls.append([program, *map(str, args[1:])])
        if program == "whoami.exe":
            return subprocess.CompletedProcess(args, 0, f'"host\\user","{FAKE_SID}"\r\n', "")
        if args[2] == "/save":
            of_file = not os.path.isdir(str(args[1]))
            if of_file and self.save_code != 0:
                return subprocess.CompletedProcess(args, self.save_code, b"", b"")
            sddl = self.file_sddl if self.file_sddl is not None and of_file else self.sddl
            Path(args[3]).write_bytes(f"{self.name}\r\n{sddl}\r\n\r\n".encode("utf-16-le"))
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args[2] == "/reset":
            if self.reset_code == 0 and self.reset_works:
                self.file_sddl = None
            return subprocess.CompletedProcess(args, self.reset_code, b"", b"")
        return subprocess.CompletedProcess(args, self.limit_code, b"", b"")

    def resets(self, path):
        """The calls that reset the rights of `path`."""
        return [c for c in self.calls if c[:3] == ["icacls.exe", str(path), "/reset"]]

    def limits(self, path):
        """The calls that limit `path` to the user."""
        return [c for c in self.calls if c[:2] == ["icacls.exe", str(path)] and "/inheritance:r" in c]


class NtOs:
    """The os module of morning_check with `name` set to nt, for a system that is not Windows: everything else is os."""
    name = "nt"

    def __getattr__(self, attr):
        return getattr(os, attr)


class RecordingSqlite:
    """The sqlite3 module of morning_check, with the first argument of each connect call kept in `seen`: a case that needs
    to show a refusal came before SQLite connected."""

    def __init__(self, seen):
        self.seen = seen

    def connect(self, *args, **kw):
        self.seen.append(args[0])
        return sqlite3.connect(*args, **kw)

    def __getattr__(self, attr):
        return getattr(sqlite3, attr)


def existing_file_fake(d):
    """N1: the Windows branch of checkpoint_file with a fake icacls and whoami, and os.name set to nt where the system is not
    Windows. A file that is there is limited to the user for `run` and `resume`, refused when that fails, left alone for
    `state` and for a path that is not a file, and the DACL of a folder on drive D is the line after its name line."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    real_subprocess, real_os, real_owner, real_sqlite = mc.subprocess, mc.os, mc.windows_owner, mc.sqlite3
    bad = []

    def open_with(fake, path, command, seen=None):
        """(what checkpoint_file gave: a connection or the exception) with `fake` for subprocess and for the owner read.
        With a list for `seen` each sqlite3.connect call of morning_check is appended to it."""
        mc.subprocess = types.SimpleNamespace(run=fake.run, SubprocessError=subprocess.SubprocessError)
        mc.windows_owner = fake.owner_of
        if seen is not None:
            mc.sqlite3 = RecordingSqlite(seen)
        if os.name != "nt":
            mc.os = NtOs()
        try:
            conn = mc.checkpoint_file(path, command)
            conn.close()
            return None
        except (mc.CheckpointRefused, sqlite3.Error) as e:
            return e
        finally:
            mc.subprocess, mc.os, mc.windows_owner, mc.sqlite3 = real_subprocess, real_os, real_owner, real_sqlite
    there = d / "fake-there.sqlite"
    there.write_bytes(b"")
    resolved = there.resolve()
    for command in ("run", "resume"):
        fake = FakeWindows()
        got = open_with(fake, there, command)
        if got is not None or len(fake.limits(resolved)) != 1 or f"*{FAKE_SID}:(F)" not in fake.limits(resolved)[0]:
            bad.append(f"{command}: got={got!r} limit_calls={len(fake.limits(resolved))}")
    fake = FakeWindows(limit_code=5)
    got = open_with(fake, there, "run")
    if not (isinstance(got, mc.CheckpointRefused) and "could not be limited to the current user" in str(got)
            and str(resolved) in str(got)):
        bad.append(f"icacls fails: got={got!r}")
    fake = FakeWindows()
    got = open_with(fake, there, "state")
    if got is not None or fake.calls:
        bad.append(f"state: got={got!r} calls={fake.calls}")
    folder = d / "fake-folder"
    folder.mkdir()
    fake = FakeWindows()
    got = open_with(fake, folder, "run")
    if not isinstance(got, sqlite3.Error) or fake.limits(folder.resolve()):
        bad.append(f"folder given: got={got!r} limit_calls={len(fake.limits(folder.resolve()))}")
    # The folder check: a name line that starts with D: is not the DACL, whether the folder is open or private.
    fresh = d / "fake-fresh.sqlite"
    fake = FakeWindows(name="D:\\folder", sddl=FAKE_OPEN)
    got = open_with(fake, fresh, "run")
    if not (isinstance(got, mc.CheckpointRefused) and "AU can read or change" in str(got)) or fresh.exists():
        bad.append(f"open folder on drive D: got={got!r} made={fresh.exists()}")
    # A folder that gives write and not read is refused too: a grantee of write can rewrite the pending approval state.
    fake = FakeWindows(sddl=f"D:AI(A;OICI;FW;;;BU)(A;OICI;FA;;;{FAKE_SID})")
    got = open_with(fake, fresh, "run")
    if not (isinstance(got, mc.CheckpointRefused) and "BU can read or change" in str(got)) or fresh.exists():
        bad.append(f"write-only folder: got={got!r} made={fresh.exists()}")
    fake = FakeWindows(name="D:\\folder", sddl=FAKE_PRIVATE)
    got = open_with(fake, fresh, "run")
    if got is not None or len(fake.limits(fresh.resolve())) != 1:
        bad.append(f"private folder on drive D: got={got!r}")
    # #38: a folder under the profile of the built-in Administrator account lists that account as LA. The file is made, and a
    # folder that also lists another account is still refused.
    mine = d / "fake-administrator.sqlite"
    fake = FakeWindows(sddl="D:(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;LA)")
    got = open_with(fake, mine, "run")
    if got is not None or len(fake.limits(mine.resolve())) != 1:
        bad.append(f"folder of the built-in administrator: got={got!r}")
    fake = FakeWindows(sddl="D:(A;OICI;FA;;;LA)(A;OICI;FR;;;BU)")
    got = open_with(fake, mine, "run")
    if not (isinstance(got, mc.CheckpointRefused) and "BU can read or change" in str(got)):
        bad.append(f"folder of the built-in administrator that also lists users: got={got!r}")
    # A file that is there with an entry of its own for another account (not an inherited one): the limit alone keeps it, so
    # the file's rights are reset first and read back after. Cleaned by the reset: opened, and the reset comes before the
    # limit. A reset that changes nothing: refused, with the account named. A reset that fails: refused, nothing limited.
    explicit = f"D:PAI(A;;FA;;;{FAKE_SID})(A;;0x1200a9;;;AU)"
    for command in ("run", "resume"):
        # #87: a `run` or a `resume` of such a file moves the night to a new file and leaves the old file's rights as they
        # are, so no reset or limit of the old file comes before the move (a limit before a refused move would make the next
        # resume see a private file and write the token in place); the new file is the one that is reset, limited and read
        # back (its failures are the same refusals, and the old file's rights stay for the next command to read).
        fake = FakeWindows(file_sddl=explicit)
        got = open_with(fake, there, command)
        order = [c[2] for c in fake.calls if c[:2] == ["icacls.exe", str(resolved)] and c[2] in ("/reset", "/inheritance:r")]
        if got is not None or order != []:
            bad.append(f"{command}, an entry of its own for another account, reset cleans it: got={got!r} order={order}")
        fake = FakeWindows(file_sddl=explicit, reset_works=False)
        got = open_with(fake, there, command)
        if not (isinstance(got, mc.CheckpointRefused) and "could not be limited to the current user" in str(got)
                and not fake.resets(resolved)):
            bad.append(f"{command}, an entry of its own for another account stays: got={got!r}")
        fake = FakeWindows(file_sddl=explicit, reset_code=5)
        got = open_with(fake, there, command)
        if not (isinstance(got, mc.CheckpointRefused) and not fake.limits(resolved) and not fake.resets(resolved)):
            bad.append(f"{command}, the reset fails: got={got!r} limit_calls={len(fake.limits(resolved))}")
    # A folder whose name holds a line break of Unicode (U+0085, U+2028) or no name at all (a drive root) is read: the DACL is
    # the second line, and only "\n" ends a line.
    for label, name in (("U+2028", "fo" + chr(0x2028) + "lder"), ("U+0085", "fo\u0085lder"), ("drive root", "")):
        fake = FakeWindows(name=name)
        got = open_with(fake, fresh, "run")
        if got is not None:
            bad.append(f"folder name {label}: got={got!r}")
        fresh.unlink(missing_ok=True)
    # A leaf name that starts at U+0100 or above is read: the encoding of the read-back is told from the bytes as a whole, not
    # from the first character of the name line. Each name is that of the folder (a new file) and of the file (one that is
    # there). Real icacls /save writes the name line in UTF-16-LE with no byte order mark: a name that starts with U+0141 is the
    # bytes 41 01 6f 00, one that starts with U+043D U+043E is 3d 04 3e 04, and one that starts with U+4E2D U+6587 is
    # 2d 4e 87 65. A CJK name of 40 characters has no zero byte in its first 64 bytes.
    names = {"Polish": chr(0x141) + "odz", "Cyrillic": "".join(map(chr, (0x43d, 0x43e, 0x432, 0x430, 0x44f))),
             "CJK": chr(0x4e2d) + chr(0x6587), "long CJK": chr(0x4e2d) * 40, "emoji": chr(0x1f4be) + "x"}
    for label, name in names.items():
        fake = FakeWindows(name=name)
        got = open_with(fake, fresh, "run")
        if got is not None or len(fake.limits(fresh.resolve())) != 1:
            bad.append(f"folder name {label}: got={got!r}")
        fresh.unlink(missing_ok=True)
        fake = FakeWindows(name=name)
        got = open_with(fake, there, "run")
        if got is not None or len(fake.limits(resolved)) != 1:
            bad.append(f"file name {label}: got={got!r}")
    # The owner of the folder is read: another account, or an owner that cannot be read, refuses the folder before a file is made.
    for label, owner in (("another account", "S-1-5-21-9-9-9-1002"), ("not readable", None), ("Users", "BU")):
        fake = FakeWindows(folder_owner=owner)
        got = open_with(fake, fresh, "run")
        if not (isinstance(got, mc.CheckpointRefused) and ("owns it" in str(got) or "owner could not be read" in str(got))
                and "your own profile" in str(got)) or fresh.exists():
            bad.append(f"folder owned by {label}: got={got!r} made={fresh.exists()}")
    # The owner of a file that is there, and of the new file read back after the limit, is read too.
    for label, owner in (("another account", "S-1-5-21-9-9-9-1002"), ("not readable", None)):
        seen = []
        fake = FakeWindows(file_owner=owner)
        before = there.read_bytes()
        got = open_with(fake, there, "run", seen)
        # #87: an owner that is another account makes the file readable, so `run` refuses it by its owner (as `resume` does)
        # and does not try to limit it, with the file and its rights as they were.
        if not (isinstance(got, mc.CheckpointRefused) and ("owns it" in str(got) or "owner could not be read" in str(got))
                and "could not be limited" not in str(got) and not fake.limits(resolved)) or seen \
                or there.read_bytes() != before:
            bad.append(f"file owned by {label}: got={got!r} connects={len(seen)}")
        got = open_with(FakeWindows(file_owner=owner), fresh, "run", seen)
        if not (isinstance(got, mc.CheckpointRefused) and "could not be limited" in str(got)) or seen or fresh.exists():
            bad.append(f"new file owned by {label}: got={got!r} made={fresh.exists()} connects={len(seen)}")
    # The read-back call of a file fails (icacls /save answers 5): the file is refused before SQLite connects, and a new file
    # is deleted. The folder's own /save works, so only the third call of the limit fails.
    for command in ("run", "resume"):
        seen = []
        before = there.read_bytes()
        fake = FakeWindows(save_code=5)
        got = open_with(fake, there, command, seen)
        if not (isinstance(got, mc.CheckpointRefused) and "could not be limited to the current user" in str(got)) or seen \
                or there.read_bytes() != before or not any(c[2] == "/save" for c in fake.calls if c[1] == str(resolved)):
            bad.append(f"{command}, the read-back fails: got={got!r} connects={len(seen)}")
    seen = []
    got = open_with(FakeWindows(save_code=5), fresh, "run", seen)
    if not (isinstance(got, mc.CheckpointRefused) and "could not be limited" in str(got)) or seen or fresh.exists():
        bad.append(f"new file, the read-back fails: got={got!r} made={fresh.exists()} connects={len(seen)}")
    print(f"FLAG checkpoint-existing-file-fake {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:500]}")
    return not bad


def existing_file_windows(d, port):
    """N1 (Windows): a checkpoint file moved on the same volume from a folder that gives Authenticated Users read into a
    private folder keeps the entries it had there. `run` and `resume` limit it to the user: no inherited entry, one entry."""
    if os.name != "nt":
        print("FLAG checkpoint-existing-file PASS: skipped, the real icacls case is Windows only (the fake case ran)")
        return True
    open_folder, private_folder = d / "moved-from-open", d / "moved-to-private"
    open_folder.mkdir()
    private_folder.mkdir()
    grant = subprocess.run(["icacls", str(open_folder), "/grant", "*S-1-5-11:(OI)(CI)(R)"], capture_output=True)
    bad = []
    for command, args, lite in (("run", ("run", "--thread", "cpm", "--request", str(d / "request-cpa.json")), "cpa"),
                                ("resume", ("resume", "--thread", "cpa"), "cpa")):
        made = open_folder / f"{command}.sqlite"
        made.write_bytes(b"")
        moved = private_folder / f"{command}.sqlite"
        os.replace(made, moved)
        before = icacls_listing(moved)
        rc, st, _, err = engine(d, port, *args, checkpoints=moved, lite=lite)
        brought = "(I)" in before
        limited = limited_to_user(moved)
        if command == "run":
            went = rc == 0 and st.get("next") == ["wait_for_approval"]
        else:
            # An empty file holds no thread, so `resume` stops after the file is limited, with its own line.
            went = rc == 1 and st.get("stopped", "").startswith("Not resumed") and "Traceback" not in err
        if not (brought and limited and went):
            bad.append(f"{command}: brought_entries={brought} limited={limited} went={went} stopped={st.get('stopped', '')[:80]!r}")
    # An entry of the file's own for Authenticated Users (not inherited): `run` leaves the file with no such entry.
    explicit = private_folder / "explicit.sqlite"
    explicit.write_bytes(b"")
    own = subprocess.run(["icacls", str(explicit), "/grant", "*S-1-5-11:(R)"], capture_output=True)
    rc, st, _, err = engine(d, port, "run", "--thread", "cpx", "--request", str(d / "request-cpa.json"),
                            checkpoints=explicit, lite="cpa")
    if not (own.returncode == 0 and limited_to_user(explicit) and rc == 0 and st.get("next") == ["wait_for_approval"]):
        bad.append(f"own entry: granted={own.returncode == 0} limited={limited_to_user(explicit)} rc={rc} "
                   f"stopped={st.get('stopped', '')[:80]!r}")
        moved = explicit
    ok = grant.returncode == 0 and not bad
    print(f"FLAG checkpoint-existing-file {'PASS' if ok else 'FAIL'}: granted={grant.returncode == 0} failed={json.dumps(bad)[:400]}")
    if not ok:
        acl_diagnosis("moved file", moved)
        acl_diagnosis("folder", private_folder)
    return ok


class FailingMove:
    """The os module of morning_check with a replace that always fails, for a move that cannot be made: all else is os."""

    def replace(self, *args):
        raise PermissionError("the move is refused")

    def __getattr__(self, attr):
        return getattr(os, attr)


# What the line of a side file that stays says (SideFileStays.HINT): the other process and where it usually comes from, the
# step while it runs, a -shm that can go when no process has the file open, a -wal that never goes (it can hold the last rows
# of a stopped night, #103), and the file this account cannot write, given write for the owner (chmod u+w) so the next run
# folds the -wal in. Not 0600 (N1 of the review of #97): that narrows a file that others can read in place, where the
# engine moves such a night to a new file instead.
SIDE_STEP_WORDS = ("Another process has the old file open", "`resume --listen`",
                   "stop that process and run again", "do not delete the side file while it runs",
                   "no process has the file open, a -shm can be deleted", "a -wal is never deleted",
                   "last rows of a stopped night", "mode 0400",
                   "give this account write on it (chmod u+w, not chmod 0600) so the next run folds it in")
# The old wording, which told the user to delete any side file when no process had the file open: it loses a stopped
# night's rows when the side file is a -wal (#103), and the step that sets a readable file to 0600 in place (N1 of the
# review of #97).
SIDE_OLD_WORDS = ("the side file is left over from an earlier run and can be deleted", "set the file to 0600")


class WalNameStays:
    """The os module of morning_check where only the -wal name of a file is there after the copy: os.path.lexists says
    yes for a name that ends in -wal, no for one that ends in -shm, and answers as os does for any other. All else is os."""

    class path:
        @staticmethod
        def lexists(name):
            name = str(name)
            return name.endswith("-wal") or (not name.endswith("-shm") and os.path.lexists(name))

        def __getattr__(self, attr):
            return getattr(os.path, attr)

    path = path()

    def __getattr__(self, attr):
        return getattr(os, attr)


class PosixOs:
    """The os module of morning_check as a POSIX system answers it, on every system: name "posix", a geteuid (uid 0 on
    Windows, where stat has no owner), and a folder that stat reads as `folder_mode` (0700 unless a case says other) owned by
    `folder_uid` (this user unless a case says other), so the POSIX branches of checkpoint_file and new_night_file run where
    the lab machine and the Windows job have no second account. All else is os."""

    name = "posix"

    def __init__(self, folder_mode=0o700, folder_uid=None):
        self.folder_mode = folder_mode
        self.folder_uid = folder_uid

    def own_uid(self):
        return os.geteuid() if hasattr(os, "geteuid") else 0

    def geteuid(self):
        return self.own_uid()

    def stat(self, path, *args, **kwargs):
        info = os.stat(path, *args, **kwargs)
        if not stat.S_ISDIR(info.st_mode):
            return info
        fields = list(info)
        fields[0] = stat.S_IFDIR | self.folder_mode
        fields[4] = self.own_uid() if self.folder_uid is None else self.folder_uid
        return os.stat_result(fields)

    def __getattr__(self, attr):
        return getattr(os, attr)


class SwapNewFile(PosixOs):
    """Standing in for another account that can write the folder (CI has no second account, so the same user plays it). At
    the first lstat or replace of a name that ends in .new, whichever the code under test calls first (so the code before
    the check is hit too), the new file is moved aside and a different file is made at the name."""

    def __init__(self, aside):
        super().__init__()
        self.aside = aside
        self.swapped = False

    def swap(self, name):
        if not self.swapped and str(name).endswith(".new"):
            self.swapped = True
            os.rename(name, self.aside)
            Path(name).write_bytes(b"made-by-the-other-account")

    def lstat(self, name, *args, **kwargs):
        self.swap(name)
        return os.lstat(name, *args, **kwargs)

    def replace(self, src, dst):
        self.swap(src)
        return os.replace(src, dst)


class ReusedInode(PosixOs):
    """Standing in for another account that unlinked the new file and made its own at the name, which got the same inode
    number (a number can be reused after an unlink). The lstat of a name that ends in .new answers the device and inode
    that fstat gave private_file, with another owner, and replace is counted: only the owner tells that file apart."""

    def __init__(self):
        super().__init__()
        self.made = None
        self.replaced = False

    def fstat(self, fd):
        self.made = os.fstat(fd)
        return self.made

    def lstat(self, name, *args, **kwargs):
        info = os.lstat(name, *args, **kwargs)
        if self.made is None or not str(name).endswith(".new"):
            return info
        fields = list(info)
        fields[1], fields[2] = self.made.st_ino, self.made.st_dev
        fields[4] = self.own_uid() + 1
        return os.stat_result(fields)

    def replace(self, *args):
        self.replaced = True
        return os.replace(*args)


class OwnerChangesAfterMove(PosixOs):
    """Once replace has run, geteuid answers another uid: the file at the checkpoint name then reads as owned by another
    account, as it does when a file of another account was moved in."""

    def __init__(self):
        super().__init__()
        self.moved = False

    def replace(self, *args):
        result = os.replace(*args)
        self.moved = True
        return result

    def geteuid(self):
        return self.own_uid() + 1 if self.moved else self.own_uid()


def posix_folder(d):
    """#58 (M1): on Linux and macOS `run` and `resume` refuse a folder that its group or others can write (a sticky bit does
    not stop a new name, so 0775, 0777 and 1777 are refused) or that another account owns, with one line that names a folder
    under your own profile and no file made. 0700, 0755 and 1755 go on, and `state` (which writes nothing) is not checked.
    Each folder is run with a wrapped os that reads its mode and owner (every system) and, on POSIX, again with the real mode
    set by chmod."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    bad = []
    tries = [(0o700, None, False), (0o755, None, False), (0o1755, None, False), (0o775, None, True), (0o777, None, True),
             (0o1777, None, True), (0o700, "other", True), (0o775, "other", True)]
    for how in ("fake", "real"):
        for mode, owner, refused in tries:
            if how == "real" and (os.name == "nt" or owner):
                continue
            sub = d / f"pf-{how}-{oct(mode)[2:]}-{owner or 'user'}"
            sub.mkdir()
            if how == "real":
                sub.chmod(mode)
            path = sub / "c.sqlite"
            outcomes = {}
            real_os = mc.os
            for command in ("run", "resume", "state"):
                if command != "run":
                    path.write_bytes(b"")
                if how == "fake":
                    other = PosixOs().own_uid() + 1 if owner else None
                    mc.os = PosixOs(mode, other)
                try:
                    try:
                        mc.checkpoint_file(path, command).close()
                        got = None
                    except mc.CheckpointRefused as e:
                        got = e
                finally:
                    mc.os = real_os
                if command == "run":
                    outcomes["file made"] = path.exists()
                outcomes[command] = got
            def line_ok(e):
                # #103, N2 of the review of #97: "set the folder to 0700" only when this user owns the folder. Another
                # account's folder is not the user's to chmod, so its line names the reason and the profile folder, and
                # not that step: for a 0700 folder the reason is the owner, for a 0775 folder of another account it is
                # the mode (checked first), and neither line has the step.
                wide = bool(mode & 0o022)
                say = ("its mode" in str(e) if wide else "another account owns it" in str(e))
                has_step = "set the folder to 0700" in str(e)
                # #123 (C6.1): not under uid 0, which is the uid that stat reads on Windows (no owner there) and that root has:
                # a folder of uid 0 never gets the step. posix_folder_root checks the step for a user that is not uid 0.
                say = say and has_step == (wide and not owner and PosixOs().own_uid() != 0)
                return (isinstance(e, mc.CheckpointRefused) and "your own profile" in str(e) and "\n" not in str(e)
                        and say)
            if refused:
                good = (line_ok(outcomes["run"]) and line_ok(outcomes["resume"]) and not outcomes["file made"]
                        and outcomes["state"] is None)
            else:
                good = outcomes["run"] is None and outcomes["file made"] and outcomes["resume"] is None
            if not good:
                bad.append(f"{how} {oct(mode)} {owner or 'user'} refused={refused}: file_made={outcomes['file made']} "
                           f"run={outcomes['run']!r:.60} resume={outcomes['resume']!r:.60} state={outcomes['state']!r:.60}")
    print(f"FLAG checkpoint-folder-posix {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:600]}")
    return not bad


def new_file(d, port):
    """#58 (M2):`run` on a checkpoint file that is there gives the night a new file, moved over the old name, so a handle that
    was opened on the old file earlier never sees what is written later. On POSIX an early handle on a file at mode 0644 is
    kept open through `run` and a `resume` that writes a made-up token: it must not see the token, the token must be in the
    file, and the other night in the file must still be there. On Windows an open handle makes the replace fail, so `run` is
    refused and writes nothing. A stopped night's -wal file is read into the copy (SQLite's backup, not the bytes), a
    connection still open on the old file (its -wal name is still there) is a refusal, so its later write is at the name and
    not lost on a file with no name, and a copy, a side file that is still there or a move that fails is a refusal that
    leaves the old file as it was and no stray file in the folder. The line of a side file that stays names the side file
    and the step (the -shm of a rollback-mode file, the -wal and -shm of a live connection, and a lone -wal name, which is
    faked), and the line of a failed move shows its type name. On POSIX a different file at the new file's name before the move, and a file at the
    checkpoint name that reads as owned by another account after it, are refusals too (SwapNewFile, OwnerChangesAfterMove)."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    import shutil
    bad = []
    token = "Bearer made-up-token-" + os.urandom(8).hex()
    path = d / "early.sqlite"
    rc0, st0, _, _ = engine(d, port, "run", "--thread", "cpd", "--request", str(d / "request-cpd.json"), checkpoints=path,
                            lite="cpd")
    if not (rc0 == 0 and st0.get("next") == ["wait_for_approval"]):
        bad.append(f"the first night did not wait: rc={rc0} {json.dumps(st0)[:80]}")
    if os.name != "nt":
        path.chmod(0o644)
    approval = d / "approval-early.json"
    approval.write_text(json.dumps({"jwt_payload": {}, "authorization": token}), encoding="utf-8")
    early = open(path, "rb")
    try:
        if os.name == "nt":
            # An open handle (Python's open shares read and write, not delete) makes the replace fail: refused, nothing written.
            before = path.read_bytes()
            rc1, st1, out1, err1 = engine(d, port, "run", "--thread", "cpe", "--request", str(d / "request-cpe.json"),
                                          checkpoints=path, lite="cpe")
            said = st1.get("stopped", "")
            if not (rc1 == 1 and "could not be replaced by a new file" in said and "Traceback" not in err1
                    and len(out1.strip().splitlines()) == 1 and path.read_bytes() == before
                    and [p.name for p in d.glob("early.sqlite*")] == ["early.sqlite"]):
                bad.append(f"handle open: rc={rc1} stopped={said[:100]!r} files={[p.name for p in d.glob('early.sqlite*')]}")
        else:
            rc1, st1, _, err1 = engine(d, port, "run", "--thread", "cpe", "--request", str(d / "request-cpe.json"),
                                       checkpoints=path, lite="cpe")
            if not (rc1 == 0 and st1.get("next") == ["wait_for_approval"]):
                bad.append(f"run on the file with an early handle: rc={rc1} {json.dumps(st1)[:80]} err={err1[-80:]!r}")
            rc2, st2, _, _ = engine(d, port, "resume", "--thread", "cpe", "--approval", str(approval), checkpoints=path,
                                    lite="cpe")
            early.seek(0)
            through_handle = early.read()
            wal = Path(f"{path}-wal")
            in_file = path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
            needle = token.split(" ")[-1].encode()
            if needle in through_handle:
                bad.append(f"the early handle read the token (resume rc={rc2})")
            if needle not in in_file:
                bad.append(f"the token is not in the file, so the case proves nothing (resume rc={rc2} {json.dumps(st2)[:80]})")
            info = path.stat()
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                bad.append(f"the new file: owner={info.st_uid} mode={oct(stat.S_IMODE(info.st_mode))}")
            if sorted(p.name for p in d.glob("early.sqlite*")) != ["early.sqlite"]:
                bad.append(f"files left: {sorted(p.name for p in d.glob('early.sqlite*'))}")
    finally:
        early.close()
    # The first night is in the new file: the copy holds it.
    rc3, st3, _, _ = engine(d, port, "state", "--thread", "cpd", checkpoints=path)
    if not (rc3 == 0 and st3.get("next") == ["wait_for_approval"]):
        bad.append(f"the first night after the copy: rc={rc3} {json.dumps(st3)[:80]}")
    if os.name == "nt":
        # With the handle closed the same file is replaced, and its owner (read as windows_owner reads it) is accepted.
        rc4, st4, _, _ = engine(d, port, "run", "--thread", "cpe", "--request", str(d / "request-cpe.json"), checkpoints=path,
                                lite="cpe")
        owner = mc.windows_owner(str(path))
        if not (rc4 == 0 and st4.get("next") == ["wait_for_approval"] and owner is not None
                and mc.owner_reason(owner, windows_sid()) is None and limited_to_user(path)):
            bad.append(f"handle closed: rc={rc4} owner={owner!r} limited={limited_to_user(path)}")
    # A stopped night's -wal file: the rows of a database whose -wal holds them all (copied while a connection held it, as a
    # stopped night leaves it) are in the new file, which a copy of the bytes of the main file would lose.
    source = d / "stale-source.sqlite"
    held = sqlite3.connect(str(source))
    held.execute("PRAGMA journal_mode=WAL")
    held.execute("PRAGMA wal_autocheckpoint=0")
    held.execute("CREATE TABLE t (x)")
    held.execute("INSERT INTO t VALUES ('in-the-wal')")
    held.commit()
    stale = d / "stale.sqlite"
    shutil.copyfile(source, stale)
    shutil.copyfile(f"{source}-wal", f"{stale}-wal")
    held.close()
    conn = mc.checkpoint_file(stale, "run")
    try:
        rows = conn.execute("SELECT x FROM t").fetchall()
    except sqlite3.Error as e:
        rows = type(e).__name__
    conn.close()
    if rows != [("in-the-wal",)]:
        bad.append(f"stopped night's -wal: rows={rows}")
    # A connection still open on the old file (another process has it open, with its -wal file): the run is refused, with the
    # new file gone, and the old file stays at its name, so a later write through that connection is at the name. Moving a
    # new file over the name would leave that process on a file with no name, and its writes would be lost.
    live_path = d / "live.sqlite"
    live = sqlite3.connect(str(live_path))
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("CREATE TABLE t (x)")
    live.execute("INSERT INTO t VALUES ('before')")
    live.commit()
    try:
        mc.checkpoint_file(live_path, "run").close()
        got = None
    except mc.CheckpointRefused as e:
        got = e
    try:
        live.execute("INSERT INTO t VALUES ('after')")
        live.commit()
        wrote = True
    except sqlite3.Error as e:
        wrote = type(e).__name__
    live.close()
    try:
        check = sqlite3.connect(str(live_path))
        rows = check.execute("SELECT x FROM t ORDER BY rowid").fetchall()
        check.close()
    except sqlite3.Error as e:
        rows = type(e).__name__
    files = sorted(p.name for p in d.glob("live.sqlite*"))
    if not (isinstance(got, mc.CheckpointRefused) and "could not be replaced by a new file" in str(got)
            and len(str(got).splitlines()) == 1 and wrote is True and rows == [("before",), ("after",)] and files == ["live.sqlite"]
            and "live.sqlite-wal is still there" in str(got)):
        bad.append(f"a connection open on the old file: got={got!r} wrote={wrote} rows={rows} files={files}")
    # A side file that is still there (a file at the old -shm name, standing for the file of another process that has the old
    # file open) and a move that fails: CheckpointRefused, the old file as it was, no new file left, and no
    # connection to the old file given.
    for label in ("side", "move"):
        keep = d / f"keep-{label}.sqlite"
        db = sqlite3.connect(str(keep))
        db.execute("CREATE TABLE t (x)")
        db.execute("INSERT INTO t VALUES ('keep')")
        db.commit()
        db.close()
        expected = [keep.name]
        if label == "side":
            # The database is not in WAL mode, so SQLite never touches the -shm name: a file there is what the run must find
            # still there after the copy, and must not delete (a file that can be deleted on every system, so the old
            # delete of the side files is a failure of this row on Windows as well).
            Path(f"{keep}-shm").write_bytes(b"x")
            expected.append(f"{keep.name}-shm")
        real_os = mc.os
        if label == "move":
            mc.os = FailingMove()
        try:
            try:
                mc.checkpoint_file(keep, "run").close()
                got = None
            except mc.CheckpointRefused as e:
                got = e
        finally:
            mc.os = real_os
        check = sqlite3.connect(str(keep))
        rows = check.execute("SELECT x FROM t").fetchall()
        check.close()
        files = sorted(p.name for p in d.glob(f"keep-{label}.sqlite*"))
        if not (isinstance(got, mc.CheckpointRefused) and "could not be replaced by a new file" in str(got)
                and rows == [("keep",)] and files == sorted(expected)):
            bad.append(f"{label} refused: got={got!r} rows={rows} files={files}")
        said = str(got)
        if label == "side":
            # The line names the side file and the step (stop the other process, delete the file only when none has it
            # open, give a file this account cannot write the owner's write, never 0600), not the bare type name, on one line.
            if not (f"{keep.name}-shm is still there" in said and "\n" not in said
                    and all(w in said for w in SIDE_STEP_WORDS) and not any(w in said for w in SIDE_OLD_WORDS)
                    and "FileExistsError" not in said):
                bad.append(f"side file line: {said[:200]!r}")
        elif not (said.endswith(": PermissionError") and "still there" not in said):
            # Every other failure keeps the type-name line.
            bad.append(f"{label} line: {said[:200]!r}")
    # Only the -wal name stays (the -shm name is gone): refused too, naming the -wal. No input that leaves a lone -wal is
    # made here (a 0400 file with a stopped night's -wal is the one the field saw, and a Windows lab box cannot make it), so
    # the name is faked: lexists says the -wal name is there and the -shm name is not. Without this row, a loop that checks
    # only the -shm name fails no case, as a real -shm and a real -wal+-shm are both refused through the -shm name.
    keep = d / "keep-walonly.sqlite"
    db = sqlite3.connect(str(keep))
    db.execute("CREATE TABLE t (x)")
    db.execute("INSERT INTO t VALUES ('keep')")
    db.commit()
    db.close()
    real_os = mc.os
    mc.os = WalNameStays()
    try:
        try:
            mc.checkpoint_file(keep, "run").close()
            got = None
        except mc.CheckpointRefused as e:
            got = e
    finally:
        mc.os = real_os
    check = sqlite3.connect(str(keep))
    rows = check.execute("SELECT x FROM t").fetchall()
    check.close()
    files = sorted(p.name for p in d.glob("keep-walonly.sqlite*"))
    said = str(got)
    # The -wal line is the one that must not say a -wal can be deleted (#103): it carries every step word, and not the old
    # wording. The hint names a -shm in general, so the check is that no -shm file of this night is named.
    if not (isinstance(got, mc.CheckpointRefused) and f"{keep.name}-wal is still there" in said
            and f"{keep.name}-shm" not in said and all(w in said for w in SIDE_STEP_WORDS)
            and not any(w in said for w in SIDE_OLD_WORDS)
            and "\n" not in said and rows == [("keep",)] and files == [keep.name]):
        bad.append(f"only the -wal name stays: got={said[:200]!r} rows={rows} files={files}")
    # A file of another account at the new file's name (POSIX, a folder it can write): a different file at the name
    # before the move is refused with the old file and its rows in place, and a file at the checkpoint name that reads
    # as owned by another account after the move is refused before any token is written. The wrappers answer name "posix",
    # so the case runs on Windows too (whose folder check refuses such a folder, so the real engine never takes this branch).
    # "reuse": the other account's file has the same device and inode as the one that was made (an inode number is reused
    # after an unlink and re-create), so only its owner tells it apart: refused before the move, replace never called.
    for label in ("swap", "owner", "reuse"):
        keep = d / f"keep-{label}.sqlite"
        db = sqlite3.connect(str(keep))
        db.execute("CREATE TABLE t (x)")
        db.execute("INSERT INTO t VALUES ('keep')")
        db.commit()
        db.close()
        aside = d / f"keep-{label}.sqlite.aside"
        real_os = mc.os
        fake = {"swap": lambda: SwapNewFile(aside), "owner": OwnerChangesAfterMove, "reuse": ReusedInode}[label]()
        mc.os = fake
        try:
            try:
                mc.checkpoint_file(keep, "run").close()
                got = None
            except mc.CheckpointRefused as e:
                got = e
        finally:
            mc.os = real_os
        try:
            check = sqlite3.connect(str(keep))
            rows = check.execute("SELECT x FROM t").fetchall()
            check.close()
        except sqlite3.Error as e:
            rows = type(e).__name__
        files = sorted(p.name for p in d.glob(f"keep-{label}.sqlite*"))
        wanted = "is owned by another account" if label == "owner" else "could not be replaced by a new file"
        expected = [keep.name] + ([aside.name] if label == "swap" else [])
        if not (isinstance(got, mc.CheckpointRefused) and wanted in str(got) and "\n" not in str(got)
                and rows == [("keep",)] and files == sorted(expected) and not getattr(fake, "replaced", False)):
            bad.append(f"{label} of the new file: got={got!r} rows={rows} files={files} "
                       f"moved={getattr(fake, 'replaced', False)}")
    # A folder and a file with a name outside Latin-1 (Cyrillic folder, CJK file): the read-back of real icacls (Windows) is read
    # whatever the first character of the name line is, for a new file and for one that is there.
    odd = d / "".join(map(chr, (0x43d, 0x43e, 0x432, 0x430, 0x44f)))
    odd.mkdir()
    odd_file = odd / (chr(0x4e2d) + chr(0x6587) + ".sqlite")
    for label, thread in (("new file", "cpf"), ("file that is there", "cpb")):
        rc5, st5, _, err5 = engine(d, port, "run", "--thread", thread, "--request", str(d / f"request-{thread}.json"),
                                   checkpoints=odd_file, lite=thread)
        if not (rc5 == 0 and st5.get("next") == ["wait_for_approval"]):
            bad.append(f"name outside Latin-1, {label}: rc={rc5} stopped={st5.get('stopped', '')[:100]!r} err={err5[-80:]!r}")
    print(f"FLAG checkpoint-new-file {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:600]}")
    return not bad


def limit_failure(d):
    """L5 (Windows): a new checkpoint file that icacls cannot limit to the user (icacls missing, or no SID) is deleted and
    refused, and the run does not go on with inherited rights."""
    if os.name != "nt":
        print("FLAG checkpoint-limit-failure PASS: skipped, the icacls step is Windows only")
        return True
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    real_tool, real_sid = mc.system_tool, mc.windows_user_sid
    # icacls is not at its System32 path (a missing program is an OSError, not a warning that lets the run go on), and
    # whoami gives no SID (nothing to grant by).
    setups = {"no-icacls": (lambda name: str(d / "no-such-folder" / name) if name.startswith("icacls") else real_tool(name),
                            lambda: "S-1-5-21-1-2-3-1001"),
              "no-sid": (real_tool, lambda: None)}
    bad = []
    for label, (tool, sid) in setups.items():
        path = d / f"limit-{label}.sqlite"
        mc.system_tool, mc.windows_user_sid = tool, sid
        try:
            try:
                mc.private_file(path)
                bad.append(f"{label}: no refusal")
            except mc.CheckpointRefused as e:
                if path.exists() or "could not be limited" not in str(e):
                    bad.append(f"{label}: file_left={path.exists()} said={str(e)[:80]!r}")
        finally:
            mc.system_tool, mc.windows_user_sid = real_tool, real_sid
    print(f"FLAG checkpoint-limit-failure {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:400]}")
    return not bad


def sddl_readers():
    """L5: which entries of a folder's DACL give a file made in it to a reader that is not the user, System or
    Administrators (the parse behind checkpoint-folder, so Linux runs it too)."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    me = "S-1-5-21-1-2-3-1001"
    cases = [
        ("user, system, administrators", f"D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{me})", []),
        ("owner rights and creator owner", "D:PAI(A;OICI;FA;;;S-1-3-4)(A;OICIIO;FA;;;CO)(A;OICI;FA;;;BA)", []),
        ("authenticated users read", "D:AI(A;OICI;0x1200a9;;;AU)(A;OICI;FA;;;SY)", ["AU"]),
        ("a group by SID modify", f"D:AI(A;OICI;0x1301bf;;;S-1-5-32-545)(A;OICI;FA;;;{me})", ["S-1-5-32-545"]),
        ("this folder only", "D:(A;;FR;;;BU)", []),
        ("subfolders only", "D:(A;CI;FR;;;BU)", []),
        ("inherit-only, files inherit", "D:(A;OIIO;FR;;;BU)", ["BU"]),
        ("write without read", "D:(A;OICI;FW;;;BU)", ["BU"]),
        ("write data only", "D:(A;OICI;0x2;;;BU)", ["BU"]),
        ("append data only", "D:(A;OICI;0x4;;;BU)", ["BU"]),
        ("generic write", "D:(A;OICI;GW;;;BU)", ["BU"]),
        ("execute and attributes only", "D:(A;OICI;FX;;;BU)", []),
        ("deny does not hide a grant", "D:(D;OICI;FA;;;BU)(A;OICI;FR;;;BU)", ["BU"]),
        ("generic read for everyone", "D:(A;OICI;GR;;;WD)", ["WD"]),
        # An account that can change the rights of its files, or take them, can give itself read.
        ("change rights only", "D:(A;OICI;WD;;;BU)", ["BU"]),
        ("take ownership only", "D:(A;OICI;WO;;;BU)", ["BU"]),
        ("change rights by number", "D:(A;OICI;0x40000;;;BU)", ["BU"]),
        ("take ownership by number", "D:(A;OICI;0x80000;;;BU)", ["BU"]),
        # An entry that applies to the folder itself counts when it gives add file, the change of rights, ownership or generic
        # write or all: that account can add an entry that files inherit, or make the -wal file first as its own.
        ("change rights, this folder only", "D:(A;;WD;;;BU)", ["BU"]),
        ("change rights, folder and subfolders", "D:(A;CI;WD;;;BU)", ["BU"]),
        ("take ownership, this folder only", "D:(A;;WO;;;BU)", ["BU"]),
        ("add file, this folder only", "D:(A;;0x2;;;BU)", ["BU"]),
        ("generic write, this folder only", "D:(A;;GW;;;BU)", ["BU"]),
        ("full control, this folder only", "D:(A;;FA;;;BU)", ["BU"]),
        ("generic all, this folder only", "D:(A;;GA;;;BU)", ["BU"]),
        ("modify, this folder only", "D:(A;;0x1301bf;;;AU)", ["AU"]),
        ("list and read, this folder only", "D:(A;;0x1;;;BU)", []),
        ("delete child, this folder only", "D:(A;;0x40;;;BU)", []),
        ("change rights, inherit-only to subfolders", "D:(A;CIIO;WD;;;BU)", []),
        ("change rights on the folder for the user", f"D:(A;;WD;;;{me})", []),
        ("generic all for users", "D:(A;OICI;GA;;;BU)", ["BU"]),
        # The standard entry of a drive root, `Users:(CI)(AD)` (add subdirectory), which icacls writes as LC: it passes the folder
        # check, as on main. LC is the right 0x4: an entry that files inherit still counts, and so do CC (read data) and DC.
        ("add subdirectory, folders inherit (drive root)", "D:(A;CI;LC;;;BU)", []),
        ("add subdirectory, files inherit", "D:(A;OICI;LC;;;BU)", ["BU"]),
        ("add subdirectory, this folder only", "D:(A;;LC;;;BU)", []),
        ("list and read as names, files inherit", "D:(A;OICI;CCLC;;;BU)", ["BU"]),
        ("delete child as a name, this folder only", "D:(A;;DC;;;BU)", ["BU"]),
        ("read properties only", "D:(A;OICI;RP;;;BU)", []),
        ("key read", "D:(A;OICI;KR;;;BU)", ["BU"]),
        # The ruling of #38 trusts the alias LA and no SID: the RID 500 account of another machine is another reader.
        ("RID 500 of another machine, by SID", "D:(A;OICI;FR;;;S-1-5-21-9-9-9-500)", ["S-1-5-21-9-9-9-500"]),
        ("change rights for the user", f"D:(A;OICI;WDWO;;;{me})", []),
        # #38: the built-in Administrator account (RID 500) is written LA, by alias and not by SID, in the rights of every folder
        # under its own profile. It is always in Administrators, so it is trusted; no other alias and no other account is.
        ("built-in administrator account", "D:(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;LA)", []),
        ("built-in administrator beside another account", "D:(A;OICI;FA;;;LA)(A;OICI;FR;;;S-1-5-21-1-2-3-1002)",
         ["S-1-5-21-1-2-3-1002"]),
        ("built-in administrator beside authenticated users", "D:(A;OICI;FA;;;LA)(A;OICI;0x1200a9;;;AU)", ["AU"]),
        ("guest account", "D:(A;OICI;FR;;;LG)", ["LG"]),
        ("null DACL", "D:NO_ACCESS_CONTROL", ["Everyone"]),
        ("a right it does not know", "D:(A;OICI;ZZ;;;BU)", ValueError),
        ("no DACL", "O:BAG:BA", ValueError),
    ]
    bad = []
    for label, sddl, want in cases:
        try:
            got = mc.readers_in_sddl(sddl, me)
        except ValueError:
            got = ValueError
        if got != want:
            bad.append(f"{label}: {got}")
    # file_limited, the check of checkpoint-private on Windows: the user's own entry and no account but the user and those
    # that own the machine. The first case is a file of Python 3.13's mkdtemp folder, as the hosted runner listed it (#38).
    admin = "S-1-5-21-1-2-3-500"
    limited_cases = [
        ("user only", f"D:PAI(A;;FA;;;{me})", me, True),
        ("the machine's owners keep an entry of their own", "D:PAI(A;;FA;;;LA)(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)", admin, True),
        ("an inherited entry", f"D:AI(A;ID;FA;;;SY)(A;;FA;;;{me})", me, False),
        ("authenticated users read", f"D:PAI(A;;FA;;;{me})(A;;0x1200a9;;;AU)", me, False),
        ("another account by SID", f"D:PAI(A;;FA;;;{me})(A;;FR;;;S-1-5-21-1-2-3-1002)", me, False),
        ("no entry of the user", "D:PAI(A;;FA;;;SY)(A;;FA;;;BA)", me, False),
        ("LA is not the user", "D:PAI(A;;FA;;;LA)", me, False),
        ("a deny entry is not a reader", f"D:PAI(D;;FR;;;BU)(A;;FA;;;{me})", me, True),
        ("no DACL", None, me, False),
    ]
    for label, sddl, user, want in limited_cases:
        if file_limited(sddl, user) != want:
            bad.append(f"file_limited, {label}: want {want}")
    # The rights of the checkpoint file itself, read back after the limit: every allow entry counts, whatever its flags.
    file_cases = [
        ("file: user, system, administrators, owner", f"D:PAI(A;;FA;;;{me})(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)", []),
        ("file: an entry of its own for authenticated users", f"D:PAI(A;;FA;;;{me})(A;;0x1200a9;;;AU)", ["AU"]),
        ("file: write only for users", f"D:PAI(A;;FA;;;{me})(A;;0x2;;;BU)", ["BU"]),
        ("file: an entry that only subfolders inherit", f"D:PAI(A;;FA;;;{me})(A;CI;FR;;;BU)", ["BU"]),
        ("file: an inherited entry", f"D:AI(A;ID;FR;;;BU)(A;;FA;;;{me})", ["BU"]),
        ("file: a deny entry is not a reader", f"D:PAI(D;;FR;;;BU)(A;;FA;;;{me})", []),
        ("file: null DACL", "D:NO_ACCESS_CONTROL", ["Everyone"]),
    ]
    for label, sddl, want in file_cases:
        got = mc.readers_in_sddl(sddl, me, of_file=True)
        if got != want:
            bad.append(f"{label}: {got}")
    # The owner of a folder or a file (the owner can change its rights): the user's SID, System, Administrators and the
    # built-in Administrator account, by alias and by SID, are clear. Any other owner, an owner that is not read and an owner
    # written as a name of an entry (OW, CO) are refused, and the match is exact.
    clear = [me, "LA", "SY", "BA", "S-1-5-18", "S-1-5-32-544"]
    refused = [("another account", "S-1-5-21-1-2-3-1002"), ("RID 500 of another machine", "S-1-5-21-9-9-9-500"),
               ("Users", "BU"), ("Authenticated Users", "AU"), ("Owner Rights", "OW"), ("Creator Owner", "CO"),
               ("alias in lower case", "la"), ("empty", ""), ("none", None), ("the user's SID in lower case", me.lower()),
               ("the user's SID and one more digit", me + "0")]
    for owner in clear:
        if mc.owner_reason(owner, me) is not None:
            bad.append(f"owner {owner} is refused")
    for label, owner in refused:
        if mc.owner_reason(owner, me) is None:
            bad.append(f"owner {label} is clear")
    print(f"FLAG sddl-readers {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad, default=str)[:400]}")
    return not bad


def replay_window(d):
    """--lite-replay: an answer that names another hours_back than the call asked for is an `error` answer, and so is a call
    for a server that a tool's map of servers does not hold (never the whole map; a map is a dict with a key that is a
    server of the file's own list_servers, whatever the kinds of its values, and the kinds decide only in a file with no
    list_servers rows), and so is an answer that names another server than the
    call's (by its server name or display name, compared as the morning check compares them; the server of a schedule
    answer is its `server_name`). The second test of a listed file (holds_other) counts any non-null `server` of an object
    that is not the call's name (another server's, a blank text, a number, a list), counts the call's display name as its
    own, and leaves an answer with an own key alone; an empty object is an answer in a file with no list_servers rows too.
    The answers that fit are given as they are."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    path = d / "replay-window.json"
    one = {"server": "lab-a", "hours_back": 12, "reports": []}
    path.write_text(json.dumps({
        "get_blocked_process_reports": {"lab-a": one},
        "get_deadlocks": {"lab-a": {"status": "empty", "hints": {}}},
        "get_server_config": {"server": "lab-a", "settings": []},
        "list_servers": {"servers": [{"server_name": "lab-a", "display_name": "Lab Server A"},
                                     {"server_name": "lab-b", "display_name": "Lab Server B"},
                                     {"server_name": "lab-c", "display_name": None}, "not a row"]},
        # An answer can name its server by the display name of list_servers (Lite does for two control reads), or by
        # another server's name or display name, or by a text that is blank, or by what is not text.
        "get_query_store_health": {"server": "Lab Server A", "rows": []},
        "get_display_upper": {"server": "LAB SERVER A", "rows": []},
        "get_display_spaced": {"server": " Lab Server A ", "rows": []},
        "get_other_display": {"server": "Lab Server B", "rows": []},
        "get_unlisted_own": {"server": "lab-q", "rows": []},
        "get_blank_server": {"server": "  ", "rows": []},
        "get_number_server": {"server": 7, "rows": []},
        "get_list_server": {"server": ["lab-a"], "rows": []},
        "get_object_server": {"server": {"server": "lab-a"}, "rows": []},
        # An answer of get_collector_schedules names its server in server_name, not server.
        "get_collector_schedules": {"server_name": "lab-a", "collector_name": "deadlocks", "overrides": []},
        # The folded name of an answer: the sharp s and ss are one name (controls.name_key casefolds, it does not lower).
        "get_sharp_s": {"server": "STRASSE", "rows": []},
        # A tool's one answer is given to every call of that tool: the one that names a server is for that server only.
        "get_cpu_utilization": {"server": "lab-a", "rows": [{"cpu": 7}]},
        "get_wait_stats": {"server": None, "rows": []},
        "get_fleet_overview": {"servers": [{"server": "lab-a"}, {"server": "lab-b"}], "hours_back": 12},
        "get_collection_health": {"status": None, "hints": {}},
        # A map that holds a text beside its objects is still a map.
        "get_blocking_stats": {"lab-a": {"server": "lab-a", "rows": []}, "lab-b": {"server": "lab-b", "rows": []},
                               "note": "text of a recorded result"},
    }), encoding="utf-8")
    replay = mc.LiteReplay(str(path))
    window = {"server_name": "lab-a", "hours_back": 12, "as_of": "2026-01-15T06:00:00Z"}
    bad = []
    if replay("get_blocked_process_reports", window) != one:
        bad.append("the recorded window and server")
    got = replay("get_blocked_process_reports", {**window, "hours_back": 24})
    if not (got.get("status") == "error" and "hours_back 12" in got.get("message", "")):
        bad.append(f"another hours_back: {got}")
    for tool in ("get_blocked_process_reports", "get_deadlocks"):
        got = replay(tool, {**window, "server_name": "lab-z"})
        if not (got.get("status") == "error" and "lab-z" in got.get("message", "")):
            bad.append(f"{tool}, a server that is not in the map: {str(got)[:80]}")
    if replay("get_deadlocks", window) != {"status": "empty", "hints": {}}:
        bad.append("a server that is in the map")
    if replay("get_server_config", {"server_name": "lab-a"}).get("settings") != []:
        bad.append("an answer of one server, with no map")
    if replay("list_servers", {}).get("servers", [{}])[0].get("server_name") != "lab-a":
        bad.append("a call with no server")
    # An answer that names a server is not given for another one, and it is for its own server. Names are compared as the
    # morning check compares them (no spaces at the ends, case folded), by the server name or the display name.
    if replay("get_cpu_utilization", {"server_name": "lab-a"}) != {"server": "lab-a", "rows": [{"cpu": 7}]}:
        bad.append("an answer of one server, for that server")
    got = replay("get_cpu_utilization", {"server_name": "lab-z"})
    if not (got.get("status") == "error" and "'lab-a'" in got.get("message", "") and repr("lab-z") in got["message"]):
        bad.append(f"an answer of lab-a, a call for lab-z: {str(got)[:80]}")
    for asked in ("Lab-A", "lab-a "):
        if replay("get_cpu_utilization", {"server_name": asked}) != {"server": "lab-a", "rows": [{"cpu": 7}]}:
            bad.append(f"an answer of lab-a, a call for {asked!r}: not given")
    for tool, asked in (("get_query_store_health", "lab-a"), ("get_display_upper", "lab-a"),
                        ("get_display_spaced", "lab-a"), ("get_other_display", "lab-b"), ("get_unlisted_own", "lab-q"),
                        ("get_unlisted_own", "LAB-Q "), ("get_sharp_s", "stra" + chr(0xdf) + "e")):
        got = replay(tool, {"server_name": asked})
        if got.get("status") == "error" or got.get("server") is None:
            bad.append(f"{tool} for {asked!r}: not given, {str(got)[:80]}")
    for tool, asked in (("get_other_display", "lab-a"), ("get_query_store_health", "lab-b"),
                        ("get_query_store_health", "lab-c"), ("get_unlisted_own", "lab-a"),
                        ("get_blank_server", "lab-a"), ("get_number_server", "lab-a"), ("get_list_server", "lab-a"),
                        ("get_object_server", "lab-a"),
                        # A server with no display name has one name: a server that is not text is not that name.
                        ("get_number_server", "lab-c"), ("get_blank_server", "lab-q")):
        got = replay(tool, {"server_name": asked})
        if got.get("status") != "error":
            bad.append(f"{tool} for {asked!r}: given, not an error")
    # An answer of get_collector_schedules names its server in server_name: given for that server, an error for another.
    if replay("get_collector_schedules", {"server_name": "lab-a", "collector_name": "deadlocks"}).get("status") == "error":
        bad.append("a schedule of lab-a, for lab-a")
    if replay("get_collector_schedules", {"server_name": "lab-z", "collector_name": "deadlocks"}).get("status") != "error":
        bad.append("a schedule of lab-a, for lab-z")
    # A dict is a map of servers when it has none of OWN_ANSWER_KEYS and a key of it is a server of the file's own
    # list_servers (the server name or the display name, compared as name_key does), whatever the kinds of its values. A
    # file with no list_servers rows has no server to match, so the kinds of the values decide (#86).
    obj = {"server": "lab-a", "rows": []}
    shapes = {
        # (answer, the call's server, what each file gives: "map" = the error of a map that lacks the server, "whole" = the
        # answer as it is) for a file that lists the map's servers, a file that lists other servers, a file with no list
        "summary, totals and a text": ({"summary": {"n": 1}, "totals": {"n": 2}, "note": "t"}, "lab-a",
                                       ("whole", "whole", "map")),
        "data object": ({"data": {"rows": []}}, "lab-a", ("whole", "whole", "map")),
        "a tie of two and two": ({"lab-a": obj, "lab-b": obj, "n1": "x", "n2": "y"}, "lab-z", ("map", "whole", "whole")),
        "one object, one text": ({"lab-a": obj, "note": "x"}, "lab-z", ("map", "whole", "whole")),
        "a minority of objects": ({"lab-a": obj, "n1": "x", "n2": "y", "n3": "z"}, "lab-z", ("map", "whole", "whole")),
        "a map of lists": ({"lab-a": [], "lab-b": []}, "lab-z", ("map", "whole", "whole")),
        "a map whose one entry is a text": ({"lab-a": "text"}, "lab-z", ("map", "whole", "whole")),
        "a display name key in upper case": ({"LAB SERVER A": obj, "n1": "x", "n2": "y"}, "lab-z", ("map", "whole", "whole")),
        "a display name key with end spaces": ({"  Lab Server A ": obj, "n1": "x", "n2": "y"}, "lab-z",
                                               ("map", "whole", "whole")),
        "a server name key in upper case with end spaces": ({" LAB-B ": [], "n1": "x"}, "lab-z", ("map", "whole", "whole")),
        # A map keyed by servers that the list does not name is still a map when its objects name another server than
        # the call's (a second test, holds_other): the rows of lab-c and lab-d are not the answer for lab-a (#86 M1).
        "a map of two unlisted servers": ({"lab-c": {"server": "lab-c", "rows": []},
                                           "lab-d": {"server": "lab-d", "rows": []}}, "lab-a", ("map", "map", "map")),
        "a map of one unlisted server": ({"lab-c": {"server": "lab-c", "rows": []}}, "lab-a", ("map", "map", "map")),
        "a map under the key _ of an unlisted server": ({"_": {"server": "lab-c", "rows": []}}, "lab-a",
                                                         ("map", "map", "map")),
        "two schedules keyed by server and collector": (
            {"lab-a/deadlocks": {"server_name": "lab-a", "rows": []},
             "lab-b/deadlocks": {"server_name": "lab-b", "rows": []}}, "lab-a", ("map", "map", "map")),
        # An answer of one server that holds an object naming that server is its own answer.
        "data object that names the call's server": ({"data": {"server": "lab-a", "rows": []}}, "lab-a",
                                                     ("whole", "whole", "map")),
        # The call's display name counts as its own name (holds_other): a listed file that gives the call a display name
        # keeps the answer; a file whose list does not name lab-a has no display name for it, so the other name is another
        # server's there, and the file with no list reads the kinds only (#88).
        "data object that names the call by its display name": ({"data": {"server": "Lab Server A", "rows": []}}, "lab-a",
                                                                ("whole", "map", "map")),
        # An answer with an own key is one server's answer, whatever its objects name: holds_other leaves it alone (#88).
        "own key null, data object that names another server": ({"status": None, "data": {"server": "lab-c", "rows": []}},
                                                                "lab-a", ("whole", "whole", "whole")),
        # An empty object is no map in a file with no list_servers rows either: it is the answer, not an error (#88).
        "an empty object": ({}, "lab-a", ("whole", "whole", "whole")),
        # What counts as a name that is not the call's: a blank text, a number and a list, as well as another server's name
        # (the second test reads any non-null `server` that name_key does not read as the call's name).
        "data object whose server is a blank text": ({"data": {"server": " ", "rows": []}}, "lab-a", ("map", "map", "map")),
        "data object whose server is a number": ({"data": {"server": 7, "rows": []}}, "lab-a", ("map", "map", "map")),
        "data object whose server is a list": ({"data": {"server": ["lab-a"], "rows": []}}, "lab-a", ("map", "map", "map")),
        "data object whose server is null": ({"data": {"server": None, "rows": []}}, "lab-a", ("whole", "whole", "map")),
        # A key that is blank is no name: it is not a listed server, and two entries are no map.
        "a blank key, one object, one number": ({" ": {"rows": [1]}, "n": 1}, "lab-a", ("whole", "whole", "whole")),
        # An answer of get_collector_schedules: its server_name is an own key, so two texts and three objects are no map.
        "a schedule with three objects": ({"server_name": "lab-a", "collector_name": "deadlocks", "default": {},
                                           "override": {}, "effective": {}}, "lab-a", ("whole", "whole", "whole")),
    }
    listings = (("listed", {"list_servers": {"servers": [{"server_name": "lab-a", "display_name": "Lab Server A"},
                                                         {"server_name": "lab-b", "display_name": None}]}}),
                ("other", {"list_servers": {"servers": [{"server_name": "lab-x", "display_name": "Lab Server X"}]}}),
                ("none", {}))
    for label, (answer, asked, wanted) in shapes.items():
        for (kind, listing), want in zip(listings, wanted):
            other = d / "replay-shape.json"
            other.write_text(json.dumps({**listing, "get_shape": answer}), encoding="utf-8")
            got = mc.LiteReplay(str(other))("get_shape", {"server_name": asked})
            if want == "map":
                fits = got.get("status") == "error" and "no replay answer" in got.get("message", "") and asked in got["message"]
            else:
                fits = got == answer
            if not fits:
                bad.append(f"{label}, list_servers {kind}: not {want}, {str(got)[:60]}")
    # A list_servers row whose names are both blank lists no server: that file has no list_servers rows, so the kinds of
    # the values decide and a map of objects is a map. The blank is no listed name (#86 L1).
    blank = d / "replay-blank-names.json"
    blank.write_text(json.dumps({"list_servers": {"servers": [{"server_name": " ", "display_name": ""}]},
                                 "get_shape": {"lab-a": {"rows": []}, "lab-b": {"rows": []}}}), encoding="utf-8")
    got = mc.LiteReplay(str(blank))("get_shape", {"server_name": "lab-c"})
    if not (got.get("status") == "error" and "no replay answer" in got.get("message", "")
            and "lab-c" in got["message"]):
        bad.append(f"a list_servers row with blank names, a map of objects, for lab-c: {str(got)[:60]}")
    # The schedule answer of that shape is an error for another server, in a file with no list_servers too.
    schedule = shapes["a schedule with three objects"][0]
    for kind, listing in listings:
        other = d / "replay-shape.json"
        other.write_text(json.dumps({**listing, "get_collector_schedules": schedule}), encoding="utf-8")
        got = mc.LiteReplay(str(other))("get_collector_schedules", {"server_name": "lab-z"})
        if not (got.get("status") == "error" and "'lab-a'" in got.get("message", "")):
            bad.append(f"a schedule with three objects, list_servers {kind}, for lab-z: {str(got)[:60]}")
    # A file with no list_servers, or a servers that is not a list, names a server by its server name only.
    for body in ({}, {"list_servers": {"servers": "lab-a"}}, {"list_servers": []}):
        other = d / "replay-no-display.json"
        other.write_text(json.dumps({**body, "get_cpu_utilization": {"server": "lab-a", "rows": []}}), encoding="utf-8")
        plain = mc.LiteReplay(str(other))
        if plain("get_cpu_utilization", {"server_name": "LAB-A"}).get("status") == "error" or \
                plain("get_cpu_utilization", {"server_name": "lab-z"}).get("status") != "error":
            bad.append(f"a file whose list_servers is {str(body)[:40]}: the server name only")
    # A null server, a fleet answer, a status answer with no server and a call with no server go on as they are.
    for tool, answer in (("get_wait_stats", {"server": None, "rows": []}),
                         ("get_fleet_overview", {"servers": [{"server": "lab-a"}, {"server": "lab-b"}], "hours_back": 12}),
                         ("get_collection_health", {"status": None, "hints": {}})):
        for asked in ("lab-a", "lab-z"):
            if replay(tool, {"server_name": asked}) != answer:
                bad.append(f"{tool} for {asked}: not given as it is")
    if replay("get_cpu_utilization", {}) != {"server": "lab-a", "rows": [{"cpu": 7}]}:
        bad.append("an answer of one server, a call with no server")
    # A map with a text beside its objects: a server it lacks is an error, not the whole object.
    got = replay("get_blocking_stats", {"server_name": "lab-z"})
    if not (got.get("status") == "error" and "lab-z" in got.get("message", "")):
        bad.append(f"a map with a text value, a server that is not in it: {str(got)[:80]}")
    if replay("get_blocking_stats", {"server_name": "lab-b"}) != {"server": "lab-b", "rows": []}:
        bad.append("a map with a text value, a server that is in it")
    print(f"FLAG replay-window {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad, default=str)[:400]}")
    recorded = replay_recorded_night(d)  # its own FLAG line: the checks above must not break an answer of the recorded night
    return not bad and recorded


def replay_recorded_night(d):
    """#58: no answer of the recorded night of engines/lite-replay is an `error` answer of LiteReplay. Each tool file of
    nights/lab-night-1 is given to LiteReplay as that tool's answer, and each key that is a server name is called for
    that server, with the night's window. The keys of the collection log (`<server>/<collector>`) are not server names
    and no call of the morning check reads them by `server_name`, so they are counted and not called. The `lacking` loop
    below does call both tools: each is called for the five listed servers and lab-z, for every name its map has no entry
    of, and each of those calls must be the map error."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    night = t.ROOT / "engines" / "lite-replay" / "nights" / "lab-night-1"
    window = json.loads((night / "night.json").read_text(encoding="utf-8"))
    files = sorted(p for p in night.glob("*.json") if p.name != "night.json")
    answers = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in files}
    path = d / "recorded-night.json"
    # The engine reads list_servers as the answer of the tool, not as the `_` file of the night, so the file here holds
    # the `_` answer: its servers are the listed ones and the key rule of is_map runs, not only the kinds rule (#86 L2).
    path.write_text(json.dumps({**answers, "list_servers": answers["list_servers"]["_"]}), encoding="utf-8")
    replay = mc.LiteReplay(str(path))
    calls = named = skipped = 0
    bad = []
    for tool, doc in answers.items():
        for key, value in doc.items():
            if "/" in key or key == "_":
                skipped += 1
                continue
            calls += 1
            named += isinstance(value, dict) and isinstance(value.get("server"), str)
            got = replay(tool, {"server_name": key, "hours_back": window["hours_back"]})
            if got != value:
                bad.append(f"{tool}/{key}: {str(got)[:80]}")
    # A server that a map lacks is the map error, never the whole map: the five listed servers and lab-z, for each tool
    # keyed by server (`lacking`) and for the two keyed `<server>/<collector>`, whose entries name their server inside
    # (`lacking_by_collector`), so no row of another server is given under this one.
    lacking = lacking_by_collector = 0
    for tool, doc in answers.items():
        keys = [k for k in doc if k != "_"]
        by_collector = any("/" in k for k in keys)
        for asked in ("lab-a", "lab-b", "lab-c", "lab-d", "lab-e", "lab-z") if keys else ():
            if asked in doc:
                continue
            lacking_by_collector += by_collector
            lacking += not by_collector
            got = replay(tool, {"server_name": asked, "hours_back": window["hours_back"]})
            if not (got.get("status") == "error" and "no replay answer" in got.get("message", "")
                    and asked in got["message"]):
                bad.append(f"{tool} for {asked}, a server the map lacks: {str(got)[:80]}")
    # The collection log and the schedules are keyed `<server>/<collector>`: each schedule is given as that tool's one
    # answer. It names its server in `server_name`, so it is given for its own server and is an `error` for another.
    schedules = 0
    for key, value in answers.get("get_collector_schedules", {}).items():
        if not (isinstance(value, dict) and isinstance(value.get("server_name"), str)):
            continue
        schedules += 1
        one = d / "recorded-schedule.json"
        one.write_text(json.dumps({"get_collector_schedules": value}), encoding="utf-8")
        alone = mc.LiteReplay(str(one))
        call = {"server_name": value["server_name"], "collector_name": value.get("collector_name"),
                "hours_back": window["hours_back"]}
        if alone("get_collector_schedules", call) != value:
            bad.append(f"schedule {key}: not given for its own server")
        if alone("get_collector_schedules", {**call, "server_name": "lab-z"}).get("status") != "error":
            bad.append(f"schedule {key}: given for lab-z")
    good = bool(calls) and bool(schedules) and bool(lacking) and bool(lacking_by_collector) and not bad
    print(f"FLAG replay-recorded-night {'PASS' if good else 'FAIL'}: tools={len(files)} "
          f"server_calls={calls} answers_naming_a_server={named} keys_not_called={skipped} schedules={schedules} "
          f"lacking={lacking} lacking_by_collector={lacking_by_collector} failed={json.dumps(bad)[:400]}")
    return good


def lite_required(d, port):
    """L3: no Lite flag is refused before anything starts."""
    seen = {}
    ok = True
    fresh = d / "no-lite.sqlite"
    before = len(t.calls(d))
    for label, args, path in (("run", ("run", "--thread", "cpc"), fresh),
                              ("resume", ("resume", "--thread", "cpa"), d / "private.sqlite")):
        rc, _, out, err = engine(d, port, *args, checkpoints=path)
        good = rc == 2 and NO_LITE in err and "Traceback" not in err and not out.strip()
        seen[label] = (good, rc, err[-100:])
        ok = ok and good
    steps = t.steps_of(t.calls(d)[before:])
    made = fresh.exists()
    rc3, st3, _, _ = engine(d, port, "state", "--thread", "cpa", checkpoints=d / "private.sqlite")
    state_ok = rc3 == 0 and st3.get("next") == ["wait_for_approval"]
    ok = ok and steps == [] and not made and state_ok
    # A --lite-replay file that is not there is one `stopped` line too, before any step and any checkpoint file.
    gone = d / "gone.sqlite"
    rc4, st4, out4, err4 = engine(d, port, "run", "--thread", "cpc", checkpoints=gone, lite="no-such-replay")
    replay_refused = (rc4 == 1 and st4.get("stopped", "").startswith("--lite-replay not read: ")
                      and "Traceback" not in err4 and len(out4.strip().splitlines()) == 1 and not gone.exists()
                      and t.steps_of(t.calls(d)[before:]) == [])
    ok = ok and replay_refused
    # #86 L6: a --lite-replay file that is JSON and not an object (a list, a text, null, a number) is the same one line, as
    # a ValueError of the read, not an AttributeError at the first call.
    not_object = {}
    for label, text in (("list", "[]"), ("text", json.dumps("a text")), ("null", "null"), ("number", "7")):
        (d / f"lite-replay-{label}.json").write_text(text, encoding="utf-8")
        fresh_file = d / f"replay-{label}.sqlite"
        rc5, st5, out5, err5 = engine(d, port, "run", "--thread", "cpc", checkpoints=fresh_file, lite=f"replay-{label}")
        not_object[label] = (rc5 == 1 and st5.get("stopped") == "--lite-replay not read: ValueError"
                             and "Traceback" not in err5 and len(out5.strip().splitlines()) == 1 and not fresh_file.exists())
    not_object_refused = all(not_object.values())
    ok = ok and not_object_refused and t.steps_of(t.calls(d)[before:]) == []
    print(f"FLAG lite-required {'PASS' if ok else 'FAIL'}: steps_run={steps} file_made={made} state_without_lite={state_ok} "
          f"replay_file_missing_refused={replay_refused} replay_not_object_refused={json.dumps(not_object)} "
          f"cases={json.dumps(seen)[:400]}")
    return ok


def bad_files(d):
    """The shapes of a file that is not a JSON object, by label: the path of each, made here."""
    shapes = {"not-json": f"{MARKER} is not json".encode("utf-8"),
              "utf16": json.dumps({"a": MARKER}).encode("utf-16"),
              "null": b"null", "list": b"[]", "string": json.dumps(MARKER).encode("utf-8"),
              "deep": b"[" * 100000 + b"]" * 100000,
              # a JSON object over the 65536 bytes the listener allows for the same token
              "oversize": json.dumps({"pad": MARKER + "a" * 70000}).encode("utf-8"),
              # an object with an integer SQLite cannot store: the checkpoint write would raise past the stopped line
              "int65": b'{"a": 18446744073709551616}',
              # objects the serializer of the checkpoint cannot write: 300 levels, and 253, which it writes alone but not
              # three levels down inside a checkpoint
              "nested-300": b'{"a":' * 300 + b"1" + b"}" * 300,
              "nested-253": b'{"a":' * 253 + b"1" + b"}" * 253}
    paths = {}
    for label, body in shapes.items():
        paths[label] = d / f"bad-{label}.json"
        paths[label].write_bytes(body)
    paths["missing"] = d / "bad-missing.json"
    paths["folder"] = d
    return paths


def refused_by(d, port, flag, make_args, label, path, **kw):
    """(passed, detail) for one bad file: one `stopped` line that names the flag, exit 1, no step, no traceback, no text."""
    before = len(t.calls(d))
    rc, st, out, err = engine(d, port, *make_args(path), **kw)
    stopped = st.get("stopped", "")
    new = t.steps_of(t.calls(d)[before:])
    good = (rc == 1 and stopped.startswith(flag) and new == [] and "Traceback" not in err and MARKER not in out + err
            and len(out.strip().splitlines()) == 1)
    return good, f"{label}: rc={rc} stopped={stopped[:80]!r} steps={new} err={err[-60:]!r}"


def approval_file_refused(d, port):
    """L4: `resume --approval` with a file that is not an object stops with one line."""
    bad = []
    for label, path in bad_files(d).items():
        good, detail = refused_by(d, port, "--approval",
                                  lambda p: ("resume", "--thread", "cpa", "--approval", str(p)), label, path,
                                  checkpoints=d / "private.sqlite", lite="cpa")
        if not good:
            bad.append(detail)
    if os.name != "nt":
        # /dev/zero has no end: one read of cap + 1 bytes ends at the cap, a read to the end does not end.
        before = len(t.calls(d))
        rc, st, out, err = engine(d, port, "resume", "--thread", "cpa", "--approval", "/dev/zero",
                                  checkpoints=d / "private.sqlite", lite="cpa")
        new = t.steps_of(t.calls(d)[before:])
        if not (rc == 1 and st.get("stopped") == "--approval is over 65536 bytes" and new == []
                and "Traceback" not in err and len(out.strip().splitlines()) == 1):
            bad.append(f"/dev/zero: rc={rc} stopped={st.get('stopped', '')[:80]!r} steps={new} err={err[-60:]!r}")
    rc, st, _, _ = engine(d, port, "state", "--thread", "cpa", checkpoints=d / "private.sqlite")
    waits = rc == 0 and st.get("next") == ["wait_for_approval"]
    ok = not bad and waits
    print(f"FLAG approval-file-refused {'PASS' if ok else 'FAIL'}: still_waiting={waits} failed={json.dumps(bad)[:600]}")
    return ok


def request_file_refused(d, port):
    """L4: `run --request` with a file that is not an object stops with one line, and no ledger run starts."""
    bad = []
    for label, path in bad_files(d).items():
        good, detail = refused_by(d, port, "--request",
                                  lambda p: ("run", "--thread", "cpd", "--request", str(p)), label, path,
                                  checkpoints=d / "request.sqlite", lite="cpd")
        if not good:
            bad.append(detail)
    print(f"FLAG request-file-refused {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:600]}")
    return not bad


def checkpoint_in_repo(d, port):
    """#267, #271: `run`, `resume` and `state` with a --checkpoints path that resolves inside the repository (a plain one, ones that
    reach the same folder through `..`, one through `~` with HOME and USERPROFILE set to a folder of the repository for that run
    only, and one through a symlink outside the repository) print one `stopped` line that says the file lives outside the
    repository, exit 1, run no step and make no file (no -wal or -shm either). A path in the case's temporary folder is not
    refused with that line. Files and the link that a case made are removed. Where no symlink can be made (a Windows runner
    without the right) that case prints a SKIP line."""
    bad = []
    stem = f"in-repo-{os.getpid()}"
    # (label, the --checkpoints text, the file a run without the check would make, the working folder of the run, HOME).
    # `~` runs from the case's folder, outside the repository, so a path that is not expanded is not inside it as written.
    inside = [
        ("plain", str(t.ENGINE / f"{stem}-plain.sqlite"), t.ENGINE / f"{stem}-plain.sqlite", t.ROOT, None),
        ("dots", str(t.ENGINE / "tests" / ".." / f"{stem}-dots.sqlite"), t.ENGINE / f"{stem}-dots.sqlite", t.ROOT, None),
        ("out-and-back", str(t.ROOT / ".." / t.ROOT.name / f"{stem}-back.sqlite"), t.ROOT / f"{stem}-back.sqlite", t.ROOT, None),
        ("relative-out-and-back", f"../{t.ROOT.name}/{stem}-rel.sqlite", t.ROOT / f"{stem}-rel.sqlite", t.ROOT, None),
        ("tilde", f"~/{stem}-home.sqlite", t.ENGINE / f"{stem}-home.sqlite", d, str(t.ENGINE)),
    ]
    link = d / "link-to-engine"
    try:
        os.symlink(t.ENGINE, link, target_is_directory=True)
        inside.append(("symlink", str(link / f"{stem}-link.sqlite"), t.ENGINE / f"{stem}-link.sqlite", t.ROOT, None))
    except (OSError, NotImplementedError, AttributeError) as e:
        print(f"SKIP checkpoint-in-repo symlink case: no symlink here ({type(e).__name__})")

    def made(real):
        return list(real.parent.glob(real.name + "*"))

    def engine_at(cwd, home, args, text, lite):
        """The command of `engine`, run in `cwd` and with HOME and USERPROFILE at `home` when it is given."""
        env = t.home_env(home) if home is not None else dict(os.environ)  # the FLAG home-env-everywhere (#383)
        cmd = [sys.executable, str(t.ENGINE / "interpreter.py"), "--workflow", str(t.ROOT / "workflows" / "morning-check.json"),
               *args, "--checkpoints", text, "--runner",
               f"http://127.0.0.1:{port}", "--key-file", str(d / "key"), "--steps", str(d / "steps.json")]
        if lite:
            cmd += ["--lite-replay", str(d / f"lite-{lite}.json")]
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
        last = (p.stdout.strip().splitlines() or ["{}"])[-1]
        try:
            doc = json.loads(last)
        except ValueError:
            doc = {}
        return p.returncode, doc, p.stdout, p.stderr
    try:
        for label, text, real, cwd, home in inside:
            for args in (("run", "--thread", "cpd"), ("resume", "--thread", "cpa", "--approval", str(d / "none.json")),
                         ("state", "--thread", "cpa")):
                before = len(t.calls(d))
                rc, st, out, err = engine_at(cwd, home, args, text, None if args[0] == "state" else "cpd")
                good = (rc == 1 and "outside the repository" in st.get("stopped", "") and "Traceback" not in err
                        and len(out.strip().splitlines()) == 1 and not made(real) and t.steps_of(t.calls(d)[before:]) == [])
                if not good:
                    bad.append(f"{args[0]} {label}: rc={rc} stopped={st.get('stopped', '')[:60]!r} made={len(made(real))} "
                               f"err={err[-60:]!r}")
        rc, st, _, _ = engine(d, port, "state", "--thread", "cpa", checkpoints=d / "private.sqlite")
        outside_ok = rc == 0 and st.get("next") == ["wait_for_approval"]
    finally:
        for _, _, real, _, _ in inside:
            for left in made(real):
                left.unlink()
        if link.is_symlink():
            link.unlink()
    ok = not bad and outside_ok
    print(f"FLAG checkpoint-in-repo {'PASS' if ok else 'FAIL'}: outside_path_still_runs={outside_ok} failed={json.dumps(bad)[:600]}")
    return ok


def in_repo_before_token(d):
    """#123 (C98.1): a --checkpoints path inside the repository is refused before the Lite token is checked. A path inside
    the repository with a token that the shape rule refuses gives the line of the repository, not the line of the token, and
    the same token with a path outside the repository gives the line of the token (so the token check is on, and the repository
    line is not the token line under another name). main runs in this process, with os.environ holding the token for the call."""
    sys.path.insert(0, str(t.ENGINE))
    import contextlib
    import io
    import morning_check as mc
    token = "two words"  # a space is outside the shape rule
    bad = []
    saved = os.environ.get("LITE_MCP_TOKEN")
    os.environ["LITE_MCP_TOKEN"] = token
    try:
        for label, path in (("inside", t.ENGINE / "in-repo-token-order.sqlite"), ("outside", d / "token-order.sqlite")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = mc.main(["state", "--checkpoints", str(path), "--thread", "tk", "--lite-url", "http://127.0.0.1:9/mcp"],
                             None, None, None)
            lines = out.getvalue().strip().splitlines()
            stopped = json.loads(lines[-1]).get("stopped", "") if lines else ""
            want = mc.IN_REPO_STOP if label == "inside" else mc.LITE_TOKEN_REFUSED
            if rc != 1 or len(lines) != 1 or stopped != want or Path(str(path) + "-wal").exists() or path.exists():
                bad.append(f"{label}: rc={rc} lines={len(lines)} stopped={stopped[:70]!r}")
    finally:
        if saved is None:
            os.environ.pop("LITE_MCP_TOKEN", None)
        else:
            os.environ["LITE_MCP_TOKEN"] = saved
    print(f"FLAG in-repo-before-token {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:400]}")
    return not bad


def resolve_oserror(d):
    """#123 (C92.2): Path.resolve() raising OSError (a loop on Windows 3.13, a path that cannot be read) is handled in both places
    that resolve a --checkpoints path. inside_repo answers False and does not raise, and checkpoint_file raises CheckpointRefused
    whose one line says the path cannot be resolved and names the error type. Path.resolve is replaced for the two calls only and
    put back in the finally (a file that imports unittest is failed by tools/ci_select.py, so unittest.mock is not used)."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    path = d / "never-made" / "c.sqlite"
    saved = Path.resolve
    bad = []

    def refuses(self, *args, **kw):
        raise OSError(errno.ELOOP, "fake resolve failure")
    Path.resolve = refuses
    try:
        try:
            got = mc.inside_repo(path)
        except Exception as e:
            got = f"raised {type(e).__name__}"
        if got is not False:
            bad.append(f"inside_repo: {got}")
        for command in ("state", "run", "resume"):
            try:
                mc.checkpoint_file(path, command).close()
                got = "opened"
            except mc.CheckpointRefused as e:
                got = str(e)
            except Exception as e:
                got = f"raised {type(e).__name__}"
            if "cannot be resolved" not in got or "(OSError)" not in got:
                bad.append(f"checkpoint_file {command}: {got[:120]!r}")
    finally:
        Path.resolve = saved
    print(f"FLAG resolve-oserror {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:500]}")
    return not bad


def in_repo_symlink_loop(d, port):
    """#123 (C92.2): a --checkpoints path through a symlink loop is not a traceback. Both links of this loop are outside the
    repository, so inside_repo answers False for it (the path does not resolve to a place in the repository). A path inside the repository
    would answer True on 3.13, where resolve() raises nothing, and get the in-repo refusal instead, still with no traceback.
    `state` through the engine prints no traceback. Where no symlink
    can be made (a Windows runner without the right) the case prints a SKIP line and passes."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    one, two = d / "loop-one", d / "loop-two"
    try:
        os.symlink(two, one)
        os.symlink(one, two)
    except (OSError, NotImplementedError, AttributeError) as e:
        print(f"SKIP in-repo-symlink-loop: no symlink here ({type(e).__name__})")
        return True
    bad = []
    try:
        path = one / "c.sqlite"
        try:
            got = mc.inside_repo(path)
        except Exception as e:
            got = f"raised {type(e).__name__}"
        if got is not False:
            bad.append(f"inside_repo: {got}")
        # Which line is right depends on the Python: 3.10 to 3.12 resolve() raises RuntimeError for a loop, 3.13 on POSIX raises
        # nothing and hands back a path, which SQLite then cannot open, and Windows 3.13 raises OSError. So ask resolve() here, in
        # the same interpreter the engine runs under, and want the line of the branch it takes. The type name must be in it.
        try:
            path.expanduser().resolve()
            raised = None
        except (OSError, RuntimeError) as e:
            raised = type(e).__name__
        for command in ("state", "run", "resume"):
            rc, st, out, err = engine(d, port, command, "--thread", "cpa", checkpoints=path,
                                      lite=None if command == "state" else "cpd")
            line = st.get("stopped", "")
            if raised:
                right = "cannot be resolved" in line and f"({raised})" in line
            else:
                right = line.startswith("Checkpoint file not opened: ") and "cannot be resolved" not in line and "Error" in line
            if "Traceback" in err or rc != 1 or not right or len(out.strip().splitlines()) != 1:
                bad.append(f"{command}: raised={raised} rc={rc} stopped={line[:90]!r} err={err[-120:]!r}")
    finally:
        for link in (one, two):
            if link.is_symlink():
                link.unlink()
    print(f"FLAG in-repo-symlink-loop {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:500]}")
    return not bad


class RootOs(PosixOs):
    """PosixOs for a process that runs as root: geteuid is 0, and so is the owner of a folder that no case gives an owner."""

    def own_uid(self):
        return 0


class UserOs(PosixOs):
    """PosixOs for a user that is not root, on every system (uid 1000, which owns the folder too)."""

    def own_uid(self):
        return 1000


def posix_folder_root(d):
    """#123 (C6.1): run as root, a folder that root owns and that others can write (a /tmp, 1777) is refused by its mode, and the
    line does not say "set the folder to 0700": the owner is uid 0, which is the user's uid under root, but not a folder to
    chmod. Its line is one line that names the mode and a folder under your own profile."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    sub = d / "pf-root"
    sub.mkdir()
    path = sub / "c.sqlite"
    real_os = mc.os
    mc.os = RootOs(0o1777)
    try:
        try:
            mc.checkpoint_file(path, "run").close()
            got = None
        except mc.CheckpointRefused as e:
            got = e
    finally:
        mc.os = real_os
    ok = (isinstance(got, mc.CheckpointRefused) and "its mode" in str(got) and "your own profile" in str(got)
          and "set the folder to 0700" not in str(got) and "\n" not in str(got) and not path.exists())
    # The control: the same folder (mode 0775) owned by a user that is not root keeps the step, on every system.
    sub = d / "pf-user"
    sub.mkdir()
    mc.os = UserOs(0o775)
    try:
        try:
            mc.checkpoint_file(sub / "c.sqlite", "run").close()
            kept = None
        except mc.CheckpointRefused as e:
            kept = e
    finally:
        mc.os = real_os
    ok = ok and isinstance(kept, mc.CheckpointRefused) and "set the folder to 0700" in str(kept)
    print(f"FLAG checkpoint-folder-root {'PASS' if ok else 'FAIL'}: got={str(got)[:200]!r} user={str(kept)[-60:]!r}")
    return ok


def json_file_limits(d):
    """L4: json_object_file reads a file of exactly the listener's cap, refuses one byte more, and reads a UTF-8 file with
    a byte order mark, which Windows PowerShell 5.1 writes."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    cap = mc.LISTEN_BODY_MAX
    shell = len(json.dumps({"pad": ""}))
    cases = {"at-cap": (json.dumps({"pad": "a" * (cap - shell)}).encode("utf-8"), True),
             "over-cap": (json.dumps({"pad": "a" * (cap - shell + 1)}).encode("utf-8"), False),
             "bom": (b"\xef\xbb\xbf" + json.dumps({"pad": "a"}).encode("utf-8"), True),
             # the serializer check refuses what the checkpoint cannot write, not every deep object: 252 levels is the deepest it writes
             "nested-252": (b'{"a":' * 252 + b"1" + b"}" * 252, True)}
    bad = []
    for label, (body, readable) in cases.items():
        path = d / f"limit-{label}.json"
        path.write_bytes(body)
        doc, stopped = mc.json_object_file(path, "--approval")
        if readable != (isinstance(doc, dict) and stopped is None) or (not readable and str(cap) not in stopped):
            bad.append(f"{label}: size={len(body)} doc={type(doc).__name__} stopped={stopped!r}")
    # An endless file is read to one byte past the cap and refused. The fake has no end and fails on a read with no size,
    # so a whole-file read fails here on every system (the POSIX case of approval-file-refused reads /dev/zero).
    class Endless:
        def __init__(self):
            self.total = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            if size is None or size < 0:
                raise AssertionError("a read with no size of an endless file")
            self.total += size
            return b"0" * size
    endless = Endless()
    mc.open = lambda path, mode="r": endless
    try:
        doc, stopped = mc.json_object_file(d / "endless.json", "--approval")
    finally:
        del mc.open
    if doc is not None or stopped != f"--approval is over {cap} bytes" or endless.total != cap + 1:
        bad.append(f"endless: doc={doc!r} stopped={stopped!r} read={endless.total}")
    print(f"FLAG json-file-limits {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:400]}")
    return not bad


class StubLite(http.server.BaseHTTPRequestHandler):
    """Answers every POST with the body in `server.body`, as `server.mode` says: plain (a Content-Length), short (a
    Content-Length 10 bytes more than the body, then the connection closes) or chunked."""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body, mode = self.server.body, getattr(self.server, "mode", "plain")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if mode in ("held", "endless"):
            # No Content-Length: the body ends when the connection closes. `held` sends the body and then keeps the
            # connection open until the test releases it, so a read that waits for the end waits out the client's 60 s
            # timeout. `endless` sends filler until the client stops reading, and counts what it sent.
            self.end_headers()
            if mode == "held":
                self.wfile.write(body)
                self.wfile.flush()
                self.server.release.wait(120)
                return
            filler = b"a" * 65536
            while self.server.sent < len(body) * 4:
                self.wfile.write(filler)
                self.server.sent += len(filler)
            return
        if mode == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            size = getattr(self.server, "chunk", 65536)
            for start in range(0, len(body), size):
                chunk = body[start:start + size]
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        self.send_header("Content-Length", str(len(body) + (10 if mode == "short" else 0)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ReadSizes:
    """The response of urllib with each size passed to `read` recorded (a read with no size, or a negative one, as infinity)."""

    def __init__(self, resp, sizes):
        self.resp, self.sizes = resp, sizes

    def read(self, size=-1):
        self.sizes.append(float("inf") if size is None or size < 0 else size)
        return self.resp.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self.resp.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self.resp, name)


class QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # the client closes after the cap, so the server's last write can fail


def answer_of_size(size):
    """A good tools/call answer (list_servers with one server) of exactly `size` bytes."""
    def build(pad):
        text = json.dumps({"servers": [{"name": "test-a", "pad": "a" * pad}]})
        return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}).encode("utf-8")
    base = len(build(0))
    body = build(size - base)
    assert len(body) == size, (len(body), size)
    return body


def answer_cap():
    """L2: a Lite answer is read up to LITE_ANSWER_MAX_BYTES."""
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    cap = mc.LITE_ANSWER_MAX_BYTES
    server = QuietServer(("127.0.0.1", 0), StubLite)
    server.release, server.sent = threading.Event(), 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        lite = mc.LiteMCP(f"http://127.0.0.1:{server.server_address[1]}/mcp", "test-token")

        def ask(size, mode="plain"):
            server.body, server.mode = answer_of_size(size), mode
            return lite("list_servers", {})
        at_cap = ask(cap)
        over = ask(cap + 1)
        far_over = ask(cap * 2)
        short = ask(1000, "short")
        chunked = ask(1000, "chunked")
        chunked_at_cap = ask(cap, "chunked")
        chunked_over = ask(cap + 1, "chunked")
        # cap+1 bytes with no Content-Length and the connection held open: the capped read returns at once.
        started = time.monotonic()
        held = ask(cap + 1, "held")
        held_seconds = time.monotonic() - started
        server.release.set()
        # An endless stream: the engine stops reading near the cap, so the server sends little more than the cap.
        server.sent = 0
        endless = ask(cap, "endless")
        # An answer sent in chunks of 100 bytes, read through a wrapped response that records the size of each read: no
        # read asks for more than a block of 64 KiB, whatever the cap is.
        sizes, real_opener = [], mc.OPENER
        mc.OPENER = types.SimpleNamespace(open=lambda *a, **kw: ReadSizes(real_opener.open(*a, **kw), sizes))
        server.chunk = 100
        try:
            small_chunks = ask(300000, "chunked")
        finally:
            mc.OPENER = real_opener
            server.chunk = 65536
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()

    def refused_over(answer):
        return answer.get("status") == "error" and str(cap) in answer.get("message", "") and "servers" not in answer
    read = isinstance(at_cap.get("servers"), list)
    refused = refused_over(over)
    # An answer far over the cap is refused the same way, and a chunked answer is read to the cap as a sized one is.
    far = refused_over(far_over)
    chunked_read = isinstance(chunked.get("servers"), list) and isinstance(chunked_at_cap.get("servers"), list)
    chunked_refused = refused_over(chunked_over)
    # A body shorter than its Content-Length is a dropped call, not a half answer parsed as JSON.
    cut = (short.get("status") == "error" and "IncompleteRead" in short.get("message", "") and "servers" not in short)
    # The bound is on the read itself: a whole read waits for the end of the held connection (60 s), and reads an endless
    # stream to the server's last byte.
    bounded = (refused_over(held) and held_seconds < 20 and refused_over(endless) and server.sent < cap * 2)
    # No read passes more than a block of 64 KiB, so a Lite that sends tiny chunks costs a block of memory at a time.
    blocks = bool(sizes) and max(sizes) <= 65536 and isinstance(small_chunks.get("servers"), list)
    ok = read and refused and far and chunked_read and chunked_refused and cut and bounded and blocks
    print(f"FLAG answer-cap {'PASS' if ok else 'FAIL'}: at_cap_read={read} over_cap={json.dumps(over)[:160]} far_over={far} "
          f"chunked_read={chunked_read} chunked_over={chunked_refused} short_body={json.dumps(short)[:120]} "
          f"held_seconds={held_seconds:.1f} endless_sent={server.sent} (the server's limit is {cap * 4}) "
          f"reads={len(sizes)} largest_read={max(sizes, default=0)}")
    return ok


class WideFileOs(PosixOs):
    """PosixOs, with the one regular file that was there at `identity` (device, inode) read by stat as mode `mode` until
    chmod runs on it: a file made by an older engine under a wide umask, on a system whose stat has no mode (Windows). Any
    other regular file (the new file) reads as 0600, as private_file makes it."""

    def __init__(self, mode, identity):
        super().__init__()
        self.mode, self.identity, self.narrowed = mode, identity, False

    def stat(self, path, *args, **kwargs):
        info = super().stat(path, *args, **kwargs)
        if not stat.S_ISREG(info.st_mode):
            return info
        wide = (info.st_dev, info.st_ino) == self.identity and not self.narrowed
        fields = list(info)
        fields[0] = stat.S_IFREG | (self.mode if wide else 0o600)
        return os.stat_result(fields)

    def chmod(self, path, mode, *args, **kwargs):
        self.narrowed = True
        return os.chmod(path, mode, *args, **kwargs)


class MovedAtTheName(WideFileOs):
    """WideFileOs where, once the SQLite connection is made (FlagsConnect sets `connected`), stat says that the file at the name
    has another inode: another process moved a file over the name between the connect and the first read (M1)."""

    connected = False

    def stat(self, path, *args, **kwargs):
        info = super().stat(path, *args, **kwargs)
        if self.connected and stat.S_ISREG(info.st_mode):
            fields = list(info)
            fields[1] += 1
            return os.stat_result(fields)
        return info


class FlagsConnect:
    """The sqlite3 module of morning_check, whose connect sets `connected` on `fake` once the real connect has returned."""

    def __init__(self, fake):
        self.fake = fake

    def connect(self, *args, **kw):
        conn = sqlite3.connect(*args, **kw)
        self.fake.connected = True
        return conn

    def __getattr__(self, attr):
        return getattr(sqlite3, attr)


class ReadSetsConnected:
    """A SQLite connection whose first execute (the read that checkpoint_file makes at once) sets `connected` on `fake` after the
    real execute has returned: the move of the night happens on that read (#145). All else is the real connection."""

    def __init__(self, conn, fake):
        self.conn, self.fake = conn, fake

    def execute(self, *args, **kw):
        out = self.conn.execute(*args, **kw)
        self.fake.connected = True
        return out

    def __getattr__(self, attr):
        return getattr(self.conn, attr)


class FlagsFirstRead(FlagsConnect):
    """FlagsConnect with the move on the first read and not on the connect."""

    def connect(self, *args, **kw):
        return ReadSetsConnected(sqlite3.connect(*args, **kw), self.fake)


class FirstReadFails(FakeWindows):
    """FakeWindows whose first `icacls /save` of a file fails (the rights cannot be told), and every later call works."""

    failed = False

    def run(self, args, **kw):
        if len(args) > 3 and args[2] == "/save" and not os.path.isdir(str(args[1])) and not self.failed:
            self.failed = True
            self.calls.append([os.path.basename(str(args[0]).replace("\\", "/")).lower(), *map(str, args[1:])])
            return subprocess.CompletedProcess(args, 5, b"", b"")
        return super().run(args, **kw)


def resume_new_file(d, port):
    """#87: `resume` (and so `resume --listen`) of a checkpoint file that other accounts could read gives the night a new file,
    as `run` does, before the approver's token is written, so a handle that another account opened earlier stays on the old
    file. A file that was private already is resumed in place, and `state` never moves the file. Rows:
    - real engine, Linux and macOS (CI only, the lab machine is Windows): a file at 0644 with an early handle open, and a
      SQLite connection open on it (its -wal and -shm names stay), is refused by the first resume with one `stopped` line,
      no token and the mode still 0644; with the connection closed the second resume gives a new file (another inode, mode
      0600), and the early handle does not read the token. A file at 0600 is resumed in place.
    - real engine, Windows (real icacls): a private file is resumed in place; a file with an entry that gives Users read, with
      a handle open on it, is refused with one `stopped` line, nothing written and the old file as it was, still readable (an
      open handle makes the replace fail); with no handle open the second resume gives a new file, and a second name for the
      old file (a hard link, in place of the early handle) never holds the token.
    - POSIX branch on every system (WideFileOs reads a mode that a wide umask gave): 0644 moves, 0600 stays, `state` stays;
      a side file that is still there (another process has the file open) is one refusal with no token written and no
      narrowing, so the second resume moves the night; a file of another owner is refused first. Shape A (`state`, then
      `resume`) and shape B (a `run` refused by a side file, then `resume`) of the review move the night, as the Windows
      branch does too, and a `run` of a readable file moves it with no reset or limit before. A move over the name between
      the connect and the first read is one refusal (M1). A file in WAL mode has its -shm name once checkpoint_file returns,
      on `run` of a file that is there, `resume` in place, `resume` of a readable file and `state` (the read after the
      connect, which a later move by another process looks for).
    - Windows branch on every system (FakeWindows): rights that give Users read move the night, and the file's rights are read
      before any reset; rights that could not be told move it too; private rights stay; a side file refuses the move with the
      old file's rights untouched, so the second resume moves it; an owner that is another account or not readable is refused
      first."""
    import contextlib
    import io
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    bad = []
    hex_token = os.urandom(8).hex()
    token = "Bearer made-up-token-" + hex_token
    needle = hex_token.encode()
    approval = d / "approval-resume-new.json"
    approval.write_text(json.dumps({"jwt_payload": {}, "authorization": token}), encoding="utf-8")

    def identity(path):
        info = os.stat(path)
        return (info.st_dev, info.st_ino)

    def held(path):
        wal = Path(f"{path}-wal")
        return path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")

    def night(name):
        path = d / name
        rc, st, _, err = engine(d, port, "run", "--thread", "cpd", "--request", str(d / "request-cpd.json"), checkpoints=path,
                                lite="cpd")
        if not (rc == 0 and st.get("next") == ["wait_for_approval"]):
            bad.append(f"{name}: the night did not wait: rc={rc} {json.dumps(st)[:80]} err={err[-80:]!r}")
        return path

    def resume(path):
        return engine(d, port, "resume", "--thread", "cpd", "--approval", str(approval), checkpoints=path, lite="cpd")

    if os.name != "nt":
        # Real mode bits, real handle: the branch the CI shards on Linux run.
        wide = night("rn-wide.sqlite")
        wide.chmod(0o644)
        before = identity(wide)
        with open(wide, "rb") as early:
            # Another process holds the file open through SQLite (its -wal and -shm names are there): the first resume is
            # refused, writes nothing and leaves the file at 0644. The second, with that connection closed, moves the night.
            keeper = sqlite3.connect(str(wide))
            keeper.execute("SELECT name FROM sqlite_master").fetchall()
            rc0, st0, out0, err0 = resume(wide)
            first = (rc0 == 1 and st0.get("stopped", "").startswith("Checkpoint file not opened")
                     and len(out0.strip().splitlines()) == 1 and "Traceback" not in err0 and identity(wide) == before
                     and stat.S_IMODE(wide.stat().st_mode) == 0o644 and needle not in held(wide))
            keeper.close()
            rc, st, _, err = resume(wide)
            early.seek(0)
            seen = early.read()
        info = wide.stat()
        if not first:
            bad.append(f"0644 file, a connection open: rc={rc0} stopped={st0.get('stopped', '')[:100]!r} "
                       f"mode={oct(stat.S_IMODE(wide.stat().st_mode))}")
        if not (rc == 0 and identity(wide) != before and needle not in seen and needle in held(wide)
                and stat.S_IMODE(info.st_mode) == 0o600 and err.count("warning:") == 1):
            bad.append(f"0644 file, second try: rc={rc} moved={identity(wide) != before} early_handle_saw_token={needle in seen} "
                       f"in_file={needle in held(wide)} mode={oct(stat.S_IMODE(info.st_mode))} err={err[-80:]!r}")
        if sorted(p.name for p in d.glob("rn-wide.sqlite*")) != ["rn-wide.sqlite"]:
            bad.append(f"0644 file, files left: {sorted(p.name for p in d.glob('rn-wide.sqlite*'))}")
        private = night("rn-private.sqlite")
        before = identity(private)
        rc, st, _, err = resume(private)
        if not (rc == 0 and identity(private) == before and needle in held(private) and "warning" not in err):
            bad.append(f"0600 file: rc={rc} in_place={identity(private) == before} in_file={needle in held(private)} "
                       f"err={err[-80:]!r}")
    else:
        private = night("rn-private.sqlite")
        before = identity(private)
        rc, st, _, err = resume(private)
        if not (rc == 0 and identity(private) == before and needle in held(private) and limited_to_user(private)):
            bad.append(f"private file: rc={rc} in_place={identity(private) == before} in_file={needle in held(private)} "
                       f"err={err[-80:]!r}")
        users = night("rn-users.sqlite")
        grant = ["icacls", str(users), "/grant", "*S-1-5-32-545:(R)"]
        if subprocess.run(grant, capture_output=True).returncode != 0:
            bad.append("the grant of read to Users failed, so the Windows rows prove nothing")
        before, content = identity(users), users.read_bytes()
        with open(users, "rb"):
            rc, st, out, err = resume(users)
        said = st.get("stopped", "")
        if not (rc == 1 and said.startswith("Checkpoint file not opened") and "Traceback" not in err
                and len(out.strip().splitlines()) == 1 and identity(users) == before and users.read_bytes() == content
                and needle not in held(users)
                and sorted(p.name for p in d.glob("rn-users.sqlite*")) == ["rn-users.sqlite"]):
            bad.append(f"handle open: rc={rc} stopped={said[:100]!r} in_place={identity(users) == before} "
                       f"token_written={needle in held(users)}")
        # The refused try left the file as it was, still readable (it was not limited), so with no handle open the second
        # resume moves the night, and the old file (kept by a second name, as an early handle would keep it) never holds the
        # token. A file limited by the first try would look private and be resumed in place.
        still = mc.windows_folder_reason(users, of_file=True) is not None
        aside = d / "rn-users.sqlite.old"
        os.link(users, aside)
        rc, st, _, err = resume(users)
        if not (still and rc == 0 and identity(users) != before and needle in held(users) and needle not in held(aside)
                and limited_to_user(users)):
            bad.append(f"no handle, second try: still_readable={still} rc={rc} moved={identity(users) != before} "
                       f"in_file={needle in held(users)} old_file_has_token={needle in held(aside)} "
                       f"stopped={st.get('stopped', '')[:100]!r}")

    def make(name, rows=("night",)):
        path = d / name
        db = sqlite3.connect(str(path))
        db.execute("CREATE TABLE t (x)")
        db.executemany("INSERT INTO t VALUES (?)", [(r,) for r in rows])
        db.commit()
        db.close()
        return path

    def rows_of(path):
        db = sqlite3.connect(str(path))
        try:
            return [r[0] for r in db.execute("SELECT x FROM t ORDER BY rowid")]
        finally:
            db.close()

    def open_resume(path, command, os_fake=None, win=None):
        """checkpoint_file with a fake os (POSIX branch) or a fake icacls (Windows branch), then the token written as the
        graph writes it: (what checkpoint_file raised, or None)."""
        real = mc.subprocess, mc.os, mc.windows_owner
        if win is not None:
            mc.subprocess = types.SimpleNamespace(run=win.run, SubprocessError=subprocess.SubprocessError)
            mc.windows_owner = win.owner_of
            if os.name != "nt":
                mc.os = NtOs()
        if os_fake is not None:
            mc.os = os_fake
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                conn = mc.checkpoint_file(path, command)
            conn.execute("INSERT INTO t VALUES (?)", (token,))
            conn.commit()
            conn.close()
            return None
        except mc.CheckpointRefused as e:
            return e
        finally:
            mc.subprocess, mc.os, mc.windows_owner = real

    def moved_or_not(label, path, command, want_moved, **fakes):
        """One row: the night moves to a new file (a second name keeps the old file, as an early handle would, and never
        holds the token) or stays in place (both names hold it). open_resume writes the token for `state` too, to show the
        file stayed the same one."""
        aside = Path(f"{path}.old")
        before = identity(path)
        os.link(path, aside)
        got = open_resume(path, command, **fakes)
        moved = identity(path) != before
        wrote = token in rows_of(path)
        old_has = token in rows_of(aside)
        aside.unlink()
        ok = got is None and moved == want_moved and wrote and old_has == (not moved)
        if not ok:
            bad.append(f"{label}: got={got!r} moved={moved} token_in_file={wrote} token_in_old_file={old_has}")
        return got

    # POSIX branch on every system.
    wide = make("rn-fake-wide.sqlite")
    moved_or_not("posix 0644 resume", wide, "resume", True, os_fake=WideFileOs(0o644, identity(wide)))
    wide = make("rn-fake-wide-group.sqlite")
    moved_or_not("posix 0640 resume", wide, "resume", True, os_fake=WideFileOs(0o640, identity(wide)))
    wide = make("rn-fake-0600.sqlite")
    moved_or_not("posix 0600 resume", wide, "resume", False, os_fake=WideFileOs(0o600, identity(wide)))
    wide = make("rn-fake-state.sqlite")
    moved_or_not("posix 0644 state", wide, "state", False, os_fake=WideFileOs(0o644, identity(wide)))
    # A side file that is still there stands for another process that has the old file open: one refusal, no token, rows kept.
    # The old file stays readable (not narrowed), so the second resume, with the side file gone, moves the night.
    wide = make("rn-fake-side.sqlite")
    Path(f"{wide}-shm").write_bytes(b"x")
    before = identity(wide)
    fake = WideFileOs(0o644, before)
    got = open_resume(wide, "resume", os_fake=fake)
    if not (isinstance(got, mc.CheckpointRefused) and str(got).startswith("Checkpoint file not opened")
            and len(str(got).splitlines()) == 1 and identity(wide) == before and rows_of(wide) == ["night"]
            and not fake.narrowed
            and sorted(p.name for p in d.glob("rn-fake-side.sqlite*")) == ["rn-fake-side.sqlite", "rn-fake-side.sqlite-shm"]):
        bad.append(f"posix side file: got={got!r} rows={rows_of(wide)} narrowed={fake.narrowed}")
    Path(f"{wide}-shm").unlink()
    moved_or_not("posix side file, second try", wide, "resume", True, os_fake=fake)
    # The owner is refused first and on its own, with the file as it was.
    wide = make("rn-fake-owner.sqlite")
    other = WideFileOs(0o644, identity(wide))
    real_uid = other.own_uid()
    other.own_uid = lambda: real_uid + 1  # this account reads as another uid than the file's owner, the folder's too
    got = open_resume(wide, "resume", os_fake=other)
    if not (isinstance(got, mc.CheckpointRefused) and "is owned by another account" in str(got) and rows_of(wide) == ["night"]
            and not other.narrowed and sorted(p.name for p in d.glob("rn-fake-owner.sqlite*")) == ["rn-fake-owner.sqlite"]):
        bad.append(f"posix owner: got={got!r} narrowed={other.narrowed}")
    # H1 of the review of #87, shape A: `state` of a readable file first, then `resume`. `state` must leave the file as it is
    # (no chmod, same file) and say so on stderr, so that the resume still reads the sign and moves the night. Narrowed by
    # `state`, the file would look private and the token would be written in place, where an early handle reads it.
    wide = make("rn-fake-a.sqlite")
    before = identity(wide)
    fake = WideFileOs(0o644, before)
    said = io.StringIO()
    real_os = mc.os
    mc.os = fake
    try:
        with contextlib.redirect_stderr(said):
            mc.checkpoint_file(wide, "state").close()
    finally:
        mc.os = real_os
    if not (not fake.narrowed and identity(wide) == before and said.getvalue().count("warning:") == 1
            and "next run or resume" in said.getvalue()):
        bad.append(f"posix state of a readable file: narrowed={fake.narrowed} stderr={said.getvalue()[:100]!r}")
    moved_or_not("posix state, then resume", wide, "resume", True, os_fake=fake)
    # Shape B: a `run` that is refused (a side file is there: a connection holds the file) must not narrow the file either, so
    # the `resume` after it moves the night.
    wide = make("rn-fake-b.sqlite")
    Path(f"{wide}-shm").write_bytes(b"x")
    before = identity(wide)
    fake = WideFileOs(0o644, before)
    got = open_resume(wide, "run", os_fake=fake)
    if not (isinstance(got, mc.CheckpointRefused) and len(str(got).splitlines()) == 1 and identity(wide) == before
            and rows_of(wide) == ["night"] and not fake.narrowed):
        bad.append(f"posix run refused by a side file: got={got!r} narrowed={fake.narrowed}")
    Path(f"{wide}-shm").unlink()
    moved_or_not("posix refused run, then resume", wide, "resume", True, os_fake=fake)
    # A `run` of a readable file moves the night too (its warning line is checked in checkpoint-private, with the real engine).
    wide = make("rn-fake-run.sqlite")
    moved_or_not("posix 0644 run", wide, "run", True, os_fake=WideFileOs(0o644, identity(wide)))
    # M1 of the review of #87: another process moves a file over the name between this one's connect and its first read.
    # checkpoint_file reads at once and compares the file at the name with the one seen before the connect: one refusal.
    # #145: two timings of the move. FlagsConnect makes it from the connect on, so a compare made at any time after the connect
    # sees it. FlagsFirstRead makes it only once the first read has run, so a compare made before that read (the read moved
    # after the compare) misses it and checkpoint_file returns a connection on a file with no name: this row is red then.
    for label, shim in (("on the connect", FlagsConnect), ("on the first read", FlagsFirstRead)):
        wide = make(f"rn-fake-moved-{label.split()[-1]}.sqlite")
        fake = MovedAtTheName(0o600, identity(wide))
        real = mc.os, mc.sqlite3
        mc.os, mc.sqlite3 = fake, shim(fake)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                mc.checkpoint_file(wide, "resume").close()
            got = None
        except mc.CheckpointRefused as e:
            got = e
        finally:
            mc.os, mc.sqlite3 = real
        if not (isinstance(got, mc.CheckpointRefused) and "replaced by another process" in str(got)
                and len(str(got).splitlines()) == 1):
            bad.append(f"file moved between the connect and the first read, move {label}: got={got!r}")
    # N3 of the second review of #97: the read after the connect is the half of M1 that makes the -shm name, and another
    # process's move looks for that name. The fake row above checks the compare only, so without this row a checkpoint_file
    # that compares and does not read fails no case. A file in WAL mode has its -shm name once checkpoint_file returns, on
    # each path that opens one: `run` of a file that is there (moved), `resume` in place, `resume` of a readable file (moved)
    # and `state`. The -shm name is looked at before the connection is closed.
    def wal_made(name):
        path = make(name)
        db = sqlite3.connect(str(path))
        db.execute("PRAGMA journal_mode=WAL")
        db.close()
        return path

    # M1 of the review of #107: the `run` of a path that is not there makes the file, and it is in WAL mode, with its -shm name,
    # before the lock of the folder is let go (else a second `run` finds no side file and moves the night over the name).
    for label, command, mode in (("run", "run", 0o644), ("resume in place", "resume", 0o600),
                                 ("resume of a readable file", "resume", 0o644), ("state", "state", 0o644),
                                 ("run of a path that is not there", "run", 0o600)):
        if label.endswith("not there"):
            wal = d / "rn-shm-fresh.sqlite"
            fake = WideFileOs(mode, None)
        else:
            wal = wal_made(f"rn-shm-{label.split()[0]}-{mode:o}.sqlite")
            fake = WideFileOs(mode, identity(wal))
        real = mc.os
        mc.os = fake
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                conn = mc.checkpoint_file(wal, command)
            there = os.path.lexists(f"{wal}-shm")
            conn.close()
        except mc.CheckpointRefused as e:
            there = f"refused: {e}"
        finally:
            mc.os = real
        if there is not True:
            bad.append(f"-shm name after the open, {label}: {there!r}")
    # Windows branch on every system.
    readable = f"D:PAI(A;;FA;;;{FAKE_SID})(A;;0x1200a9;;;BU)"
    for label, command, win, want in (("rights give Users read", "resume", FakeWindows(file_sddl=readable), True),
                                      ("rights could not be told", "resume", FirstReadFails(), True),
                                      ("rights are private", "resume", FakeWindows(), False),
                                      ("state", "state", FakeWindows(file_sddl=readable), False)):
        path = make(f"rn-win-{label.split()[0]}-{len(label)}.sqlite")
        moved_or_not(f"windows, {label}", path, command, want, win=win)
        if label == "rights give Users read":
            # The file's own rights are read, and nothing else is done to the old file: no reset, no limit.
            names = [c[2] for c in win.calls if c[1] == str(path.resolve())]
            if names != ["/save"]:
                bad.append(f"windows, order of the calls on the file: {names}")
    # A side file refuses the move, and the old file's rights are not touched (no reset, no limit), so the second resume, with
    # the side file gone, reads them again and moves the night. The fake keeps one set of rights for every file, so the second
    # try gets a fresh one, as the real file's rights are what the first try left.
    path = make("rn-win-side.sqlite")
    Path(f"{path}-shm").write_bytes(b"x")
    before = identity(path)
    win = FakeWindows(file_sddl=readable)
    got = open_resume(path, "resume", win=win)
    if not (isinstance(got, mc.CheckpointRefused) and str(got).startswith("Checkpoint file not opened")
            and len(str(got).splitlines()) == 1 and identity(path) == before and rows_of(path) == ["night"]
            and not win.resets(path.resolve()) and not win.limits(path.resolve())):
        bad.append(f"windows side file: got={got!r} rows={rows_of(path)} resets={len(win.resets(path.resolve()))}")
    Path(f"{path}-shm").unlink()
    moved_or_not("windows side file, second try", path, "resume", True, win=FakeWindows(file_sddl=readable))
    # H1 of the review of #87, Windows: a `run` of a readable file is the same as a `resume` of it. It does not reset or limit
    # the old file before the move (an early handle makes the replace fail, and a limited file would look private to the next
    # resume), and a `run` refused by a side file leaves the rights as they were, so the `resume` after it moves the night.
    path = make("rn-win-run-side.sqlite")
    Path(f"{path}-shm").write_bytes(b"x")
    before = identity(path)
    win = FakeWindows(file_sddl=readable)
    got = open_resume(path, "run", win=win)
    if not (isinstance(got, mc.CheckpointRefused) and len(str(got).splitlines()) == 1 and identity(path) == before
            and rows_of(path) == ["night"] and not win.resets(path.resolve()) and not win.limits(path.resolve())):
        bad.append(f"windows run refused by a side file: got={got!r} resets={len(win.resets(path.resolve()))} "
                   f"limits={len(win.limits(path.resolve()))}")
    Path(f"{path}-shm").unlink()
    moved_or_not("windows refused run, then resume", path, "resume", True, win=FakeWindows(file_sddl=readable))
    path = make("rn-win-run.sqlite")
    win = FakeWindows(file_sddl=readable)
    moved_or_not("windows, run of a readable file", path, "run", True, win=win)
    if win.resets(path.resolve()) or win.limits(path.resolve()):
        bad.append("windows, run of a readable file: the old file was reset or limited before the move")
    # The owner is refused first and on its own: the old file's rights are not touched and nothing is copied.
    for label, owner in (("another account", "S-1-5-21-9-9-9-1002"), ("not readable", None)):
        path = make(f"rn-win-owner-{len(label)}.sqlite")
        before = identity(path)
        win = FakeWindows(file_sddl=readable, file_owner=owner)
        got = open_resume(path, "resume", win=win)
        if not (isinstance(got, mc.CheckpointRefused) and ("owns it" in str(got) or "owner could not be read" in str(got))
                and identity(path) == before and rows_of(path) == ["night"] and not win.resets(path.resolve())
                and sorted(p.name for p in d.glob(f"rn-win-owner-{len(label)}.sqlite*")) == [path.name]):
            bad.append(f"windows owner {label}: got={got!r}")
    print(f"FLAG checkpoint-resume-new-file {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:700]}")
    return not bad


class FakeClock:
    """The time module of morning_check as a clock that only the code under test moves: sleep adds to monotonic and returns at
    once, and `on_sleep` (when set) runs first. All else is time."""

    def __init__(self, on_sleep=None):
        self.now, self.sleeps, self.on_sleep = 0.0, 0, on_sleep

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep()
        self.now += seconds

    def __getattr__(self, attr):
        return getattr(time, attr)


class PausesInTheGap:
    """The sqlite3 module of morning_check, whose connect holds thread "A" inside the gap between the connect and its first read
    (the move of another command is forced into that gap) until `release` is set, and logs for each connect which thread
    made it and whether A was in the gap. All else is sqlite3."""

    def __init__(self):
        self.in_gap, self.release, self.gap_open, self.log = threading.Event(), threading.Event(), False, []

    def connect(self, *args, **kw):
        who = threading.current_thread().name
        self.log.append((who, self.gap_open))
        conn = sqlite3.connect(*args, **kw)
        if who == "A":
            self.gap_open = True
            self.in_gap.set()
            # The bound is only so that an engine that never lets B go cannot hang the test: it fails the row, as a
            # connect made while the gap was open does.
            self.release.wait(30)
            self.gap_open = False
        return conn

    def __getattr__(self, attr):
        return getattr(sqlite3, attr)


class FakeMsvcrt:
    """The msvcrt module of morning_check as a system that is not Windows can have it (with fcntl set to None, which is the
    sign of Windows in checkpoint_lock). `locking` keeps (mode, bytes, offset of the descriptor) of each call, and a byte that
    is held is refused with EACCES as the C runtime does."""
    LK_NBLCK, LK_UNLCK = 2, 0

    def __init__(self):
        self.calls, self.held = [], False

    def locking(self, fd, mode, nbytes):
        self.calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        if mode == self.LK_NBLCK:
            if self.held:
                raise OSError(errno.EACCES, "locking violation")
            self.held = True
        else:
            self.held = False


def checkpoint_lock(d):
    """#107: a command that writes (`run`, `resume`) holds the lock of the folder from after the folder checks to the return of
    checkpoint_file, so another command's move cannot fall between a connect and its first read. Rows (the real lock of the
    system running the test: flock on the folder on Linux and macOS, a byte-range lock on a file in the folder on Windows,
    so the Linux and macOS rows run in CI's Linux shards only):
    - forced timing: command A (`resume` in place) is held inside the gap by a fake connect, command B (`run`, which moves
      the night) starts then. B's first connect must not come while A is in the gap, B must wait for the lock (it sleeps
      once, which releases A), and A must return a connection. Without the lock B connects inside the gap and the row fails.
    - deadline: with the lock held by another holder, `run` and `resume` stop at CHECKPOINT_LOCK_WAIT_SECONDS (a fake
      clock) with one `stopped` line that names the folder and the likely cause, and leave the file as it was.
    - `state` takes no lock: it opens while the lock is held, with no wait.
    - the lock is free again after a command returned and after one was refused.
    - the Windows branch on every system (a fake msvcrt, fcntl None): a refused folder gets no lock file, and a free folder
      gets its first byte locked and let go at offset 0.
    - a FIFO or a link at the folder name is refused at once with one `stopped` line (Linux and macOS only)."""
    import contextlib
    import io
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as mc
    bad = []
    folder = d / "lock-rows"
    folder.mkdir(exist_ok=True)
    # checkpoint_file names the folder it resolved (Path.resolve), and on a Windows runner a temp folder given in its 8.3 short
    # form (RUNNER~1) resolves to the long form, so the deadline row compares the line with the resolved folder (#169).
    resolved_folder = folder.resolve()

    def make(name):
        path = folder / name
        db = sqlite3.connect(str(path))
        db.execute("CREATE TABLE t (x)")
        db.execute("INSERT INTO t VALUES ('night')")
        db.commit()
        db.close()
        return path

    def identity(path):
        info = os.stat(path)
        return (info.st_dev, info.st_ino)

    def private_os(path):
        # The file reads as 0600 (a private file is resumed in place) and the folder as 0700, on every system.
        return WideFileOs(0o600, identity(path))

    def attempt(path, command, os_fake=None):
        # With no os_fake the caller has set mc.os (the threads of the first row share one, set once).
        real = mc.os
        if os_fake is not None:
            mc.os = os_fake
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                return mc.checkpoint_file(path, command)
        except mc.CheckpointRefused as e:
            return e
        finally:
            mc.os = real

    # Forced timing.
    path = make("night.sqlite")
    shim = PausesInTheGap()
    clock = FakeClock(on_sleep=shim.release.set)
    outcome = {}

    def command(name, which):
        try:
            outcome[name] = attempt(path, which)
            if hasattr(outcome[name], "close"):
                outcome[name].close()
        except Exception as e:
            outcome[name] = e
        finally:
            if name == "B":
                shim.release.set()

    real = mc.sqlite3, mc.time, mc.os
    mc.sqlite3, mc.time, mc.os = shim, clock, private_os(path)
    try:
        a = threading.Thread(target=command, args=("A", "resume"), name="A")
        a.start()
        if not shim.in_gap.wait(30):
            bad.append("command A never reached the gap")
        b = threading.Thread(target=command, args=("B", "run"), name="B")
        b.start()
        a.join(60)
        b.join(60)
    finally:
        mc.sqlite3, mc.time, mc.os = real
    b_inside = [who for who, gap in shim.log if who == "B" and gap]
    if b_inside or not clock.sleeps or not hasattr(outcome.get("A"), "execute"):
        bad.append(f"two commands: B connected inside A's gap={bool(b_inside)} B waits={clock.sleeps} "
                   f"A={type(outcome.get('A')).__name__} B={type(outcome.get('B')).__name__}")

    # Deadline, and `state` while the lock is held.
    path = make("held.sqlite")
    before = identity(path)
    with mc.checkpoint_lock(folder):
        for which in ("run", "resume"):
            clock = FakeClock()
            mc.time = clock
            try:
                got = attempt(path, which, private_os(path))
            finally:
                mc.time = time
            line = str(got)
            if not (isinstance(got, mc.CheckpointRefused) and len(line.splitlines()) == 1
                    and line.startswith("Checkpoint file not opened: another command has held the lock")
                    and str(resolved_folder) in line and f"{mc.CHECKPOINT_LOCK_WAIT_SECONDS:g} seconds" in line
                    and "stuck" in line and clock.sleeps > 0
                    and mc.CHECKPOINT_LOCK_WAIT_SECONDS <= clock.now < mc.CHECKPOINT_LOCK_WAIT_SECONDS + 1
                    and identity(path) == before):
                bad.append(f"deadline, {which}: got={got!r} slept={clock.sleeps} clock={clock.now}")
        clock = FakeClock()
        mc.time = clock
        try:
            got = attempt(path, "state", private_os(path))
        finally:
            mc.time = time
        if not (hasattr(got, "execute") and clock.sleeps == 0):
            bad.append(f"state while the lock is held: got={got!r} waits={clock.sleeps}")
        if hasattr(got, "close"):
            got.close()
    # Free again: after the holder let go, and after the refusals above.
    clock = FakeClock()
    mc.time = clock
    try:
        got = attempt(path, "resume", private_os(path))
    finally:
        mc.time = time
    if not (hasattr(got, "execute") and clock.sleeps == 0):
        bad.append(f"after the holder let go: got={got!r} waits={clock.sleeps}")
    if hasattr(got, "close"):
        got.close()

    # L1 of the review of #107: the Windows branch on every system (fcntl None is its sign, msvcrt a fake). A folder that the
    # checks refuse gets no lock file, so the lock is taken after folder_refused. A free folder gets its first byte locked
    # and let go, both at offset 0, and the lock file is left there (it holds no data).
    fake_msvcrt = FakeMsvcrt()
    real_modules = mc.fcntl, mc.msvcrt
    mc.fcntl, mc.msvcrt = None, fake_msvcrt
    try:
        shut = d / "lock-win-refused"
        shut.mkdir()
        got = attempt(shut / "c.sqlite", "run", PosixOs(0o777))
        left = sorted(p.name for p in shut.iterdir())
        if not (isinstance(got, mc.CheckpointRefused) and "open to other accounts" in str(got) and left == []
                and not fake_msvcrt.calls):
            bad.append(f"windows lock, refused folder: got={got!r} files={left} locking={fake_msvcrt.calls}")
        free = d / "lock-win-free"
        free.mkdir()
        got = attempt(free / "c.sqlite", "run", PosixOs())
        if hasattr(got, "close"):
            got.close()
        if not (hasattr(got, "execute") and (free / mc.CHECKPOINT_LOCK_NAME).is_file()
                and fake_msvcrt.calls == [(FakeMsvcrt.LK_NBLCK, 1, 0), (FakeMsvcrt.LK_UNLCK, 1, 0)]
                and not fake_msvcrt.held):
            bad.append(f"windows lock, free folder: got={got!r} locking={fake_msvcrt.calls} held={fake_msvcrt.held}")
    finally:
        mc.fcntl, mc.msvcrt = real_modules

    # Low 3 of the review of #107 (Linux and macOS, CI only: a lab machine that is Windows has no FIFO and no flock on a
    # folder): a FIFO at the folder name, and a link to a folder, are refused at once with one `stopped` line. A plain open
    # of a FIFO waits for a writer for ever, and one of a link follows it. The call runs in a thread so that a wait fails the
    # row and does not hang it.
    if os.name != "nt" and hasattr(os, "mkfifo"):
        fifo = d / "lock-fifo"
        os.mkfifo(fifo)
        link = d / "lock-link"
        os.symlink(folder, link)
        for label, where in (("a FIFO", fifo), ("a link to a folder", link)):
            outcome = {}

            def lock_it(where=where, outcome=outcome):
                try:
                    with mc.checkpoint_lock(where):
                        outcome["got"] = "locked"
                except BaseException as e:
                    outcome["got"] = e

            worker = threading.Thread(target=lock_it, daemon=True)
            worker.start()
            worker.join(10)
            if worker.is_alive():
                # Let the waiting open go (a writer that does not block), so that the thread ends.
                try:
                    os.close(os.open(where, os.O_WRONLY | os.O_NONBLOCK))
                except OSError:
                    pass
                worker.join(10)
                bad.append(f"folder is {label}: the open waited")
                continue
            got = outcome.get("got")
            if not (isinstance(got, mc.CheckpointRefused) and len(str(got).splitlines()) == 1
                    and "could not be locked" in str(got) and str(where) in str(got)):
                bad.append(f"folder is {label}: got={got!r}")
    print(f"FLAG checkpoint-lock {'PASS' if not bad else 'FAIL'}: failed={json.dumps(bad)[:700]}")
    return not bad


def main():
    d = lab_folder("lg-cli-guards-")
    runner, port = c.start(d)
    if runner is None:
        print("FLAG setup FAIL: the runner did not answer /health")
        return 1
    results = {}

    def case(name, run):
        # An engine that lacks what a case needs is a FAIL line of that case, and the cases after it still run.
        try:
            results[name] = run()
        except Exception as e:
            print(f"FLAG {name} FAIL: {type(e).__name__}: {str(e)[:160]}")
            results[name] = False
    try:
        case("checkpoint-private", lambda: private(d, port))
        case("checkpoint-folder", lambda: checkpoint_folder(d, port))
        case("checkpoint-not-a-file", lambda: not_a_file(d, port))
        case("checkpoint-existing-file-fake", lambda: existing_file_fake(d))
        case("checkpoint-existing-file", lambda: existing_file_windows(d, port))
        case("checkpoint-new-file", lambda: new_file(d, port))
        case("checkpoint-resume-new-file", lambda: resume_new_file(d, port))
        case("checkpoint-lock", lambda: checkpoint_lock(d))
        case("checkpoint-folder-posix", lambda: posix_folder(d))
        case("checkpoint-limit-failure", lambda: limit_failure(d))
        case("sddl-readers", sddl_readers)
        case("replay-window", lambda: replay_window(d))
        case("lite-required", lambda: lite_required(d, port))
        case("approval-file-refused", lambda: approval_file_refused(d, port))
        case("request-file-refused", lambda: request_file_refused(d, port))
        case("checkpoint-in-repo", lambda: checkpoint_in_repo(d, port))
        case("in-repo-before-token", lambda: in_repo_before_token(d))
        case("in-repo-symlink-loop", lambda: in_repo_symlink_loop(d, port))
        case("resolve-oserror", lambda: resolve_oserror(d))
        case("checkpoint-folder-root", lambda: posix_folder_root(d))
        case("json-file-limits", lambda: json_file_limits(d))
        case("answer-cap", answer_cap)
    finally:
        runner.terminate()
        runner.wait(timeout=15)
    return 0 if all(results.values()) and len(results) == 22 else 1


MADE_FOLDERS = []


def lab_folder(prefix):
    """A temp folder that run_and_clean removes when the run ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix))
    MADE_FOLDERS.append(made)
    return made


def run_and_clean(run, *args, keep_failed=True):
    """Runs run(*args) and removes the folders that lab_folder made once it ends. A run that fails (a result that is not 0, or an
    exception) keeps them and prints their paths, so the failure can be read."""
    code = 1
    try:
        code = run(*args)
        return code
    finally:
        keep = bool(code) and keep_failed
        for made in MADE_FOLDERS:
            if keep:
                print(f"FLAG kept the folder of the failed run: {made}", file=sys.stderr)
            else:
                shutil.rmtree(made, ignore_errors=True)
        MADE_FOLDERS.clear()


if __name__ == "__main__":
    sys.exit(run_and_clean(main))
