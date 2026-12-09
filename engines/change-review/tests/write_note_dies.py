"""cr_write_note that dies after it placed the files and before it printed (test code, #191). See write_to.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_to  # noqa: E402

write_to.run_note(dies=True)
