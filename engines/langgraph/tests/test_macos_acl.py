"""The ACL of the checkpoint file and its folder on macOS (#108): `python engines/langgraph/tests/test_macos_acl.py`.

On macOS the mode bits do not show an ACL entry, so a file at 0600 that an entry lets another account read read as private
and `resume` wrote the approver's token into it. morning_check.acl_reason reads the ACL (`/bin/ls -led`, as Python has no ACL
call) and counts an allow entry for another account as readable (the file) or writable (the folder). CI has no macOS
runner, so each case sets the platform to "darwin", the system's `ls` output and the account name by hand (the module's
globals, restored in a finally), and reads the mode of a real temporary file and folder as 0600 and 0700 whatever the
system says. The real `ls -le` output was NOT read on a Mac: the sample lines below are the shape of that output and the
parser is checked against them only. It prints one FLAG line for each case and exits 1 if one fails:
- parse: the entry lines of a sample `ls -led` output (a folder's entries with inherit flags, a group name with dots, an
  entry for the owner, a deny entry) are read as (kind, name, allowed, rights), and a line that is no entry is skipped.
- file-read-entry: a 0600 file with an allow entry that holds `read` for another user, for a group, or for `everyone` reads
  as readable (True) with keep_wide on and off, and a `readdata` entry too.
- file-private: a file with no entry, an entry for the owner only, a deny entry for another account, an allow entry that
  holds no read (write, readattr) and a non-darwin platform with the same output reads as private (False), and on a
  non-darwin platform the reader is not called.
- file-unreadable: a reader that fails (None) reads as readable, never as private.
- file-narrow: a readable-by-ACL file is set to 0600 and its ACL entries are removed (remove_acl) with a warning that says
  both; a file wide by mode only gets the old warning and no remove_acl; a remove_acl that fails is a CheckpointRefused.
- folder: posix_folder_reason of a 0700 folder gives a reason for an allow entry that holds a write right (add_file,
  delete_child) for another account, and none for the owner's entry, a deny entry, a list-only entry or a non-darwin
  platform, and a reader that fails is a reason (ACL_UNREADABLE). The folder check reads through the same reader as the
  file check, and with the folder's path.
- inherit: a folder entry for another account that carries file_inherit is a reason whatever its rights (`list,file_inherit`
  for everyone), one for this account, a deny entry and a directory_inherit-only entry are not, and an entry printed with
  `inherited` before allow/deny parses with the right name (on a file it reads as private for this account, readable for
  another).
- reader: macos_acl_text runs `/bin/ls -led -- <path>`, and gives None for a non-zero exit, a timeout and a missing ls;
  remove_acl runs `/bin/chmod -N -- <path>` and raises OSError for a non-zero exit and a timeout.
"""

import io
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline as t  # noqa: E402

sys.path.insert(0, str(t.ENGINE))
import morning_check as mc  # noqa: E402

FILE_LINE = "-rw-------+ 1 alice  staff  4096 Dec  1 07:00 night.sqlite"
FOLDER_LINE = "drwx------+ 5 alice  staff   160 Dec  1 07:00 nights"
SAMPLE = "\n".join([
    FOLDER_LINE,
    " 0: user:bob allow list,add_file,search,delete_child,file_inherit,directory_inherit",
    " 1: group:com.apple.sharepoint.group.1 allow list,search",
    " 2: user:alice allow read,write,append",
    " 3: group:everyone deny delete",
    "this line is no entry",
    "",
])


def listing(*entries, folder=False):
    """`ls -led` output of a file (or a folder) with these entry lines."""
    return "\n".join([FOLDER_LINE if folder else FILE_LINE] + [f" {n}: {e}" for n, e in enumerate(entries)]) + "\n"


class FakeOs:
    """The os of morning_check as macOS answers it for a private file and folder: name "posix", a regular file at mode
    `file_mode` (0600) and a folder at 0700, both owned by this account, and chmod recorded (and not run)."""

    name = "posix"

    def __init__(self, file_mode=0o600):
        self.file_mode, self.chmods = file_mode, []

    def geteuid(self):
        return os.geteuid() if hasattr(os, "geteuid") else 0

    def stat(self, path, *args, **kwargs):
        info = os.stat(path, *args, **kwargs)
        fields = list(info)
        fields[0] = (stat.S_IFDIR | 0o700) if stat.S_ISDIR(info.st_mode) else (stat.S_IFREG | self.file_mode)
        fields[4] = self.geteuid()
        return os.stat_result(fields)

    def chmod(self, path, mode, *args, **kwargs):
        self.chmods.append((str(path), mode))

    def __getattr__(self, attr):
        return getattr(os, attr)


