"""A step that gives no output (test code, GW33 point 3 on #148).

It reads its input, writes nothing and ends with exit code 1, as a step does that crashed before it printed. The step runner then
answers with status error, continue false and output null: a step with no output.
"""
import sys

sys.stdin.read()
sys.exit(1)
