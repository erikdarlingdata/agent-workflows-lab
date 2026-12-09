"""One call of a Lite tool over MCP (JSON-RPC over HTTP), as the n8n MCP Client steps make it.

It gives back the MCP result as Lite gave it, with each text block of its content list parsed when it holds JSON, which is
what an MCP client step hands over and what the morning-check steps read. In a result with isError true, the text of each
text block is then cleaned as the message of a JSON-RPC error is, with no cut (see cleaned). Content that is not a list is
left as Lite gave it, and nothing in it is parsed. A call that failed gives {"error": {"message": ...}}, like an n8n step
with "On Error: continue". With is_error_fails true, a result that LangGraph's LiteMCP reads as a failed call is a failed
call too: {"error": {"message": ...}, "result_failed": True}, with the text that read_servers of LangGraph writes for it
(#653). Those are a result with isError true, content that is not a list, no text block, and a first text that is not a
string or not JSON (see failed_text). Only "List servers" sets it. It uses no proxy and follows no redirect, so the token
goes to lite_url only (#485). A token that is not printable ASCII with no space, on one line, is refused before any
request (#525). So is a token of more than 1,024 characters (#547). It decides nothing about the morning check.

The script is inline in the flow and uses the standard library only, as every script of the flow does, so it cannot
import the hide step of engines/morning-check/mc_common.py: the workers have no copy of the repository, and a workspace
script needs uv on the workers.
"""
import functools
import http.client
import json
import re
import unicodedata
import urllib.error
import urllib.request

# The Unicode categories that are written as escapes: controls (Cc), format characters such as U+202E, which turns the
# text after it around (Cf), surrogates (Cs), private use (Co), unassigned (Cn), and the line and paragraph separators
# (Zl, Zp). Some characters of other categories also show as nothing, such as U+3164 (Lo), U+FE0F (Mn) and U+2800 (So),
# and they stay as they are (field-1's review of PR 366).
HIDDEN = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
# What the Lite token may be (#525): printable ASCII with no space, on one line. It is checked as it is, with no strip,
# so a space or a line break at either end is refused. read_token in engines/step-runner/agents/claude_cli.py strips
# the token first. read_token also checks the shape rule TOKEN_SHAPE, which refuses a quote, an apostrophe and a
# backslash, and takes 1,024 characters at most, as this rule does. This rule takes the three, because without_token
# finds the forms in which JSON and repr write them. Lite gets a folded line, a tab or a NUL in the header as it is,
# and the search for the token can miss the form in which Lite writes such a character back. The rule takes 1 to 1,024 characters (#547). token_pattern has a group for each
# character of the token, so the build of the pattern grows with the token, and with a token of 1 MB it did not end in
# 30 s. A longer token gets TOKEN_REFUSED too.
TOKEN_SHAPE = re.compile(r"[\x21-\x7e]{1,1024}")
TOKEN_REFUSED = "the Lite token is not printable ASCII with no space, on one line"


class FollowNoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect. urllib's own handler follows a 302 or a 303 as a GET with the same headers, so it would send the
    token to the new address, which can be another host. With no new request, urllib raises the answer as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def shown(text):
    """The text with each character of a HIDDEN category written as \\uXXXX, or as \\U00XXXXXX above U+FFFF."""
    return "".join((f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08x}") if unicodedata.category(c) in HIDDEN else c
                   for c in text)


def json_forms(c):
    """The ways in which a JSON string can write the character c of the token: as it is, but \\" for a quote and \\\\ for a
    backslash, also \\/ for a slash, and \\uXXXX of c in either letter case."""
    forms = {f"\\u{ord(x):04x}" for x in (c.lower(), c.upper())}
    forms.add({'"': '\\"', "\\": "\\\\"}.get(c, c))
    if c == "/":
        forms.add("\\/")
    return forms


def repr_forms(c):
    """The ways in which Python's repr can write the character c of the token in a string: \\\\ for a backslash, an
    apostrophe as it is or as \\' (repr writes \\' when the string holds both kinds of quote), and any other c as it is."""
    return {"\\": {"\\\\"}, "'": {"'", "\\'"}}.get(c, {c})


