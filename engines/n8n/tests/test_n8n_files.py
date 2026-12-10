"""Tests of the files that stay when the hand wiring of the n8n morning check is removed (#148 part 9 step 5a).

    python engines/n8n/tests/test_n8n_files.py

The webhook key of every export (WebhookKeys), the Lite check export lite-mcp-check.json (LiteCheck) and the message of its failure
step (LiteCheckMessage). The classes are moved from test_morning_check_workflow.py as they were: the same checks, the same plants and
the same case names. The helpers that only they use came with them. LIST_JS_EVAL and NODE are copies, because the hand test still runs
its own list_servers and log reads with them.

Reads of the hand export that are left here for the step that deletes it (they name morning-check.json and read it as a file, not
through test_morning_check_workflow.py):
- NODES["Run by webhook"]["credentials"], which lite_check_problems compares with the credential of the Lite check webhook.
- sorted(EXPORTS) in WebhookKeys, which names morning-check.json and oncall.json, and the plant "the morning check drops the
  authentication", which edits the copy of morning-check.json.
"""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from n8n_rules import EXPORTS, UNPUBLISH_HEADING, unpublished_in, webhook_key_problems  # noqa: E402

WORKFLOW = json.loads((ROOT / "engines" / "n8n" / "workflows" / "morning-check.json").read_bytes().decode("utf-8"))
NODES = {n["name"]: n for n in WORKFLOW["nodes"]}
NODE = shutil.which("node")


def without(file, change):
    def planted(exports):
        copy = json.loads(json.dumps(exports))
        for node in copy[file]["nodes"]:
            if node["type"] == "n8n-nodes-base.webhook":
                change(node)
        return copy
    return planted


def with_open_form(file):
    """A copy of the export with a Form Trigger added that has no authentication, as a person adding a form to a spike would."""
    def planted(exports):
        copy = json.loads(json.dumps(exports))
        copy[file]["nodes"].append({"name": "Open form", "type": "n8n-nodes-base.formTrigger", "typeVersion": 2.2, "position": [0, 0],
                                    "webhookId": "5e9d1a40-4f05-4f55-9f05-0000000000f1", "parameters": {"formTitle": "Start"}})
        return copy
    return planted


WEBHOOK_PLANTS = [
    ("spike-approval drops the authentication", without("spike-approval.json", lambda n: n["parameters"].pop("authentication"))),
    ("spike-crash-step drops its credential", without("spike-crash-step.json", lambda n: n.pop("credentials"))),
    ("spike-timed-wait takes another credential", without("spike-timed-wait.json", lambda n: n["credentials"]["httpHeaderAuth"].update(name="Another key"))),
    ("the Lite check takes basic authentication", without("lite-mcp-check.json", lambda n: n["parameters"].update(authentication="basicAuth"))),
    ("the morning check drops the authentication", without("morning-check.json", lambda n: n["parameters"].pop("authentication"))),
    ("an open Form Trigger is added to spike-timed-wait", with_open_form("spike-timed-wait.json")),
]


class WebhookKeys(unittest.TestCase):
    def test_every_webhook_of_every_export_takes_the_key_of_the_morning_check_or_is_named_for_unpublishing(self):
        self.assertEqual(sorted(EXPORTS), ["change-review.json", "lite-mcp-check.json", "morning-check.generated.json", "morning-check.json", "oncall.generated.json", "oncall.json", "spike-approval.json", "spike-crash-step.json", "spike-timed-wait.json"])
        readme = (ROOT / "engines" / "n8n" / "README.md").read_text(encoding="utf-8")
        self.assertEqual(webhook_key_problems(EXPORTS, unpublished_in(readme)), [])

    def test_a_webhook_with_no_key_is_caught_and_a_workflow_named_for_unpublishing_is_let_through(self):
        for what, plant in WEBHOOK_PLANTS:
            with self.subTest(plant=what):
                copy = plant(EXPORTS)
                self.assertEqual(len(webhook_key_problems(copy, set())), 1, what)
        copy = WEBHOOK_PLANTS[0][1](EXPORTS)
        self.assertEqual(webhook_key_problems(copy, {"spkApproval00001"}), [])
        self.assertEqual(webhook_key_problems(copy, {"spkTimedWait0001"}), webhook_key_problems(copy, set()))

    def test_the_unpublish_list_is_read_from_its_own_section_of_the_readme(self):
        readme = ("## A\nunpublish:workflow --id=morningCheck0001\n" + UNPUBLISH_HEADING + "\ntext\n```\n"
                  "docker exec n8n-lab n8n unpublish:workflow --id=spkApproval00001\n```\n### Next\nunpublish:workflow --id=liteMcpCheck0001\n")
        self.assertEqual(unpublished_in(readme), {"spkApproval00001"})
        self.assertEqual(unpublished_in("no section\nunpublish:workflow --id=morningCheck0001\n"), set())

    def test_the_exports_have_unix_line_ends(self):
        for path in (ROOT / "engines" / "n8n" / "workflows").glob("*.json"):
            self.assertNotIn(b"\r", path.read_bytes(), path.name)


