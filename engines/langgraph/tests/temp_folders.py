"""The temp folders of the LangGraph test files: one list for every file of a run, so a folder made inside an imported test module
is removed by the file that runs. lab_folder makes a folder and registers it; run_and_clean runs a test file's main and, when the
run ends, removes every registered folder. A run that fails (a result that is not 0, or an exception) keeps them and prints
their paths on stderr, so the failure can be read. This is not a test file: CI runs only test_*.py."""
import shutil
import sys
import tempfile
from pathlib import Path

MADE_FOLDERS = []


def lab_folder(prefix):
    """A temp folder that run_and_clean removes when the run ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix))
    MADE_FOLDERS.append(made)
    return made


def remove_folder(made):
    """Removes a temp folder. When some of it stays (a file that is still open on Windows), a FLAG line names it."""
    shutil.rmtree(made, ignore_errors=True)
    if made.exists():
        print(f"FLAG could not remove the folder: {made}", file=sys.stderr)


def run_and_clean(run, *args, keep_failed=True):
    """Runs run(*args) and removes the folders that lab_folder made once it ends. With keep_failed False the folders go after a
    failed run too (a child whose failure is the expected answer of a plant)."""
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
                remove_folder(made)
        MADE_FOLDERS.clear()