def token_pattern(token):
    """The pattern that finds the token in a text that Lite wrote: in the forms of JSON and of repr, and as it is (#525).
    The token is printable ASCII with no space (TOKEN_SHAPE). Each form is one pattern. In it, no way to write one
    character is the start of another way, so at most one way fits at each place, and a search that fails takes linear
    time. A text that mixes the forms, such as a JSON \\" and a backslash as it is, is not found."""
    forms = ["".join("(?:" + "|".join(map(re.escape, sorted(spell(c)))) + ")" for c in token)
             for spell in (json_forms, repr_forms)]
    return "|".join(forms + [re.escape(token)])


@functools.lru_cache(maxsize=8, typed=True)
def token_regex(token):
    """token_pattern of the token, compiled in any letter case. It is built once for each token, not for each string that
    walked visits. With a build for each string, an isError text that is a list of 40,000 short strings took seconds of
    CPU time. typed keeps a subclass of str apart from a str with the same text."""
    return re.compile(token_pattern(token), re.IGNORECASE)


def without_token(text, token):
    """The text with the token replaced by [hidden] in any letter case, in each form of token_pattern. An empty token
    hides nothing."""
    return token_regex(token).sub("[hidden]", text) if token else text


# The text of a block whose inner object json.dumps cannot write back, so that no step parses an inner level that was not
# cleaned. Python 3.12 writes back any object that json.loads gave. Python 3.10 counts both against one recursion limit.
TOO_DEEP = "the text of the error is JSON nested too deep to write back"


def cleaned(text, token):
    """The text of a text block of an isError result, which can hold the token and hidden characters, as the message of a
    JSON-RPC error can (#378). lite_call has parsed the text once. A text that is still a string is parsed once more, as
    mc_common.unwrap parses it. When that gives an object, the only thing unwrap reads there, the object is walked and
    written back with json.dumps, ensure_ascii False. So the two levels that unwrap and classify read are cleaned, and a
    JSON escape of the token or of a hidden character is found at either level. No step reads a third level. Any other
    string, and an object or a list, is walked as it is. Nothing is cut, so the result keeps the shape that later steps
    read."""
    if not isinstance(text, str):
        return walked(text, token)
    try:
        inner = json.loads(text)
    except (ValueError, RecursionError):
        inner = None
    if not isinstance(inner, dict):
        return shown(without_token(text, token))
    try:
        return json.dumps(walked(inner, token), ensure_ascii=False)
    except RecursionError:
        return TOO_DEEP


def walked(value, token):
    """The value with each string in it, the keys of an object too, through the token step and then the escapes of shown.
    Two keys that clean to one text keep one key, with the value of the later one in Lite's order, at the place of the
    first, as json.loads keeps a key that is written twice. The walk keeps a list of what is left, with no recursion,
    because json.loads can give an object nested deeper than the recursion limit of Python."""
    if isinstance(value, str):
        return shown(without_token(value, token))
    todo = [value]
    while todo:
        node = todo.pop()
        if isinstance(node, list):
            for i, item in enumerate(node):
                if isinstance(item, str):
                    node[i] = shown(without_token(item, token))
                elif isinstance(item, (list, dict)):
                    todo.append(item)
        elif isinstance(node, dict):
            items = list(node.items())
            node.clear()
            for key, item in items:
                if isinstance(item, str):
                    item = shown(without_token(item, token))
                elif isinstance(item, (list, dict)):
                    todo.append(item)
                node[shown(without_token(key, token))] = item
    return value