# Runs one field expression for many items, `$json` each item, as JS_EVAL runs one.
LIST_JS_EVAL = """
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const run = (item) => { try { return { value: new Function('$json', 'return (' + input.expr + ');')(item) ?? null }; } catch (e) { return { threw: String(e) }; } };
process.stdout.write(JSON.stringify(input.items.map(run)));
"""


LITE_CHECK = json.loads((ROOT / "engines" / "n8n" / "workflows" / "lite-mcp-check.json").read_bytes().decode("utf-8"))


def set_step_problems(node, rows, label):
    """A Set step that holds exactly the keys and parameters of the export: no key that n8n reads besides these (so no
    disabled, no onError), the manual mode with the other fields dropped, no option (ignoreConversionErrors is one), and
    exactly these (name, type) rows."""
    problems = []
    if sorted(node) != ["id", "name", "parameters", "position", "type", "typeVersion"]:
        problems.append("%s has the keys %s" % (label, sorted(node)))
    params = node.get("parameters", {})
    if sorted(params) != ["assignments", "includeOtherFields", "options"]:
        problems.append("%s has the parameters %s" % (label, sorted(params)))
    if params.get("includeOtherFields") is not False or params.get("options") != {}:
        problems.append("%s does not drop the other fields with no option" % label)
    block = params.get("assignments")
    if not isinstance(block, dict) or sorted(block) != ["assignments"]:
        problems.append("%s has an assignments block that is not exactly the list" % label)
        return problems
    if node.get("type") != "n8n-nodes-base.set" or node.get("typeVersion") != 3.4:
        problems.append("%s is not the Set step of version 3.4" % label)
    got = block["assignments"]
    if [(r.get("name"), r.get("type")) for r in got] != rows or any(sorted(r) != ["id", "name", "type", "value"] for r in got):
        problems.append("%s does not keep exactly %s" % (label, rows))
    return problems


