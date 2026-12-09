"""What the tests of the morning check steps share: reading a case file, and the match of an output to its expectation.

A case file is {"description", "input", "expect", ...}. `expect` is a subset of the output: every key in it must be in
the output with a matching value. A list must have the same length as the output list, and each item is matched as a
subset. Anything else must be equal.
"""
import json
import os
import subprocess
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
MC = HERE.parent
sys.path.insert(0, str(MC))


def cases(step):
    folder = MC / "cases" / step
    return sorted(folder.glob("*.json"))


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def mismatch(expect, actual, where="output"):
    """None when actual holds expect, else a line that says where it does not."""
    if isinstance(expect, dict):
        if not isinstance(actual, dict):
            return f"{where}: expected an object, got {type(actual).__name__}"
        for key, value in expect.items():
            if key not in actual:
                return f"{where}.{key}: missing"
            problem = mismatch(value, actual[key], f"{where}.{key}")
            if problem:
                return problem
        return None
    if isinstance(expect, list):
        if not isinstance(actual, list) or len(actual) != len(expect):
            return f"{where}: expected a list of {len(expect)}, got {actual if not isinstance(actual, list) else len(actual)}"
        for i, (e, a) in enumerate(zip(expect, actual)):
            problem = mismatch(e, a, f"{where}[{i}]")
            if problem:
                return problem
        return None
    if expect != actual or type(expect) is not type(actual):
        return f"{where}: expected {expect!r}, got {actual!r}"
    return None


def run_command_line(script, doc, runner_config=None):
    """Runs a step as the step runner does: JSON on stdin, JSON on stdout. Returns (exit code, output). With
    runner_config, the path of a config file of the runner, the step gets that path in STEP_RUNNER_CONFIG, as the runner
    gives it."""
    env = dict(os.environ, **({"STEP_RUNNER_CONFIG": str(runner_config)} if runner_config else {}))
    r = subprocess.run([sys.executable, str(MC / script)], input=json.dumps(doc).encode("utf-8"), capture_output=True,
                       cwd=str(MC.parents[1]), env=env)
    return r.returncode, json.loads(r.stdout.decode("utf-8"))


def planted(script, old, new):
    """A copy of a file of this folder, such as "lite_to_gate.py", with one change made to its text, as a module, for a
    planted defect. The copy imports the files of the folder as they are."""
    path = MC / script
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("planted_" + path.stem)
    module.__file__ = str(path)
    exec(compile(source.replace(old, new), str(path), "exec"), module.__dict__)
    return module


# The token of the cases of #457, part 2.
TOKEN = "f1Tok.en+Q7x9"
# The form in which each engine hands Lite's answer to a step (#457). The MCP Client step of n8n gives Lite's result with
# the text of its block read as JSON. Windmill's lite_call.py does the same, and the result can hold isError false.
# LangGraph's LiteMCP gives the text read as JSON, so the answer itself.
ENGINE_FORMS = (
    ("n8n", lambda answer: {"content": [{"type": "text", "text": answer}]}),
    ("Windmill", lambda answer: {"content": [{"type": "text", "text": answer}], "isError": False}),
    ("LangGraph", lambda answer: answer),
)


def leaks(value, token=TOKEN):
    """The parts of the token that the JSON of a value holds, in any letter case. A part is the whole token or its first
    6 characters, which a cut before the token step leaves."""
    text = json.dumps(value).lower()
    return [part for part in (token.lower(), token[:6].lower()) if part in text]


def runner_config(folder, token_command):
    """The path of a config file of the runner in the folder, with this token command, as a list."""
    path = Path(folder) / "runner-config.json"
    path.write_text(json.dumps({"lite_mcp_url": "http://127.0.0.1:9/", "lite_token_command": token_command}),
                    encoding="utf-8")
    return path
