"""The real approval_decide.py with its clock 80 seconds behind the engine's: `behind_decide.py` (input on standard input).

#576: the step reads the wall clock of its own process, and wait_until is 60 seconds after the latest expires_at. With
this clock 80 seconds behind, a wait that ran out with no answer reads as 20 seconds before expires_at, so a step that
ignores the engine's flag that the wait ran out answers `waiting`. The clock moves only for an input with no claims (no
answer): an answer is judged on the true clock, since it must come after the request was made.

The runner starts a step in the folder of the copy of the repo, so the step is read from there.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / "engines" / "morning-check"))
import approval_decide  # noqa: E402
import mc_common as mc  # noqa: E402

BEHIND = timedelta(seconds=80)


def run(doc, config):
    now = datetime.now(timezone.utc)
    if doc.get("jwt_payload") is None:
        now -= BEHIND
    return approval_decide.run(doc, config, now=now)


if __name__ == "__main__":
    sys.exit(mc.main(run))
