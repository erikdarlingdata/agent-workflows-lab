"""The call log of the offline tests, $STUB_DIR/calls.jsonl: one JSON line for each call (#719).

The runner runs the steps of several nights at once, so two step processes can append a line at the same moment. On
Windows a file opened to append moves to its end and then writes, two steps that another process can come between:
both lines then go to the same offset and the second covers the first, so a night loses a call it made (#719: the
fixes write of wait-end). `append` writes each line while it holds an exclusive lock of calls.jsonl.lock, taken
before the append and given up after the file closes, so each line goes to the end that the line before it left. The
lock waits for as long as the holder takes; it has no timeout. Each call opens the lock file again, and the lock is
held by that open (flock on Linux, LockFileEx on Windows), so two threads of one process wait for each other as two
processes do. A test that writes another log the same way (test_listen_wake.py's reads files) names the file.
"""

import json
import os
import sys
from pathlib import Path

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p), ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.POINTER(_Overlapped)]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.POINTER(_Overlapped)]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL
    _EXCLUSIVE = 0x2  # LOCKFILE_EXCLUSIVE_LOCK, with no LOCKFILE_FAIL_IMMEDIATELY: LockFileEx waits for the lock
else:
    import fcntl


def lock(f):
    """Waits until this process holds the exclusive lock of the open file `f` (its first byte on Windows)."""
    if os.name == "nt":
        if not _kernel32.LockFileEx(msvcrt.get_osfhandle(f.fileno()), _EXCLUSIVE, 0, 1, 0, ctypes.byref(_Overlapped())):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)


def unlock(f):
    if os.name == "nt":
        if not _kernel32.UnlockFileEx(msvcrt.get_osfhandle(f.fileno()), 0, 1, 0, ctypes.byref(_Overlapped())):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def append(record, folder=None, name="calls.jsonl"):
    """Appends `record` as one JSON line to the file `name` of `folder` ($STUB_DIR when None), under the lock of
    `name`.lock in the same folder."""
    d = Path(folder if folder is not None else os.environ["STUB_DIR"])
    with open(d / (name + ".lock"), "a", encoding="utf-8") as held:
        lock(held)
        try:
            with open(d / name, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        finally:
            unlock(held)


if __name__ == "__main__":
    sys.exit("call_log.py is imported by the steps and tests that append to a log; it does not run on its own")