class FakeSys:
    """The sys of morning_check with another platform."""

    def __init__(self, platform):
        self.platform = platform

    def __getattr__(self, attr):
        return getattr(sys, attr)


class Reader:
    """Stands in for macos_acl_text: answers `text` (None is a failed read) and records the paths it was asked for."""

    def __init__(self, text):
        self.text, self.asked = text, []

    def __call__(self, path):
        self.asked.append(str(path))
        return self.text


class Removal:
    """Stands in for remove_acl: records the paths, and fails when `fail` is set."""

    def __init__(self, fail=False):
        self.fail, self.removed = fail, []

    def __call__(self, path):
        self.removed.append(str(path))
        if self.fail:
            raise OSError("chmod -N failed")


class Done:
    def __init__(self, returncode, stdout=""):
        self.returncode, self.stdout = returncode, stdout


class FakeSubprocess:
    """The subprocess of morning_check: run records its arguments and answers `done`, or raises `error`."""

    def __init__(self, done=None, error=None):
        self.done, self.error, self.calls = done, error, []

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.error is not None:
            raise self.error
        return self.done

    def __getattr__(self, attr):
        return getattr(subprocess, attr)


MISSING = object()
NAMES = ("sys", "os", "macos_acl_text", "own_account_name", "remove_acl", "subprocess")


class Patched:
    """Sets module globals of morning_check by hand and puts them back in a finally (no unittest.mock, the suite's rule),
    and holds stderr in a buffer."""

    def __init__(self, **names):
        self.names = names

    def __enter__(self):
        # A name that the engine lacks (the engine before #108) is set for the case and taken away after it, so that the
        # cases fail on what that engine answers, not on a missing name.
        self.saved = {n: getattr(mc, n, MISSING) for n in NAMES}
        self.stderr, sys.stderr = sys.stderr, io.StringIO()
        for n, v in self.names.items():
            setattr(mc, n, v)
        mc.own_account_name = lambda: "alice"
        return self

    def __exit__(self, *exc):
        warned = sys.stderr.getvalue()
        sys.stderr = self.stderr
        for n, v in self.saved.items():
            if v is MISSING:
                if hasattr(mc, n):
                    delattr(mc, n)
            else:
                setattr(mc, n, v)
        self.warned = warned
        return False

    def stderr_text(self):
        return sys.stderr.getvalue()


def readable(path, text, platform="darwin", keep_wide=True):
    """narrow_existing_file with the platform and the ls output set. Returns (answer, reader)."""
    reader = Reader(text)
    with Patched(sys=FakeSys(platform), os=FakeOs(), macos_acl_text=reader):
        return mc.narrow_existing_file(path, keep_wide=keep_wide), reader


def flag(results, name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}")
    results[name] = ok


def case_parse(results):
    got = mc.acl_entries(SAMPLE)
    want = [("user", "bob", True, {"list", "add_file", "search", "delete_child", "file_inherit", "directory_inherit"}),
            ("group", "com.apple.sharepoint.group.1", True, {"list", "search"}),
            ("user", "alice", True, {"read", "write", "append"}),
            ("group", "everyone", False, {"delete"})]
    flag(results, "parse", got == want and mc.acl_entries(FILE_LINE + "\n") == [] and mc.acl_entries("") == [],
         f"got={got!r}")


def case_file_read_entry(results, d):
    f = d / "night.sqlite"
    f.write_bytes(b"x")
    bad = []
    for label, entry in (("user", "user:bob allow read"), ("user-more", "user:bob allow read,write,append"),
                         ("group", "group:staff allow read,readattr"), ("everyone", "group:everyone allow read"),
                         ("readdata", "user:bob allow readdata")):
        for keep in (True, False):
            try:
                got, _ = readable(f, listing(entry), keep_wide=keep) if keep else readable_narrow(f, listing(entry))
            except Exception as e:
                got = repr(e)
            if got is not True:
                bad.append(f"{label} keep_wide={keep}: {got}")
    flag(results, "file-read-entry", not bad, f"failed={bad}")


def readable_narrow(path, text):
    """The same with keep_wide off: remove_acl is a recording stand-in, and chmod is recorded."""
    with Patched(sys=FakeSys("darwin"), os=FakeOs(), macos_acl_text=Reader(text), remove_acl=Removal()):
        return mc.narrow_existing_file(path), None