def refusal_text(err, token=""):
    """Only the code and the message of a JSON-RPC error, each when it is of its own type (field-1's merge review of PR 349).
    The code is kept when it is an integer whose absolute value is below 2**63. The message gets the token replaced by
    [hidden] in any letter case, then is cut to its first 200 characters, and then shows each HIDDEN character as an escape."""
    if not isinstance(err, dict):
        return "the error is not an object"
    code, message = err.get("code"), err.get("message")
    parts = [str(code)] if isinstance(code, int) and not isinstance(code, bool) and abs(code) < 2 ** 63 else []
    if isinstance(message, str):
        # Before the cut, so that a token that the cut would split is still found whole.
        parts.append(shown(without_token(message, token)[:200]))
    return " ".join(parts) or "the error has no code or message"


# The bounds and the texts of LangGraph's read of an isError result, from engines/langgraph/morning_check.py (#653).
WALK_DEPTH, WALK_SIZE = 32, 10000
TEXT_TOO_BIG = "[a text nested more than 32 levels deep or holding more than 10000 values: not shown]"
# An escape that shown writes, and a backslash-u that Lite wrote itself, as cut_whole_escapes finds them.
ESCAPE = re.compile(r"\\u[0-9a-f]{4}|\\U[0-9a-f]{8}")


def percent_forms(c):
    """percent_forms of LangGraph: %XX of the UTF-8 bytes of the character c of the token, and c as it is when c is not a
    percent sign."""
    return {"".join(f"%{b:02x}" for b in c.encode("utf-8"))} | ({c} if c != "%" else set())


def json_twice_forms(c):
    """json_twice_forms of LangGraph: each way of json_forms written again as JSON writes it."""
    return {json.dumps(f)[1:-1] for f in json_forms(c)}


def percent_twice_forms(c):
    """percent_twice_forms of LangGraph: each way of percent_forms with its percent signs encoded again."""
    return {f.replace("%", "%25") for f in percent_forms(c)}


@functools.lru_cache(maxsize=8, typed=True)
def wide_token_regex(token):
    """The token in the forms of token_pattern of LangGraph, in its order, then in the form of repr, and as it is, in any
    letter case (#653). Each form is one pattern, as in token_pattern. repr writes a token that LangGraph takes as it is,
    so for such a token this finds what LangGraph finds. The other Lite calls keep token_regex."""
    forms = ["".join("(?:" + "|".join(map(re.escape, sorted(spell(c)))) + ")" for c in token)
             for spell in (json_forms, percent_forms, json_twice_forms, percent_twice_forms, repr_forms)]
    return re.compile("|".join(forms + [re.escape(token)]), re.IGNORECASE)


def hidden_as_langgraph(text, token):
    """The text with the token replaced by [hidden], in each form of wide_token_regex. An empty token hides nothing."""
    return wide_token_regex(token).sub("[hidden]", text) if token else text


def one_line(text, limit, token):
    """one_line of LangGraph: the text with the token hidden, then cut to `limit` characters counted after the escapes of
    shown. An escape that would pass the limit is left out whole."""
    kept, size = [], 0
    for c in hidden_as_langgraph(str(text), token)[:limit]:
        piece = shown(c)
        if size + len(piece) > limit:
            break
        kept.append(piece)
        size += len(piece)
    return "".join(kept)


def cut_whole_escapes(text, limit):
    """cut_whole_escapes of LangGraph: the first `limit` characters of the text, or fewer, so that an escape that the cut
    would split is left out whole."""
    for m in ESCAPE.finditer(text, 0, limit + 10):
        if m.start() < limit < m.end():
            return text[:m.start()]
    return text[:limit]


