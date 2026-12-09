"""A fake claude CLI for the process tests of claude_cli.py. It prints a JSON array, not an object, on stdout, and
writes the token that it got in its environment into a header line on stderr, like a CLI that fails and quotes the
header it sent."""
import os
import sys

sys.stdin.read()
sys.stderr.write("request failed, header Authorization: Bearer " + os.environ.get("LITE_MCP_TOKEN", "") + "\n")
print("[]")