def case_file_private(results, d):
    f = d / "night.sqlite"
    f.write_bytes(b"x")
    bad = []
    rows = [("no entry", listing(), "darwin"), ("owner only", listing("user:alice allow read,write"), "darwin"),
            ("deny", listing("user:bob deny read"), "darwin"), ("group deny", listing("group:staff deny read"), "darwin"),
            ("write only", listing("user:bob allow write,append"), "darwin"),
            ("readattr only", listing("user:bob allow readattr,readextattr,readsecurity"), "darwin"),
            ("owner and deny", listing("user:alice allow read", "user:bob deny read"), "darwin")]
    for label, text, platform in rows:
        got, _ = readable(f, text, platform)
        if got is not False:
            bad.append(f"{label}: {got}")
    got, reader = readable(f, listing("user:bob allow read"), "linux")
    if got is not False or reader.asked:
        bad.append(f"linux: {got} asked={reader.asked}")
    flag(results, "file-private", not bad, f"failed={bad}")


def case_file_unreadable(results, d):
    f = d / "night.sqlite"
    f.write_bytes(b"x")
    got, reader = readable(f, None)
    flag(results, "file-unreadable", got is True and reader.asked == [str(f)], f"got={got} asked={reader.asked}")


def case_file_narrow(results, d):
    f = d / "night.sqlite"
    f.write_bytes(b"x")
    bad = []
    fake, removal = FakeOs(), Removal()
    with Patched(sys=FakeSys("darwin"), os=fake, macos_acl_text=Reader(listing("user:bob allow read")), remove_acl=removal) as p:
        got = mc.narrow_existing_file(f)
        said = p.stderr_text()
    if not (got is True and fake.chmods == [(str(f), 0o600)] and removal.removed == [str(f)]
            and "readable by other accounts" in said and "ACL entries are removed" in said and "user bob" in said):
        bad.append(f"acl: got={got} chmods={fake.chmods} removed={removal.removed} said={said!r}")
    fake, removal = FakeOs(file_mode=0o644), Removal()
    with Patched(sys=FakeSys("darwin"), os=fake, macos_acl_text=Reader(listing()), remove_acl=removal) as p:
        got = mc.narrow_existing_file(f)
        said = p.stderr_text()
    if not (got is True and fake.chmods == [(str(f), 0o600)] and removal.removed == [] and "its mode is now 0600" in said
            and "ACL" not in said):
        bad.append(f"mode only: got={got} chmods={fake.chmods} removed={removal.removed} said={said!r}")
    fake, removal = FakeOs(), Removal(fail=True)
    with Patched(sys=FakeSys("darwin"), os=fake, macos_acl_text=Reader(listing("user:bob allow read")), remove_acl=removal):
        try:
            mc.narrow_existing_file(f)
            refused = None
        except mc.CheckpointRefused as e:
            refused = str(e)
    if not (refused and "ACL could not be removed" in refused and "\n" not in refused):
        bad.append(f"remove fails: {refused!r}")
    flag(results, "file-narrow", not bad, f"failed={bad}")


def case_folder(results, d):
    folder = d / "nights"
    folder.mkdir(exist_ok=True)
    bad = []
    rows = [("add_file", listing("user:bob allow list,add_file", folder=True), True),
            ("delete_child", listing("group:staff allow delete_child", folder=True), True),
            ("everyone write", listing("group:everyone allow write", folder=True), True),
            ("owner only", listing("user:alice allow list,add_file,delete_child", folder=True), False),
            ("deny", listing("user:bob deny add_file,delete_child", folder=True), False),
            ("list only", listing("user:bob allow list,search,readattr", folder=True), False),
            ("no entry", listing(folder=True), False)]
    for label, text, reason in rows:
        reader = Reader(text)
        with Patched(sys=FakeSys("darwin"), os=FakeOs(), macos_acl_text=reader):
            got = mc.posix_folder_reason(folder)
        if bool(got) != reason or (reason and "ACL entry" not in got) or reader.asked != [str(folder)]:
            bad.append(f"{label}: {got!r} asked={reader.asked}")
    with Patched(sys=FakeSys("darwin"), os=FakeOs(), macos_acl_text=Reader(None)):
        got = mc.posix_folder_reason(folder)
    if got != mc.ACL_UNREADABLE:
        bad.append(f"unreadable: {got!r}")
    reader = Reader(listing("user:bob allow add_file", folder=True))
    with Patched(sys=FakeSys("linux"), os=FakeOs(), macos_acl_text=reader):
        got = mc.posix_folder_reason(folder)
    if got is not None or reader.asked:
        bad.append(f"linux: {got!r} asked={reader.asked}")
    with Patched(sys=FakeSys("darwin"), os=FakeOs(), macos_acl_text=Reader(listing("user:bob allow add_file", folder=True))):
        try:
            mc.folder_refused(folder / "night.sqlite", "run")
            refused = None
        except mc.CheckpointRefused as e:
            refused = str(e)
    if not (refused and "open to other accounts" in refused and "ACL entry" in refused and "\n" not in refused):
        bad.append(f"run: {refused!r}")
    flag(results, "folder", not bad, f"failed={bad}")