def lite_check_problems(wf):
    """What a caller of the Lite check webhook can get. n8n answers 403 to a call with no Header Auth key or a wrong one, so
    the key check is the authentication and the credential. The answer is the output of the last node (responseMode
    lastNode). A Lite answer with a list of servers gets one number, the count, and any other answer gets an error that
    names it and never a count."""
    problems = []
    nodes = {n["name"]: n for n in wf["nodes"]}
    hooks = [n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.webhook"]
    if len(hooks) != 1:
        return ["the workflow has %d webhooks, not 1" % len(hooks)]
    hook = hooks[0]
    if hook["parameters"].get("authentication") != "headerAuth":
        problems.append("the webhook has no Header Auth")
    if hook.get("credentials") != NODES["Run by webhook"]["credentials"]:
        problems.append("the webhook does not take the key of the morning-check webhook")
    if hook["parameters"].get("responseMode") != "lastNode":
        problems.append("the webhook does not answer with the last node")
    last = [n["name"] for n in wf["nodes"] if not wf["connections"].get(n["name"])]
    if sorted(last) != ["Count servers", "List not answered"]:
        problems.append("the last nodes are %s, not Count servers and List not answered" % sorted(last))
        return problems
    lite_out = [[c["node"] for c in out] for out in wf["connections"].get("List servers from Lite", {}).get("main", [])]
    if lite_out != [["Servers listed?"]]:
        problems.append("the Lite call does not feed only Servers listed?: %s" % lite_out)
    branch = [[c["node"] for c in out] for out in wf["connections"].get("Servers listed?", {}).get("main", [])]
    if branch != [["Count servers"], ["List not answered"]]:
        problems.append("Servers listed? does not send a list to Count servers and anything else to List not answered: %s" % branch)
    check = nodes.get("Servers listed?", {})
    conditions = check.get("parameters", {}).get("conditions", {}).get("conditions", [])
    if check.get("type") != "n8n-nodes-base.if" or [c.get("leftValue") for c in conditions] != [
            "={{ Array.isArray($json.content?.[0]?.text?.servers) }}"]:
        problems.append("Servers listed? does not ask whether the answer holds a list of servers")
    if check.get("disabled") or check.get("onError") or check.get("parameters", {}).get("options") != {}:
        problems.append("Servers listed? is disabled, or has an onError or an option")
    problems += set_step_problems(nodes["Count servers"], [("servers_listed", "number")], "Count servers")
    value = nodes["Count servers"]["parameters"]["assignments"]["assignments"][0]["value"]
    if ".length" not in value or "??" in value:
        problems.append("servers_listed is not the count of the list, or it has a fallback that counts a missing list as 0")
    problems += set_step_problems(nodes["List not answered"], [("status", "string"), ("message", "string")], "List not answered")
    rows = nodes["List not answered"]["parameters"]["assignments"]["assignments"]
    if rows[0]["value"] != "error":
        problems.append("List not answered does not say status error")
    return problems


def lite_check_plant(change):
    def planted(wf):
        change({n["name"]: n for n in wf["nodes"]}, wf)
    return planted


def count_rows(n):
    return n["Count servers"]["parameters"]["assignments"]["assignments"]


def feed_count_directly(n, wf):
    wf["connections"].pop("Servers listed?")
    wf["connections"]["List servers from Lite"] = {"main": [[{"node": "Count servers", "type": "main", "index": 0}]]}


LITE_CHECK_PLANTS = [
    ("the webhook has no authentication", lite_check_plant(lambda n, wf: n["Start"]["parameters"].pop("authentication"))),
    ("the webhook has Basic Auth", lite_check_plant(lambda n, wf: n["Start"]["parameters"].update(authentication="basicAuth"))),
    ("the webhook takes another key", lite_check_plant(lambda n, wf: n["Start"]["credentials"]["httpHeaderAuth"].update(id="otherKey0001", name="Other key"))),
    ("the webhook has no credential", lite_check_plant(lambda n, wf: n["Start"].pop("credentials"))),
    ("the webhook answers on receipt", lite_check_plant(lambda n, wf: n["Start"]["parameters"].update(responseMode="onReceived"))),
    ("the answer is the output of the Lite call", lite_check_plant(lambda n, wf: wf["connections"].pop("Servers listed?"))),
    ("the count step keeps the other fields", lite_check_plant(lambda n, wf: n["Count servers"]["parameters"].update(includeOtherFields=True))),
    ("the count step also keeps the servers", lite_check_plant(lambda n, wf: count_rows(n).append(
        {"id": "x", "name": "servers", "value": "={{ $json.content[0].text.servers }}", "type": "object"}))),
    ("the count step keeps the servers instead of a count", lite_check_plant(lambda n, wf: count_rows(n)[0].update(
        value="={{ $json.content[0].text.servers }}"))),
    ("the count step is a second webhook", lite_check_plant(lambda n, wf: n["Count servers"].update(type="n8n-nodes-base.webhook"))),
    # The three copies of the Count servers step that the first check passed (field-1 and field-2, round 1 of PR 507).
    ("the count step is disabled, so n8n passes the Lite answer on", lite_check_plant(lambda n, wf: n["Count servers"].update(disabled=True))),
    ("the count step is in JSON mode and answers the whole item", lite_check_plant(lambda n, wf: n["Count servers"]["parameters"].update(
        mode="raw", jsonOutput="={{ $json }}"))),
    ("the count step keeps a value that is not a number", lite_check_plant(lambda n, wf: (
        n["Count servers"]["parameters"]["options"].update(ignoreConversionErrors=True),
        count_rows(n)[0].update(value="={{ $json.content[0].text.servers }}")))),
    ("the count step continues on error", lite_check_plant(lambda n, wf: n["Count servers"].update(onError="continueRegularOutput"))),
    # field-1's Low: a Lite answer with no list of servers read as 0 servers.
    ("a missing list counts as 0", lite_check_plant(lambda n, wf: count_rows(n)[0].update(
        value="={{ $json.content?.[0]?.text?.servers?.length ?? 0 }}"))),
    ("the Lite call feeds the count step, so a missing list is never asked about", lite_check_plant(feed_count_directly)),
    ("a missing list goes to the count step", lite_check_plant(lambda n, wf: wf["connections"]["Servers listed?"]["main"].__setitem__(
        1, [{"node": "Count servers", "type": "main", "index": 0}]))),
    ("the list check passes any answer", lite_check_plant(lambda n, wf: n["Servers listed?"]["parameters"]["conditions"]["conditions"][0].update(
        leftValue="={{ true }}"))),
    ("the failure step says status ok", lite_check_plant(lambda n, wf: n["List not answered"]["parameters"]["assignments"]["assignments"][0].update(
        value="ok"))),
    ("the failure step is disabled", lite_check_plant(lambda n, wf: n["List not answered"].update(disabled=True))),
]


class LiteCheck(unittest.TestCase):
    def test_the_lite_check_webhook_takes_the_morning_check_key_and_answers_a_count_only(self):
        self.assertEqual(lite_check_problems(LITE_CHECK), [])

    def test_each_planted_defect_of_the_lite_check_is_caught(self):
        import copy
        for name, plant in LITE_CHECK_PLANTS:
            with self.subTest(name):
                copy_ = copy.deepcopy(LITE_CHECK)
                plant(copy_)
                self.assertNotEqual(lite_check_problems(copy_), [], name)

    def test_the_lite_check_export_has_unix_line_ends(self):
        self.assertNotIn(b"\r", (ROOT / "engines" / "n8n" / "workflows" / "lite-mcp-check.json").read_bytes())


# #648, round 1 of PR 688: the message of "List not answered" is fixed text. It holds Lite's status when that is one of Lite's own words
# and `another status` otherwise, and never Lite's message, which can hold the token. The answer goes to the caller of the webhook and to
# whatever keeps the output of its curl.
LITE_CHECK_TOKEN = "f1Tok.en+Q7x9"
LITE_STATUS_WORDS = "['ok', 'empty', 'unavailable', 'not_collected', 'precondition', 'error'].includes($json.content[0].text.status) ? $json.content[0].text.status : 'another status'"
LITE_CHECK_CASES = [
    ("a status word and a message with the token", {"content": [{"text": {"status": "unavailable", "message": "bad " + LITE_CHECK_TOKEN}}]},
     "list_servers answered unavailable"),
    ("each status word", {"content": [{"text": {"status": "not_collected", "message": ""}}]}, "list_servers answered not_collected"),
    ("a status that holds the token", {"content": [{"text": {"status": "x " + LITE_CHECK_TOKEN, "message": "m"}}]},
     "list_servers answered another status"),
    ("a status in another letter case", {"content": [{"text": {"status": "ERROR", "message": "m"}}]}, "list_servers answered another status"),
    ("a status that is an object", {"content": [{"text": {"status": {"a": LITE_CHECK_TOKEN}, "message": "m"}}]},
     "list_servers answered another status"),
    ("a text with no status", {"content": [{"text": "not json"}]}, "Lite answered no list of servers"),
    ("no content", {}, "Lite answered no list of servers"),
]


def lite_check_messages(expression):
    """The message of "List not answered" for each of LITE_CHECK_CASES, with `expression` as its value."""
    assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
    done = subprocess.run([NODE, "-e", LIST_JS_EVAL], input=json.dumps({"expr": expression[4:-3], "items": [c[1] for c in LITE_CHECK_CASES]}),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    if done.returncode != 0:
        raise ValueError(done.stderr.strip()[-200:] or "node failed")
    return [g.get("value", g.get("threw")) for g in json.loads(done.stdout)]


def lite_check_message_problems(expression):
    got = lite_check_messages(expression)
    return [f"{name}: the message is {ascii(g)[:200]}" for (name, _, want), g in zip(LITE_CHECK_CASES, got) if g != want]


def lite_check_message_of(wf):
    rows = {n["name"]: n for n in wf["nodes"]}["List not answered"]["parameters"]["assignments"]["assignments"]
    return [r["value"] for r in rows if r["name"] == "message"][0]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class LiteCheckMessage(unittest.TestCase):
    PLANTS = [
        ("Lite's message is joined back", lambda e: e.replace("'another status')", "'another status') + ': ' + ($json.content[0].text.message ?? '')"),
         "a status word and a message with the token"),
        ("any status is kept", lambda e: e.replace("(" + LITE_STATUS_WORDS + ")", "$json.content[0].text.status"),
         "a status that holds the token"),
        ("a status in another letter case is kept", lambda e: e.replace("['ok', 'empty'", "['ERROR', 'ok', 'empty'"),
         "a status in another letter case"),
        ("a status that is an object is written as text", lambda e: e.replace("(" + LITE_STATUS_WORDS + ")", "String($json.content[0].text.status)"),
         "a status that is an object"),
    ]

    def test_the_message_holds_only_a_status_word_of_lite_and_never_its_text(self):
        self.assertEqual(lite_check_message_problems(lite_check_message_of(LITE_CHECK)), [])

    def test_each_plant_fails_the_case_that_it_names(self):
        expression = lite_check_message_of(LITE_CHECK)
        for description, plant, name in self.PLANTS:
            with self.subTest(description):
                planted = plant(expression)
                self.assertNotEqual(planted, expression, description)
                self.assertTrue(any(p.startswith(name + ":") for p in lite_check_message_problems(planted)), description)


if __name__ == "__main__":
    unittest.main()