def repr_text(value, token):
    """token_walked of LangGraph, for a block whose text is not a string: the str of the value with the token hidden in each
    string of it first, keys too. Two keys that hide to one text keep one key, with the later value. A value past level
    WALK_DEPTH, or more than WALK_SIZE values in all, gives TEXT_TOO_BIG. A number, a boolean and None stay as they are,
    and json.loads gives no other type."""
    seen = 0

    def walk(node, depth):
        nonlocal seen
        seen += 1
        if seen > WALK_SIZE or depth > WALK_DEPTH:
            raise OverflowError
        if isinstance(node, str):
            return hidden_as_langgraph(node, token)
        if isinstance(node, dict):
            return {walk(k, depth + 1): walk(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        return node

    try:
        return str(walk(value, 0))
    except (OverflowError, RecursionError):
        return TEXT_TOO_BIG


def failed_text(result, tool, token):
    """None when LangGraph's LiteMCP reads the result as data. Else the text that read_servers of LangGraph writes after
    "list_servers answered error: " (#653). The tests are those of LiteMCP, in its order. Content that is not a list gives
    a fixed text. Then isError true, no text block, or a first text that is not a string gives the first text, or
    repr_text of it, and one_line at 300. With no text block, that text is a fixed text. Then a first text that is not
    JSON gives a fixed text. read_servers takes one_line at 300 once more, and cut_whole_escapes at 200."""
    content = result.get("content")
    if not isinstance(content, list):
        said = f"the content in the result of {tool} is not a list"
    else:
        texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if result.get("isError") is True or not texts or not isinstance(texts[0], str):
            first = texts[0] if texts else f"{tool} gave no text"
            said = one_line(first if isinstance(first, str) else repr_text(first, token), 300, token)
        else:
            try:
                json.loads(texts[0])
            except (ValueError, RecursionError):
                said = f"the text of {tool} is not JSON"
            else:
                return None
    return cut_whole_escapes(one_line(said, 300, token), 200)


def main(tool: str, arguments: dict, lite_url: str, lite_token: str, timeout_seconds: int = 60,
         is_error_fails: bool = False):
    # Before the request, so that no header with such a token goes out. A subclass of str is refused too, because its own
    # methods could give the token step another text than the one in the header.
    if type(lite_token) is not str or not TOKEN_SHAPE.fullmatch(lite_token):
        return {"error": {"message": TOKEN_REFUSED}}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}}).encode("utf-8")
    headers = {"Authorization": "Bearer " + lite_token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    try:
        # The empty ProxyHandler keeps the token off any proxy that the environment of the job names (#485).
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)
        with opener.open(urllib.request.Request(lite_url, body, headers), timeout=timeout_seconds) as answer:
            text = answer.read().decode("utf-8")
    except urllib.error.HTTPError as refused:
        refused.close()
        if 300 <= refused.code < 400:
            # The new address is not given: it can hold a user and a password.
            return {"error": {"message": f"Lite answered {refused.code}, a redirect, and the step follows no redirect"}}
        return {"error": {"message": f"Lite answered {refused.code}"}}
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as problem:
        return {"error": {"message": f"Lite did not answer: {problem.__class__.__name__}"}}
    data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    try:
        doc = json.loads(data[0] if data else text)
    except (ValueError, RecursionError):
        return {"error": {"message": "Lite's answer is not JSON"}}
    # No other text of the answer goes into the message (field-1's second review of PR 330).
    if not isinstance(doc, dict):
        return {"error": {"message": "Lite's answer is JSON but not an object"}}
    if "error" in doc:
        return {"error": {"message": f"Lite refused the call of {tool}: {refusal_text(doc['error'], lite_token)}"}}
    result = doc.get("result")
    if not isinstance(result, dict):
        return {"error": {"message": f"the answer of {tool} has no result"}}
    # A step that sets is_error_fails reads a result as a failed call where LangGraph's LiteMCP does, isError true among
    # them (#653). Before the parse, so the text is the one that Lite wrote.
    if is_error_fails is True:
        failed = failed_text(result, tool, lite_token)
        if failed is not None:
            return {"error": {"message": failed}, "result_failed": True}
    # Only a list is content. A number, true, a string or an object is left as it is, as when there is no content.
    content = result.get("content")
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            try:
                block["text"] = json.loads(block["text"])
            except (ValueError, RecursionError):
                pass
        # After the parse. LangGraph's LiteMCP hides the token on this path too (PR 371), and isError is read as it reads it.
        if result.get("isError") is True and isinstance(block, dict) and block.get("type") == "text" and "text" in block:
            block["text"] = cleaned(block["text"], lite_token)
    return result
