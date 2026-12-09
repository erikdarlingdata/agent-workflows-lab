"""The recorded Claude CLI of lite-replay, pointed at the model answers of one run of the flow driver (test code, #131).

replay_claude.py reads its answers from nights/<night>/model/<component>/<finding id>.json under its own folder. The driver writes
the answer of a case into a temporary folder, because the finding id and the window come from the claim and the case decides what
the model says. This wrapper sets the folder that ONCALL_MODEL_ROOT names, then runs replay_claude unchanged, so the step runner's
claude_cli checks (schema, echo of the finding, tool data) run on the answer against real tool data.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lite-replay"))
import replay_claude  # noqa: E402

replay_claude.NIGHTS = Path(os.environ["ONCALL_MODEL_ROOT"])
sys.exit(replay_claude.main())
