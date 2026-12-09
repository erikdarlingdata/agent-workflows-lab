"""A tiny fake step for the tests of the runner. The first argument picks what it does."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def write_whole(path, text):
    """Writes a file so that it appears with its text in it. A plain write_text creates the file first and writes after, so a
    test that waits for the file to exist can read it empty (#545). The text goes to a name next to it and is moved into place."""
    path = Path(path)
    half = path.with_name(path.name + ".part")
    half.write_text(text, encoding="utf-8")
    os.replace(half, path)


mode = sys.argv[1]
body = sys.stdin.read()

if mode == "echo":
    print(json.dumps({"got": json.loads(body)}))
elif mode == "echo_raw":
    # Writes the characters themselves, not \u escapes, so the step needs UTF-8 on stdout and not only on stdin.
    print(json.dumps({"got": json.loads(body)}, ensure_ascii=False))
elif mode == "exit3":
    print(json.dumps({"stop": True}))
    sys.exit(3)
elif mode == "sleep":
    time.sleep(60)
elif mode == "notjson":
    print("this is not json")
    sys.stderr.write("first line\n" + "x" * 3000 + "\nlast line\n")
    sys.exit(1)
elif mode == "sleepchild":
    # Starts a child that sleeps, and writes the child's PID to the file in argv[2]. A runner that kills only this
    # process leaves the child running.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    write_whole(sys.argv[2], str(child.pid))
    time.sleep(60)
elif mode == "hold":
    # Says it started by creating argv[2], then waits for argv[3] to exist. The test sets the pace, with no sleeps.
    Path(sys.argv[2]).write_text("started", encoding="utf-8")
    deadline = time.monotonic() + 30
    while not Path(sys.argv[3]).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    print(json.dumps({"held": True}))
elif mode == "config_env":
    print(json.dumps({"config": os.environ.get("STEP_RUNNER_CONFIG")}))
elif mode == "env":
    print(json.dumps({"timeout": os.environ.get("STEP_RUNNER_TIMEOUT_SECONDS"), "secret": os.environ.get("FAKE_HOST_SECRET")}))
elif mode == "gate_go":
    print(json.dumps({"status": "ok", "continue": True, "result": "fine"}))
elif mode == "gate_stop":
    # What a gate does when it stops the workflow: it did its job, so the status is ok, and it exits 1.
    print(json.dumps({"status": "ok", "continue": False}))
    sys.exit(1)
elif mode == "clean":
    print(json.dumps({"status": "clean", "continue": True}))
elif mode == "go_no_status":
    # No status key at all, and continue true.
    print(json.dumps({"continue": True}))
elif mode == "clean_upper":
    # #348: the status word in capitals. The six words are exact, so this is not "ok".
    print(json.dumps({"status": "OK", "continue": True}))
elif mode == "clean_kelvin":
    # "o" and U+212A (Kelvin sign), which lower() turns into "ok".
    print(json.dumps({"status": "o\u212a", "continue": True}))
elif mode == "marker":
    # Leaves a file behind, so a test can tell that the step ran.
    Path(sys.argv[2]).write_text("ran", encoding="utf-8")
    print(json.dumps({"status": "ok", "continue": True}))
elif mode == "ok_exit1":
    print(json.dumps({"status": "ok", "continue": True}))
    sys.exit(1)
elif mode == "error_go":
    print(json.dumps({"status": "error", "continue": True}))
elif mode == "error_go_exit2":
    sys.stderr.write("the step failed with this text\n")
    print(json.dumps({"status": "error", "continue": True}))
    sys.exit(2)
elif mode == "ok_then_killed":
    # Prints a go-ahead and flushes it, then dies by SIGKILL, so the output is whole on the pipe and the exit code is -9.
    print(json.dumps({"status": "ok", "continue": True}), flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
elif mode == "no_continue":
    print(json.dumps({"status": "ok"}))
elif mode == "string_continue":
    print(json.dumps({"status": "ok", "continue": "true"}))
elif mode == "crash":
    raise RuntimeError("this step crashed")
elif mode == "array":
    print("[]")
elif mode == "as_sent":
    # Prints the request body as its own output, so a test can send any output.
    print(body)
elif mode == "orphan":
    # Starts a process that leaves the tree of this step and keeps the output pipes, and writes its PID to argv[2].
    # The runner's kill cannot reach it, so only a time limit on the wait after the kill frees the runner.
    code = "import time; time.sleep(40)"
    if os.name == "nt":
        launcher = ("import os, subprocess, sys; p = subprocess.Popen([sys.executable, '-c', %r]); "
                    "open(sys.argv[1] + '.part', 'w').write(str(p.pid)); os.replace(sys.argv[1] + '.part', sys.argv[1])" % code)
        subprocess.run([sys.executable, "-c", launcher, sys.argv[2]])  # the launcher exits, so the tree is cut here
    else:
        child = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        write_whole(sys.argv[2], str(child.pid))
    time.sleep(60)
