"""Runs the missed-run alarm from a SQL Server Agent job step.

    python run_alarm.py --config alarm-host.json

It follows the "Use" section of components/missed-run-alarm/README.md. Python 3.10
or later, standard library only. One check does this, in this order:

1. Take read_started, the time before the first call, and read check_from from the
   state file. A missing state file starts the period `first_lookback_seconds`
   before read_started. A state file that cannot be read stops the check.
2. For each workflow in the schedules file, call dbo.run_ledger_read_runs with
   sqlcmd. A failed call is a workflow_read_errors entry. A missing sqlcmd or a
   connection that cannot be made is read_error. A failed read is never `runs: []`.
3. Take as_of after the last call, write input.json and run alarm.py as its own
   process. Its exit code, its JSON and its time are all checked.
4. Print one line for each alarm, save last-output.json and one line of alarm.log,
   remember the alarms in sent.json, and only then move check_from to read_started.
   A check that failed leaves check_from where it was, so the next check judges
   the same times again.
   Before any of that, refuse to run when the files that decide what the job starts, the
   folder that holds them and, on Linux, every folder above it can be changed by an account
   other than the job's own and administrators (#488). Each path is read as the file it really
   is. The reason is in the output, and the status is `precondition`. The job then reads the
   config, and runs alarm.py and reads the schedules file, by the real paths that it checked.
5. Exit 1 for a new alarm and for any status other than ok or empty. An alarm that
   sent.json already holds (same code, workflow and scheduled_for) exits 0.

The Agent job step fails on exit code 1, and that failure is the alarm: it is in
the job history and in the Windows Application log.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
JUDGED = ("ok", "empty")
SQLCMD_CLIENT_ERROR = "Sqlcmd: Error:"
SQLCMD_QUERY_TIMEOUT = "Query timeout expired"
MESSAGE_LIMIT = 300
JUDGED_LOG_LINE = re.compile(r"^\S+ status=(?:ok|empty) ")
PASSWORD_VARIABLE = "SQLCMDPASSWORD"
TIME_PATTERN = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})?$")

# The file that is running, taken once so that a test can point it at its own copy.
SELF = os.path.abspath(__file__)

# Rights on a Windows file or folder that let an account change what the job runs: write data or add a file (0x2), append
# or add a folder (0x4), write extended attributes (0x10), delete a child (0x40), write attributes (0x100), delete,
# change the rights, take ownership, and the generic write and all rights.
WINDOWS_WRITE_BITS = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x40000000 | 0x10000000
# The rights words that icacls /save writes in place of a number, as SDDL names them.
SDDL_RIGHTS = {
    "GA": 0x10000000, "GR": 0x80000000, "GW": 0x40000000, "GX": 0x20000000,
    "FA": 0x1F01FF, "FR": 0x120089, "FW": 0x120116, "FX": 0x1200A0,
    "SD": 0x10000, "RC": 0x20000, "WD": 0x40000, "WO": 0x80000,
    # SDDL takes these names from the directory-service rights (delete child, list contents). On a folder the same bits are add file
    # (0x2, FILE_ADD_FILE) and add subfolder (0x4, FILE_ADD_SUBDIRECTORY), which is why WINDOWS_WRITE_BITS already holds them. A folder
    # that inherits the defaults of a drive root holds them for Users. Delete child on a folder is the separate bit 0x40.
    "DC": 0x2, "LC": 0x4,
}
# System, Administrators, the built-in administrator account, domain and enterprise admins, and Creator Owner (an entry
# that only gives rights to the account that makes a file inside a folder, so it is trusted as an entry and never as an owner).
TRUSTED_TRUSTEES = ("SY", "BA", "LA", "DA", "EA", "CO", "S-1-5-18", "S-1-5-32-544", "S-1-3-0")
CREATOR_OWNER = ("CO", "S-1-3-0")
# The account that installs Windows updates, by its whole SID. A SID that only begins with it is another account.
TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
ACL_LIMIT_SECONDS = 30
ACE_TEXT = re.compile(r"\(([^()]*)\)")

# One entry for each setting. A name that is not here is a mistake in the file,
# and a misspelled limit that is ignored is worse than a check that stops.
SETTINGS = {
    "server": None,
    "database": "AgentWorkflowsLab",
    "sqlcmd": "sqlcmd",
    "sql_login": None,
    "schedules": "schedules.json",
    "state": "state.json",
    "sent": "sent.json",
    "input": "input.json",
    "output": "last-output.json",
    "log": "alarm.log",
    "alarm_script": "alarm.py",
    "python": None,
    "sqlcmd_login_seconds": 15,
    "sqlcmd_query_seconds": 30,
    "sqlcmd_grace_seconds": 10,
    "alarm_timeout_seconds": 60,
    "first_lookback_seconds": 3600,
}
PATH_SETTINGS = ("schedules", "state", "sent", "input", "output", "log", "alarm_script")
NUMBER_SETTINGS = ("sqlcmd_login_seconds", "sqlcmd_query_seconds", "sqlcmd_grace_seconds", "alarm_timeout_seconds", "first_lookback_seconds")


class SetupProblem(Exception):
    """The check cannot start: a file or a setting is not valid."""

    def __init__(self, messages):
        super().__init__("; ".join(messages))
        self.messages = messages


class CommandMissing(Exception):
    """A program could not be started."""


class CommandTimeout(Exception):
    """A program ran past its time limit and was stopped."""


def utc_now():
    return datetime.now(timezone.utc)


def take_read_started():
    """The time before the first call. The next check starts its period here."""
    return utc_now()


def take_as_of():
    """The time after the last call returns, so no record that was read is newer."""
    return utc_now()


def time_text(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sql_time(moment):
    """A time as the ledger reads it with no setting that changes it: yyyymmdd hh:mm:ss +00:00."""
    return moment.astimezone(timezone.utc).strftime("%Y%m%d %H:%M:%S +00:00")


def parse_time(value, where):
    match = TIME_PATTERN.match(value.strip()) if isinstance(value, str) else None
    if not match or match.group(8) is None:
        raise SetupProblem([f"{where} is not an ISO 8601 time with a UTC offset: {short(repr(value))}"])
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    try:
        if offset == "Z":
            zone = timezone.utc
        else:
            sign = 1 if offset[0] == "+" else -1
            zone = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0").ljust(6, "0")), zone,
        )
    except ValueError as error:
        raise SetupProblem([f"{where} is not a valid time: {short(repr(value))} ({error})"])


def short(text):
    """One line of at most MESSAGE_LIMIT characters."""
    text = " ".join(str(text).split())
    return text if len(text) <= MESSAGE_LIMIT else text[: MESSAGE_LIMIT - 3] + "..."


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig", errors="replace")


def read_json_file(path, what):
    """The JSON in a file, or a SetupProblem that names the file and says what went wrong."""
    name = os.path.basename(path)
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        raise SetupProblem([f"{what} {name} does not exist"])
    except OSError as error:
        raise SetupProblem([f"{what} {name} cannot be read: {error.strerror}"])
    try:
        return json.loads(decode(data))
    except ValueError as error:
        raise SetupProblem([f"{what} {name} is not JSON: {error}"])


def write_json(path, doc):
    """Write the file in one step, so a stop never leaves half a file."""
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(doc, indent=2) + "\n")
    os.replace(temporary, path)


def settings_with_a_nul(config):
    """The path settings, and python, that hold a NUL character. No file has such a name, and a later read of one would crash
    the job or start nothing, so load_config refuses it with the name of the setting (#560)."""
    return [name for name in PATH_SETTINGS + ("python",) if isinstance(config[name], str) and "\0" in config[name]]


def load_config(path):
    doc = read_json_file(path, "the config")
    if not isinstance(doc, dict):
        raise SetupProblem([f"the config {os.path.basename(path)} is not a JSON object"])
    problems = [f"the config has a setting that this script does not know: {name}" for name in sorted(doc) if name not in SETTINGS]
    config = dict(SETTINGS)
    config.update({name: value for name, value in doc.items() if name in SETTINGS})
    if not isinstance(config["server"], str) or not config["server"].strip():
        problems.append("the config has no server")
    if not isinstance(config["database"], str) or not config["database"].strip():
        problems.append("the config has no database")
    for name in NUMBER_SETTINGS:
        value = config[name]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            problems.append(f"the config setting {name} is not a whole number above 0: {short(repr(value))}")
    sqlcmd = config["sqlcmd"]
    if isinstance(sqlcmd, str):
        sqlcmd = [sqlcmd]
    if not isinstance(sqlcmd, list) or not sqlcmd or not all(isinstance(part, str) and part for part in sqlcmd):
        problems.append("the config setting sqlcmd is not a program name or a list of strings")
    if config["python"] is not None and not isinstance(config["python"], str):
        problems.append("the config setting python is not a path")
    if config["sql_login"] is not None and (not isinstance(config["sql_login"], str) or not config["sql_login"]):
        problems.append("the config setting sql_login is not a login name")
    for name in PATH_SETTINGS:
        if not isinstance(config[name], str) or not config[name]:
            problems.append(f"the config setting {name} is not a path")
    problems.extend(f"the config setting {name} holds a NUL character" for name in settings_with_a_nul(config))
    if problems:
        raise SetupProblem(problems)
    folder = os.path.dirname(os.path.abspath(path))
    config["sqlcmd"] = sqlcmd
    config["python"] = config["python"] or sys.executable
    for name in PATH_SETTINGS:
        config[name] = os.path.join(folder, config[name])
    return config


SDDL_START = re.compile(r"^(?:O:(S-[0-9-]+|[A-Z]{2}))?(?:G:(?:S-[0-9-]+|[A-Z]{2}))?D:")
# OWNER RIGHTS, by its SDDL name and by its SID.
OWNER_RIGHTS = ("OW", "S-1-3-4")


def trusted_trustee(trustee, trusted_sid):
    """Whether trustee, a two letter name or a SID, is the job's account (trusted_sid) or one that the check trusts."""
    return trustee in TRUSTED_TRUSTEES or trustee == TRUSTED_INSTALLER_SID or trustee == trusted_sid


def trusted_owner(owner, trusted_sid):
    """Whether owner may own a checked file or folder. Creator Owner is trusted as an entry only: no token holds it, so it gives
    nobody the rights of an owner, and only an account that can restore files can set it as the owner (#526)."""
    return owner not in CREATOR_OWNER and trusted_trustee(owner, trusted_sid)


def owner_reason(sddl, trusted_sid):
    """Why the owner in front of the DACL of sddl is refused, or None when it is the job's account or trusted.

    The owner of a file or folder can change its rights unless an OWNER RIGHTS entry takes that away, so an owner that is not
    trusted can give itself write and then replace what the job runs. An owner that is not given is refused too (#488).
    Raises ValueError for a form that writers_in_sddl does not read."""
    start = SDDL_START.match(sddl)
    if not start:
        raise ValueError("no DACL")
    owner = start.group(1)
    if owner is None:
        return "its owner could not be read"
    return None if trusted_owner(owner, trusted_sid) else f"its owner {owner} is not trusted"


def writers_in_sddl(sddl, trusted_sid):
    """The trustees in a DACL that can change the object and are not trusted, in the order they are listed.

    sddl is the DACL as icacls /save writes it, and may have the owner in front of it as SDDL writes it (O:BA, then the
    DACL). Only an allow entry counts, and an entry that is inherit-only gives nothing on the object itself. A deny entry is
    ignored, so a deny that hides a grant still refuses: the safe side. An object allow entry (OA) counts for any trustee
    that is not trusted, whatever its object rights. A null DACL gives every account full control, so Everyone is the writer.
    OWNER RIGHTS (OW) gives its rights to whoever owns the object, so it stands for the owner: it is trusted when the owner
    is trusted, and it is a writer, named with its owner, when the owner is anyone else or is not given (#488).
    Raises ValueError for a form it does not read.
    """
    start = SDDL_START.match(sddl)
    if not start:
        raise ValueError("no DACL")
    owner = start.group(1)
    if "NO_ACCESS_CONTROL" in sddl:
        return ["WD"]

    def is_trusted(trustee):
        return trusted_trustee(trustee, trusted_sid)

    found = []
    for body in ACE_TEXT.findall(sddl):
        parts = body.split(";")
        if len(parts) != 6:
            raise ValueError(f"an entry with {len(parts)} parts")
        kind, flags, rights, _, _, trustee = parts
        if kind not in ("A", "OA") or "IO" in [flags[index:index + 2] for index in range(0, len(flags), 2)]:
            continue
        if kind == "OA":
            mask = WINDOWS_WRITE_BITS
        elif rights.lower().startswith("0x"):
            mask = int(rights, 16)
        else:
            mask = 0
            for index in range(0, len(rights), 2):
                word = rights[index:index + 2]
                if word not in SDDL_RIGHTS:
                    raise ValueError(f"the right {word} is not known")
                mask |= SDDL_RIGHTS[word]
        if trustee in OWNER_RIGHTS:
            trusted = owner is not None and trusted_owner(owner, trusted_sid)
            trustee = f"{trustee} (owned by {owner})" if owner else f"{trustee} (no owner is given)"
        else:
            trusted = is_trusted(trustee)
        if mask & WINDOWS_WRITE_BITS and not trusted:
            found.append(trustee)
    return found


def windows_owner(path):
    """The owner of path as SDDL writes it (a two letter name such as BA, or a SID), or None when Windows does not say.
    icacls /save writes the DACL and not the owner, so the owner is read here, by SID and so in no language (#488)."""
    try:
        import ctypes
        from ctypes import wintypes
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        owner_information = 1
        advapi.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        needed = wintypes.DWORD(0)
        advapi.GetFileSecurityW(path, owner_information, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        descriptor = ctypes.create_string_buffer(needed.value)
        if not advapi.GetFileSecurityW(path, owner_information, descriptor, needed, ctypes.byref(needed)):
            return None
        text = ctypes.c_void_p()
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, owner_information, ctypes.byref(text), None):
            return None
        try:
            value = ctypes.wstring_at(text.value)
        finally:
            kernel.LocalFree(text)
    except (AttributeError, OSError, ValueError):
        return None
    found = re.match(r"^O:(S-[0-9-]+|[A-Z]{2})$", value)
    return found.group(1) if found else None


def system_tool(name):
    """The full path of a program of Windows. A bare name is found through the working folder and the search path, and an
    account that can write a folder on either can put a program of its own there that says the folder is safe (#488)."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name)


def windows_user_sid():
    """The SID of the account that runs this check, or None when whoami does not say."""
    try:
        code, text, _ = run_process([system_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"], ACL_LIMIT_SECONDS, "whoami")
    except (CommandMissing, CommandTimeout):
        return None
    fields = text.strip().strip('"').split('","')
    return fields[-1] if code == 0 and len(fields) == 2 else None


def windows_reason(path):
    """Why accounts other than the job's own and administrators can change path, or why its owner is refused, or None. icacls
    /save writes SIDs and the owner is read by SID, so the answer does not depend on the language of Windows."""
    work = tempfile.mkdtemp(prefix="alarm-acl-")
    try:
        saved = os.path.join(work, "acl.txt")
        try:
            code, _, _ = run_process([system_tool("icacls.exe"), path, "/save", saved], ACL_LIMIT_SECONDS, "icacls")
            if code != 0:
                return f"its rights could not be read: icacls exit code {code}"
            with open(saved, "rb") as handle:
                data = handle.read()
            # icacls /save writes UTF-16-LE with no byte order mark, which decode() takes for UTF-8. It is told from the bytes as a
            # whole (a mark, or a zero byte anywhere: the DACL line is ASCII, so each of its characters has a zero high byte, and
            # UTF-8 text holds none), not from the second byte: a leaf name that starts at U+0100 or above (Cyrillic, CJK, emoji)
            # has no zero there, and the text would be read as UTF-8 and refused as "icacls wrote no DACL". A mark of either
            # order is read through "utf-16", which takes the order from the mark. Text of an odd length that is read as UTF-16
            # is refused as "cannot be decoded". The text is split at the line feed only: splitlines() also breaks at
            # U+0085, U+2028 and U+2029, which a Windows name may hold, and that moves the DACL line (#65).
            if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
                text = data.decode("utf-16")
            elif b"\x00" in data:
                text = data.decode("utf-16-le")
            else:
                text = decode(data)
            lines = text.split("\n")
        except UnicodeDecodeError:
            return "its rights could not be read: icacls wrote text that cannot be decoded"
        except (CommandMissing, CommandTimeout, OSError) as error:
            return f"its rights could not be read: {short(error)}"
        # icacls /save writes the name of the path, then its DACL. The name line is skipped by position: a path on drive D has
        # a name that itself starts with "D:", and a search for the first such line would read the name as the DACL.
        sddl = lines[1].strip() if len(lines) > 1 and lines[1].startswith("D:") else None
        if sddl is None:
            return "its rights could not be read: icacls wrote no DACL"
        try:
            owner = windows_owner(path)
            with_owner = f"O:{owner}{sddl}" if owner else sddl
            job_sid = windows_user_sid()
            writers = writers_in_sddl(with_owner, job_sid)
            owner_problem = owner_reason(with_owner, job_sid)
        except ValueError as error:
            return f"its rights could not be read: {short(error)}"
        reasons = [owner_problem] if owner_problem else []
        if writers:
            reasons.append(f"it can be changed by {', '.join(writers)}")
        return ", and ".join(reasons) if reasons else None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def posix_reason(path, parent=False):
    """Why a group or another account can change path, or None. The owner counts when it is neither root nor this account.

    A parent folder, which holds the folder of the files and not the files, may be writable by a group or every account when
    it has the sticky bit and root or this account owns it, as /tmp does: an account there can add its own entries and cannot
    rename or remove another account's folder. Without the sticky bit it can, and so it can replace the install (#488).
    """
    try:
        info = os.stat(path)
    except OSError as error:
        return f"its rights could not be read: {error.strerror}"
    sticky = parent and info.st_mode & stat.S_ISVTX and info.st_uid in (0, os.geteuid())
    reasons = []
    if info.st_mode & stat.S_IWGRP and not sticky:
        reasons.append("its group or an ACL entry can write it")
    if info.st_mode & stat.S_IWOTH and not sticky:
        reasons.append("every account can write it")
    if info.st_uid not in (0, os.geteuid()):
        reasons.append("another account owns it")
    return ", and ".join(reasons) if reasons else None


def others_can_write(path, parent=False):
    """The reason an account that the job does not trust can change path, or None. On Windows that is any account but the
    job's own, SYSTEM and administrators. Elsewhere it is the group, the world, and an owner that is neither root nor this account.
    parent is a folder above the folder of the files, which only a system with modes reads."""
    return windows_reason(path) if os.name == "nt" else posix_reason(path, parent)


def files_to_check(config, config_path):
    """(what, path) of each file that decides what the job starts or judges."""
    return [
        ("run_alarm.py", SELF),
        ("the config", config_path),
        ("alarm.py", config["alarm_script"]),
        ("the schedules file", config["schedules"]),
    ]


def real_path(path):
    """The file or folder that path reaches, with every link followed. A link in the folder is read by what it points to, and
    the rights of the link say nothing about the file that the job runs (#488)."""
    return os.path.realpath(path)


def parent_folders(folder):
    """Every folder above folder, nearest first, up to the root. A system with modes only: a rename into a folder needs write
    on that folder, so an account that can write any of them can move the install away. Windows reads the folder of each
    file only, because the root of a drive lets every account add folders and each install would be refused."""
    found = []
    while os.name != "nt" and os.path.dirname(folder) != folder:
        folder = os.path.dirname(folder)
        found.append(folder)
    return found


# The setting that names each checked file that the job starts or reads again after the check, by the label of files_to_check.
CHECKED_SETTINGS = {"alarm.py": "alarm_script", "the schedules file": "schedules"}


def read_key(target, parent):
    """What the check has read of a folder: the folder and the rule it was read by. A folder above the install that is read by the
    sticky rule is read again by the strict rule when it also holds a file, so the order of the files never changes the result (#560)."""
    return (target, parent)


def check_files_are_not_writable(config, config_path):
    """A settings file in the folder names the Python, the sqlcmd and the alarm script to start, and the schedules file decides
    what is judged. An account that can change them, the folder or a folder above it can change what the job runs (#488).
    Each path is read as the file it really is. Refuse, and say why. The reason comes before the path, so a long path never cuts it.

    config_path is already the real path of the config, which the job read, so it is read as it is. Return the real paths of the
    files that the job starts or reads after this check, by setting name: the job uses those paths and not the ones as written,
    so a link that is changed after the check changes nothing (#526)."""
    seen = set()
    problems = []
    rights = False
    resolved = {}
    for what, given in files_to_check(config, config_path):
        path = given if given == config_path else real_path(given)
        if what in CHECKED_SETTINGS:
            resolved[CHECKED_SETTINGS[what]] = path
        folder = os.path.dirname(path)
        targets = [(path, what, False), (folder, "the folder", False)]
        targets.extend((above, "a parent folder", True) for above in parent_folders(folder))
        for target, label, parent in targets:
            key = read_key(target, parent)
            # A folder that the strict read already judged is judged by the sticky rule too, so it is not named twice.
            if key in seen or read_key(target, False) in seen:
                continue
            seen.add(key)
            if not os.path.exists(target):
                problems.append(f"refusing to run, {label} does not exist: {target}")
                continue
            reason = others_can_write(target, parent)
            if reason:
                rights = True
                problems.append(f"refusing to run, {label}: {reason}: {target}")
    if rights:
        problems.append("only the account that runs the job and administrators may change these files and folders: see the README, Install step 2 (icacls on Windows, chown and chmod on Linux)")
    if problems:
        raise SetupProblem(problems)
    return resolved


def last_judged_line(config):
    """The last alarm.log line of a check that judged a period (status ok or empty), or None.

    A first install, or a first check that stopped on a setup problem, has none. A line of a check that
    judged nothing is not an earlier check, or a mistake in schedules.json on the first day would block
    the first good check for ever.
    """
    last = None
    try:
        with open(config["log"], encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if JUDGED_LOG_LINE.match(line):
                    last = line
    except FileNotFoundError:
        return None
    except OSError as error:
        raise SetupProblem([f"the log {os.path.basename(config['log'])} cannot be read: {error.strerror}"])
    return last


def state_missing_message(config, line):
    """What to write by hand. The check_from of the line is safe, because the next check judges that period again.

    The values come first and the reason last, because short cuts a message at 300 characters and a longer log or state
    file name must remove only the reason, never a value (#54).
    A line from before read_started was logged has only check_from, so that stays the value that is always named.
    """
    fields = dict(field.split("=", 1) for field in line.split()[1:] if "=" in field)
    state = os.path.basename(config["state"])
    log = os.path.basename(config["log"])
    values = f"check_from={fields.get('check_from')} is safe"
    if "read_started" in fields:
        values += f", read_started={fields['read_started']} is exact"
    return (
        f"write check_from in {state} by hand ({values}): "
        f"the state file {state} does not exist, but {log} shows an earlier check that judged a period, "
        f"and the values are those of its last ok or empty line"
    )


def load_state(config, read_started):
    """check_from: the period starts where the last good check began."""
    if not os.path.exists(config["state"]):
        line = last_judged_line(config)
        if line is not None:
            # The times between the last good check and a fresh lookback would never be judged, and nothing would say so.
            raise SetupProblem([state_missing_message(config, line)])
        return read_started - timedelta(seconds=config["first_lookback_seconds"])
    doc = read_json_file(config["state"], "the state file")
    if not isinstance(doc, dict) or "check_from" not in doc:
        raise SetupProblem([f"the state file {os.path.basename(config['state'])} has no check_from"])
    return parse_time(doc["check_from"], "check_from in the state file")


def check_login_password(config):
    """A SQL login needs its password in the environment. Without it sqlcmd stops to ask on a console that is not there."""
    if config["sql_login"] and not os.environ.get(PASSWORD_VARIABLE):
        raise SetupProblem([
            f"sql_login is set and the environment variable {PASSWORD_VARIABLE} is missing or empty, "
            "so sqlcmd would stop to ask for a password"
        ])


def load_schedules(config):
    schedules = read_json_file(config["schedules"], "the schedules file")
    if not isinstance(schedules, list):
        raise SetupProblem([f"the schedules file {os.path.basename(config['schedules'])} is not a JSON list"])
    return schedules


def alarm_key(alarm):
    return (alarm.get("code"), alarm.get("workflow"), alarm.get("scheduled_for"))


def load_sent(config):
    """The alarms that an earlier check already raised, as a list of {code, workflow, scheduled_for}."""
    if not os.path.exists(config["sent"]):
        return []
    doc = read_json_file(config["sent"], "the sent file")
    entries = doc.get("sent") if isinstance(doc, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise SetupProblem([f"the sent file {os.path.basename(config['sent'])} does not hold a list named sent"])
    return entries


def workflow_names(schedules):
    names = []
    for schedule in schedules:
        name = schedule.get("workflow") if isinstance(schedule, dict) else None
        if isinstance(name, str):
            names.append(name)
    return names


def longest_due(schedules):
    """The longest due_within_seconds, so the read holds the runs of every time that can be judged."""
    longest = 0
    for schedule in schedules:
        value = schedule.get("due_within_seconds") if isinstance(schedule, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > longest:
            longest = value
    return longest


def window_start(check_from, schedules):
    start = check_from - timedelta(seconds=longest_due(schedules))
    return start.replace(microsecond=0)


def window_end(read_started):
    return read_started + timedelta(hours=1)


def literal(text):
    return text.replace("'", "''")


def read_query(workflow, start, end):
    return (
        "SET NOCOUNT ON; EXECUTE dbo.run_ledger_read_runs"
        f" @workflow_name = N'{literal(workflow)}',"
        f" @window_start = '{sql_time(start)}',"
        f" @window_end = '{sql_time(end)}',"
        " @as_json = 1;"
    )


def sqlcmd_command(config, query):
    """-b: an error is exit code 1. -x: a $(name) in a workflow name is text, not a scripting or environment variable. -y 0: the JSON is not cut at 256 characters,
    and sqlcmd prints no header line with it. There is no -h -1: sqlcmd 17 stops with "The -h and the -y 0 options are mutually exclusive".
    -f 65001: the output is UTF-8, so a workflow name with a letter outside ASCII reaches alarm.py as written,
    and not in the code page of the console, which decode would turn into replacement characters.

    The login is Windows authentication, or a SQL login whose password sqlcmd reads from the environment
    variable SQLCMDPASSWORD. The password is never an argument, which every user of the host could read.

    The joined forms are refused like the two-argument ones: the sqlcmd utility of the ODBC Driver 17 package, build 15.0.4298.1,
    stops with the same message, before it connects, for -h-1 and -y0 and for -W with -y. Nothing here passes -W.
    """
    login = ["-U", config["sql_login"]] if config["sql_login"] else ["-E"]
    return config["sqlcmd"] + ["-S", config["server"], "-d", config["database"]] + login + [
        "-b", "-x", "-y", "0", "-f", "65001",
        "-l", str(config["sqlcmd_login_seconds"]), "-t", str(config["sqlcmd_query_seconds"]), "-Q", query,
    ]


def sqlcmd_environment(config, environ=None):
    """The environment of a sqlcmd call: the step's own, without any variable whose name starts with SQLCMD, and with SQLCMDPASSWORD
    set when the login is a SQL login (#133). sqlcmd reads its options from those variables. SQLCMDHEADERS makes it refuse every -y 0 call
    (exit code 1, the -h message, as the sqlcmd utility of the ODBC Driver 17 package does), and SQLCMDINI runs a script before the query,
    so a host or job account that sets one would fail or change every read. Windows names are not case sensitive, so the compare is not."""
    source = os.environ if environ is None else environ
    environment = {name: value for name, value in source.items() if not name.upper().startswith("SQLCMD")}
    if config["sql_login"]:
        environment[PASSWORD_VARIABLE] = source[PASSWORD_VARIABLE]
    return environment


def sqlcmd_time_limit(config):
    return config["sqlcmd_login_seconds"] + config["sqlcmd_query_seconds"] + config["sqlcmd_grace_seconds"]


def run_process(command, timeout, label, env=None):
    """(exit code, standard output as text, standard error as text). Never waits past timeout. env is the child's environment, or None for this one."""
    program = shutil.which(command[0])
    if program is None:
        raise CommandMissing(f"{label} was not found")
    try:
        result = subprocess.run([program] + command[1:], capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise CommandTimeout(f"{label} did not finish in {timeout} seconds")
    except OSError as error:
        raise CommandMissing(f"{label} could not be started: {error.strerror}")
    return result.returncode, decode(result.stdout), decode(result.stderr)


def is_unreachable(text):
    """A client error, such as a login that failed or a server that did not answer, as sqlcmd prints it."""
    return SQLCMD_CLIENT_ERROR in text and SQLCMD_QUERY_TIMEOUT not in text


def read_result(code, text):
    """(runs, error, unreachable). A failed read has runs None and an error, and is never an empty list."""
    if code != 0:
        return None, f"sqlcmd exited with code {code}: {short(text)}", is_unreachable(text)
    try:
        doc = json.loads(text)
    except ValueError:
        return None, f"the result is not one JSON object: {short(text)}", False
    if not isinstance(doc, dict):
        return None, f"the result is not one JSON object: {short(text)}", False
    status = doc.get("status")
    runs = doc.get("runs")
    if status == "ok" and isinstance(runs, list):
        return runs, None, False
    if status == "empty" and runs == []:
        return runs, None, False
    return None, f"the result has status {short(repr(status))} and runs {short(repr(runs))}", False


def read_workflow(config, workflow, start, end):
    """(runs, error, unreachable) for one workflow."""
    command = sqlcmd_command(config, read_query(workflow, start, end))
    try:
        code, stdout, stderr = run_process(command, sqlcmd_time_limit(config), "sqlcmd", sqlcmd_environment(config))
    except CommandMissing as error:
        return None, str(error), True
    except CommandTimeout as error:
        return None, str(error), False
    return read_result(code, stdout.strip() or stderr.strip())


def read_all(config, schedules, check_from, read_started):
    """(runs, read_error, workflow_read_errors). The calls stop at the first one that cannot reach the ledger."""
    start = window_start(check_from, schedules)
    end = window_end(read_started)
    runs = []
    errors = {}
    for workflow in workflow_names(schedules):
        found, error, unreachable = read_workflow(config, workflow, start, end)
        if unreachable:
            return [], f"the ledger could not be reached: {error}", {}
        if error is not None:
            errors[workflow] = f"the call for {workflow} failed: {error}"
        else:
            runs.extend(found)
            errors[workflow] = None
    return runs, None, errors


def failure_document(status, messages, check_from, as_of):
    return {
        "status": status,
        "continue": False,
        "alarm": True,
        "check_from": time_text(check_from) if check_from else None,
        "as_of": time_text(as_of),
        "occurrences": [],
        "alarms": [],
        "paused": [],
        "unread_workflows": [],
        "unmatched_runs": [],
        "unexpected_workflows": [],
        "messages": [short(message) for message in messages],
    }


def continue_matches_status(output):
    """Only a check with nothing to say continues. A broken alarm.py that says empty and stop is not trusted."""
    return output["continue"] == (output["status"] == "empty")


def ok_lists_an_alarm(output):
    """Status ok means at least one alarm. An exit code of 1 with an ok that lists none would be an alarm that nobody can read."""
    return output["status"] != "ok" or bool(output.get("alarms"))


def judged_document(text, code, check_from, as_of):
    """The alarm.py output when it follows its contract, or a failure document that says how it did not."""
    try:
        output = json.loads(text)
    except ValueError:
        output = None
    contract = (
        isinstance(output, dict)
        and output.get("status") in STATUS_WORDS
        and isinstance(output.get("continue"), bool)
        and isinstance(output.get("alarms", []), list)
    )
    if not contract:
        return failure_document("error", [f"alarm.py exit code {code} and its output is not its output document: {short(text)}"], check_from, as_of)
    if code != (0 if output["continue"] else 1):
        return failure_document("error", [f"alarm.py exit code {code} does not match continue {output['continue']}"], check_from, as_of)
    if not continue_matches_status(output):
        return failure_document("error", [f"alarm.py status {short(repr(output['status']))} does not match continue {output['continue']}"], check_from, as_of)
    if not ok_lists_an_alarm(output):
        return failure_document("error", ["alarm.py status 'ok' lists no alarm"], check_from, as_of)
    return output


def run_alarm_process(config, check_from, as_of):
    command = [config["python"], "-I", config["alarm_script"], config["input"]]
    try:
        code, stdout, stderr = run_process(command, config["alarm_timeout_seconds"], "alarm.py")
    except CommandMissing as error:
        return failure_document("error", [f"alarm.py could not be run: {error}"], check_from, as_of)
    except CommandTimeout as error:
        return failure_document("error", [f"alarm.py was stopped: {error}"], check_from, as_of)
    if not stdout.strip():
        return failure_document("error", [f"alarm.py exit code {code} and it wrote no output: {short(stderr)}"], check_from, as_of)
    return judged_document(stdout, code, check_from, as_of)


def new_alarms(alarms, sent):
    held = {alarm_key(entry) for entry in sent}
    return [alarm for alarm in alarms if alarm_key(alarm) not in held]


def exit_code(status, new):
    """0 only for a judged period with no alarm that has not been raised before."""
    if status not in JUDGED:
        return 1
    return 1 if new else 0


def moves_state(status):
    """check_from moves only after a check that judged the period. Any other status judged nothing, or not all of it."""
    return status in JUDGED


def next_check_from(read_started, as_of):
    return read_started


def judge_limit(read_started, as_of):
    """The last deadline that this check judges. A run that finished after the read began is not in the records, so a deadline
    between read_started and as_of is left for the next check, whose period starts at read_started (#497)."""
    return read_started


def updated_sent(sent, alarms, new, status, unread=()):
    """The sent list after this check. A schedule_off that no longer holds is dropped, so a later switch-off is raised again.

    alarm.py lists a schedule_off from the schedules alone, before it looks at any run, so its alarm list is exact for
    that code in an unavailable check when some workflows could not be read (unread is not empty). A schedule switched
    on while another workflow's read fails is dropped then, or its next switch-off would print REPEAT and exit 0.
    When the whole read fails, alarm.py judged no schedule and lists no alarm, so nothing is dropped.
    """
    entries = list(sent)
    if status in JUDGED or (status == "unavailable" and unread):
        still_off = {alarm.get("workflow") for alarm in alarms if alarm.get("code") == "schedule_off"}
        entries = [entry for entry in entries if entry.get("code") != "schedule_off" or entry.get("workflow") in still_off]
    entries.extend(
        {"code": alarm.get("code"), "workflow": alarm.get("workflow"), "scheduled_for": alarm.get("scheduled_for")} for alarm in new
    )
    return entries


def report_lines(output, new):
    lines = []
    fresh = {id(alarm) for alarm in new}
    for alarm in output.get("alarms", []):
        label = "ALARM" if id(alarm) in fresh else "REPEAT"
        lines.append(f"{label} {alarm.get('code')} {short(alarm.get('message'))}")
    if output["status"] not in JUDGED:
        # An alarm is already printed above, and the messages repeat it.
        said = {alarm.get("message") for alarm in output.get("alarms", [])}
        lines.extend(f"PROBLEM {output['status']}: {short(message)}" for message in output.get("messages", []) if message not in said)
    return lines


def save_output(path, output):
    write_json(path, output)


def append_log(path, line):
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def save_sent(path, entries):
    write_json(path, {"sent": entries})


def advance_state(path, check_from):
    write_json(path, {"check_from": time_text(check_from)})


def settle(config, output, sent, read_started, as_of, stdout):
    """Report the check, keep what it found, and only then move the period. Returns the exit code."""
    status = output["status"]
    alarms = output.get("alarms", [])
    new = new_alarms(alarms, sent)
    code = exit_code(status, new)
    for line in report_lines(output, new):
        stdout.write(line + "\n")
    summary = f"status={status} alarms={len(alarms)} new={len(new)} exit={code}"
    stdout.write(f"run_alarm: {summary}\n")
    try:
        save_output(config["output"], output)
        append_log(config["log"], f"{time_text(as_of)} {summary} check_from={output.get('check_from')} read_started={time_text(read_started)}")
        entries = updated_sent(sent, alarms, new, status, output.get("unread_workflows") or ())
        if entries != sent:
            save_sent(config["sent"], entries)
        if moves_state(status):
            advance_state(config["state"], next_check_from(read_started, as_of))
    except OSError as error:
        stdout.write(f"run_alarm: could not save the result: {error.strerror}: {error.filename}\n")
        return 1
    return code


def parse_arguments(argv):
    if len(argv) != 3 or argv[1] != "--config":
        raise SetupProblem(["usage: python run_alarm.py --config <alarm-host.json>"])
    return argv[2]


def config_path_of(argv):
    """The real path of the config, with every link followed. The job reads the config by this path, takes the folder of every
    relative setting from it, and checks it as it is, so no link on the way to the config is read twice (#526)."""
    return real_path(parse_arguments(argv))


def run(argv, stdout):
    try:
        config_path = config_path_of(argv)
        config = load_config(config_path)
        config.update(check_files_are_not_writable(config, config_path))
    except SetupProblem as problem:
        document = failure_document("precondition", problem.messages, None, utc_now())
        stdout.write(json.dumps(document, indent=2) + "\n")
        return 1
    read_started = take_read_started()
    try:
        check_login_password(config)
        check_from = load_state(config, read_started)
        schedules = load_schedules(config)
        sent = load_sent(config)
    except SetupProblem as problem:
        document = failure_document("precondition", problem.messages, None, read_started)
        return settle(config, document, [], read_started, read_started, stdout)
    runs, read_error, errors = read_all(config, schedules, check_from, read_started)
    as_of = take_as_of()
    write_json(
        config["input"],
        {
            "check_from": time_text(check_from),
            "as_of": time_text(as_of),
            # A run that finished after the read began is not in the records, so a deadline after this time is judged by the next check (#497).
            "judge_until": time_text(judge_limit(read_started, as_of)),
            "schedules": schedules,
            "runs": runs,
            "read_error": read_error,
            "workflow_read_errors": errors,
        },
    )
    output = run_alarm_process(config, check_from, as_of)
    return settle(config, output, sent, read_started, as_of, stdout)


def main(argv=None, stdout=None):
    argv = sys.argv if argv is None else argv
    stdout = sys.stdout if stdout is None else stdout
    if hasattr(stdout, "reconfigure"):
        # A run key with a character that the console code page lacks must not stop the check after it judged.
        stdout.reconfigure(errors="backslashreplace")
    try:
        return run(argv, stdout)
    except Exception as error:
        stdout.write(f"run_alarm: the check crashed: {type(error).__name__}: {short(error)}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
