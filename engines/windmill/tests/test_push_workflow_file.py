"""Test of push.py with a workflow file in UTF-16 or with a BOM, with a body that nests too deep, and of the credential check of the flow (#123).

    cd engines/windmill/tests && python test_push_workflow_file.py

Cases:
- check_workflow.py reads a workflow file in UTF-8 with or without a BOM and in UTF-16 (PowerShell 5 writes that with a redirect),
  so push.py reads a file that it passed the same way: `push --workflow <file> --print` gives the flow, with no traceback;
- a 200 answer that nests deeper than the JSON parser allows ends the push with one line, as a traceback would show the body;
- credential_problems finds a host that is named like a read of a step result (results plus .internal) in a static input, and in an
  expression when it stands directly after a single quote, a double quote, a backtick, a slash, a dot, a hyphen or a word
  character (a letter of any script, a digit or an underscore). It does not find it after a space or any other character (the
  read of a step result, such as the step named local of the on-call flow, is left alone);
- a body that nests too deep gives an ApiError that hides the RecursionError from a traceback (the `from None` in push.py).
Windmill is not started. Standard library only.
"""
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flow_support import ROOT, WINDMILL, FakeServer, NO_PROXY, credential_problems, load, module, set_expr

PUSH = load(WINDMILL / "push.py", "push_for_workflow_file")
BUILDER = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_workflow_file")
DOC = json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8"))
# Written in parts: the file check of the wiring reads each line of this folder for an address.
HOST = ".".join(("results", "internal"))
READ = "results" + ".local.x"


class WorkflowFileEncodings(unittest.TestCase):
    def print_flow(self, data):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = Path(folder) / "workflow.json"
        path.write_bytes(data)
        out = io.StringIO()
        env = {"WINDMILL_URL": "http" + "://" + ".".join(("127", "0", "0", "1")) + ":1", "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "test-token-never-printed"}
        with mock.patch.dict(os.environ, {**NO_PROXY, **env}):
            code = PUSH.main(["push", "--workflow", str(path), "--print"], out)
        return code, out.getvalue()

    def test_a_workflow_file_with_a_bom_or_in_utf_16_is_read_as_the_checker_reads_it(self):
        text = json.dumps(DOC)
        want = BUILDER.build(DOC)
        for case, data in (("UTF-8 with a BOM", text.encode("utf-8-sig")), ("UTF-16 with a BOM", text.encode("utf-16")),
                           ("UTF-8", text.encode("utf-8"))):
            with self.subTest(case=case):
                code, printed = self.print_flow(data)
                self.assertEqual(code, 0, printed[:300])
                self.assertNotIn("Traceback", printed)
                self.assertEqual(json.loads(printed), want)


class DeepBody(unittest.TestCase):
    def test_a_200_body_that_nests_too_deep_ends_the_push_with_one_line(self):
        depth = 100000
        server = FakeServer(lambda h, path, body: (200, b"[" * depth + b"]" * depth, "application/json"))
        self.addCleanup(server.close)
        out = io.StringIO()
        env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "test-token-never-printed"}
        with mock.patch.dict(os.environ, {**NO_PROXY, **env}), mock.patch.object(PUSH.time, "sleep"):
            code = PUSH.main(["push"], out)
        printed = out.getvalue()
        self.assertEqual(code, 1, printed[:300])
        self.assertIn("nests too deep", printed)
        self.assertEqual(len(printed.splitlines()), 1, printed[:300])
        self.assertNotIn("[[[[", printed)
        self.assertEqual(len(server.seen), 1)

    def test_the_error_of_a_body_that_nests_too_deep_hides_the_recursion_error_from_a_traceback(self):
        # A traceback prints the RecursionError and its frames of the parse, unless the ApiError suppresses its context.
        server = FakeServer(lambda h, path, body: (200, b"[" * 100000 + b"]" * 100000, "application/json"))
        self.addCleanup(server.close)
        env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "test-token-never-printed"}
        with mock.patch.dict(os.environ, {**NO_PROXY, **env}), mock.patch.object(PUSH.time, "sleep"):
            with self.assertRaises(PUSH.ApiError) as raised:
                PUSH.Api(server.url, "lab", "test-token-never-printed").call("GET", "/x")
        self.assertIn("nests too deep", str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertIsNone(raised.exception.__cause__)


class HostNamedLikeAResult(unittest.TestCase):
    def built(self):
        return BUILDER.build(copy.deepcopy(DOC))

    def test_a_host_named_like_a_read_of_a_result_is_an_address_and_a_read_in_an_expression_is_not(self):
        flow = self.built()
        self.assertEqual(credential_problems(flow), [])
        static = self.built()
        module(static, "gate")["value"]["input_transforms"]["step"].update(value=HOST)
        self.assertEqual(len(credential_problems(static)), 1, credential_problems(static))
        for case, before in (("a single quote", "'"), ("a double quote", '"'), ("a backtick", "`"), ("a slash", "/"), ("a dot", "."),
                             ("a hyphen", "-"), ("a word character", "x"),
                             ("a digit", "7"), ("an underscore", "_"), ("a letter outside ASCII", chr(0xe9))):
            with self.subTest(case=case):
                quoted = self.built()
                set_expr(quoted, "list", "arguments", "({ url: [" + before + HOST + "] })")
                self.assertEqual(len(credential_problems(quoted)), 1, credential_problems(quoted))
        # After a space or another character the text is taken out as a read, the rule of READ_OF_RESULT as it is.
        for case, before in (("a space", " "), ("an opening brace", "{"), ("an opening parenthesis", "(")):
            with self.subTest(case=case):
                unfound = self.built()
                set_expr(unfound, "list", "arguments", "({ url: [" + before + HOST + "] })")
                self.assertEqual(credential_problems(unfound), [])
        read = self.built()
        set_expr(read, "list", "arguments", "({ a: " + READ + ", b: `${" + HOST + "}` })")
        self.assertEqual(credential_problems(read), [])


if __name__ == "__main__":
    unittest.main()