def case_inherit(results, d):
    """#108: a folder entry that files made in it inherit counts whatever its rights (on a folder `read` prints as `list`),
    and an entry printed with `inherited` before allow/deny parses with the right name."""
    folder = d / "nights"
    folder.mkdir(exist_ok=True)
    f = d / "night.sqlite"
    f.write_bytes(b"x")
    bad = []
    rows = [("everyone list,file_inherit", "group:everyone allow list,file_inherit", True),
            ("user read,file_inherit", "user:bob allow list,file_inherit", True),
            ("file_inherit with directory_inherit", "group:staff allow list,search,file_inherit,directory_inherit", True),
            ("this account", "user:alice allow list,file_inherit", False),
            ("deny", "group:everyone deny list,file_inherit", False),
            ("directory_inherit only", "group:everyone allow list,directory_inherit", False)]
    for label, entry, reason in rows:
        with Patched(sys=FakeSys("darwin"), os=FakeOs(), macos_acl_text=Reader(listing(entry, folder=True))):
            got = mc.posix_folder_reason(folder)
        if bool(got) != reason or (reason and "inherited by the files made in it" not in got):
            bad.append(f"folder {label}: {got!r}")
    got = mc.acl_entries(listing("group:staff inherited allow read", "user:alice inherited allow read,write"))
    want = [("group", "staff", True, {"read"}), ("user", "alice", True, {"read", "write"})]
    if got != want:
        bad.append(f"parse inherited: {got!r}")
    got, _ = readable(f, listing("user:alice inherited allow read"), keep_wide=True)
    if got is not False:
        bad.append(f"file, this account inherited: {got!r}")
    got, _ = readable(f, listing("group:staff inherited allow read"), keep_wide=True)
    if got is not True:
        bad.append(f"file, another account inherited: {got!r}")
    flag(results, "inherit", not bad, f"failed={bad}")


def case_reader(results, d):
    f = d / "night.sqlite"
    bad = []
    fake = FakeSubprocess(Done(0, "out"))
    with Patched(subprocess=fake):
        got = mc.macos_acl_text(f)
        mc.remove_acl(f)
    want = [["/bin/ls", "-led", "--", str(f)], ["/bin/chmod", "-N", "--", str(f)]]
    if got != "out" or [c[0] for c in fake.calls] != want or any(not c[1].get("timeout") for c in fake.calls):
        bad.append(f"calls={fake.calls} got={got!r}")
    for label, fake in (("exit 1", FakeSubprocess(Done(1, "x"))),
                        ("timeout", FakeSubprocess(error=subprocess.TimeoutExpired("ls", 10))),
                        ("no ls", FakeSubprocess(error=FileNotFoundError("ls")))):
        with Patched(subprocess=fake):
            got = mc.macos_acl_text(f)
        if got is not None:
            bad.append(f"{label}: {got!r}")
    for label, fake in (("exit 1", FakeSubprocess(Done(1))), ("timeout", FakeSubprocess(error=subprocess.TimeoutExpired("chmod", 10)))):
        with Patched(subprocess=fake):
            try:
                mc.remove_acl(f)
                raised = False
            except OSError:
                raised = True
        if not raised:
            bad.append(f"remove {label}: no OSError")
    flag(results, "reader", not bad, f"failed={bad}")


def main():
    d = Path(tempfile.mkdtemp(prefix="lg-macos-acl-"))
    results = {}
    cases = [("parse", lambda: case_parse(results)), ("file-read-entry", lambda: case_file_read_entry(results, d)),
             ("file-private", lambda: case_file_private(results, d)),
             ("file-unreadable", lambda: case_file_unreadable(results, d)), ("file-narrow", lambda: case_file_narrow(results, d)),
             ("folder", lambda: case_folder(results, d)), ("inherit", lambda: case_inherit(results, d)), ("reader", lambda: case_reader(results, d))]
    for name, run in cases:
        try:
            run()
        except Exception as e:
            print(f"FLAG {name} FAIL: {type(e).__name__}: {str(e)[:200]}")
            results[name] = False
    return 0 if all(results.values()) and len(results) == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
