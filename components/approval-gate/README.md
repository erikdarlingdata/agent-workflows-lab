# approval-gate

Lets a proposed action run only when a named person approved that exact action, in time, through a channel the workflow trusts. With no answer, nothing happens.

| Field | Value |
|---|---|
| Kind | Gate. |
| Input | `request`: the proposed action, the run key, the resume link of the wait, the named approvers and the time limit. `answer`: the verified token claims or `null`, the request, and the config's channel and key owner. `decide`: the request, the answer or no answer, the trusted channels, and the approvals already used. `check-resume`: the raw Authorization header of the resume call and the stored requests of the wait, as the build step gives them. See "Use", "The signed answer" and "Before the wait ends". |
| Output | `request`: the stored request and the text the approver sees. `answer`: `status`, `continue`, `outcome`, `reasons` and the `answer` that `decide` takes, or `null`. `decide`: `status`, `continue`, `outcome`, `reasons`, `action` and `payload_hash` (both `null` unless `continue` is true), and an audit `record`. `check-resume`: `status`, `continue`, `resume`, `reasons`, and `jwt_payload` only when `resume` is true. The output is ASCII JSON, with other characters escaped. |
| Status words | `request`: `ok`, or `precondition` when the input is incomplete, `expires_in_minutes` is not a positive, finite number, the action holds a key other than `kind`, `target` and `payload`, or the action holds a control or format character. `decide`: `ok` when the gate judged an answer: `outcome` `approved` (`continue` true), `rejected` (`continue` false), or `invalid` (`continue` false) when the answer does not count, with one reason for each rule that it breaks. A late answer is `invalid` too. `empty` when no answer came back: `outcome` `waiting` before the limit, `expired` after it. `precondition` only when the gate cannot read its input or the input is incomplete, with `outcome` `invalid`. See "Status". `error` when the gate itself failed. `answer`: `ok` with `continue` true and an `answer`, `empty` with `continue` true and no answer (decide then says `waiting` or `expired`), `ok` with `continue` false and outcome `invalid` when the token breaks a rule, `precondition` when the input cannot be read. See "The signed answer". `check-resume`: `ok` with `resume` true, or `ok` with `resume` false and the reason (unsigned, another key, a claim that `answer` refuses, another run), `precondition` when the input, the fix test's settings file or the key cannot be read, or openssl cannot check. See "Before the wait ends". |
| Changes | Nothing. The request ID comes from the run key and the hash of the action, so building the same request twice gives the same request. Recording that an approval was used is the caller's job. See "Single use". |
| Permissions | `approval_gate.py` has none: it reads only its JSON input, and for `check-resume` the fix test's settings file and the approver's public key it names, and it runs `openssl` to check the signature. `sign_approval.py` runs on the approver's machine. It reads the approver's encrypted private key file and the approval file, runs `openssl` to sign, and POSTs the signed token to the `resume_url` in the approval file. The step that carries out an approved action holds the permission for that action, and the agent steps never do. |
| Time limit | The request's own `expires_in_minutes` (default 240). The gate does not wait. The engine waits, then calls `decide`, with or without an answer. |
| Test | `python components/approval-gate/test_approval_gate.py`. It catches a gate that lets the action run when the wait ends or when any answer comes back. Each file in `test-data/` holds a `decide` input and the verdict it must get. Other checks assert that each answer that does not count is `ok` with `continue` false and its reason, that input the gate cannot read is `precondition`, that the action comes back only with an approval, that the record shows what the answer approved, that a payload outside ASCII keeps its text and hash on a host whose code page is not UTF-8, and that `NaN` and `Infinity` are refused. Every case runs again under a stand-in for the time parsing of Python 3.10. Then the test plants twenty-nine defects one at a time, such as "no late-answer check" and "a missing `already_used` counts as none used". It fails if any check fails, if the folder holds fewer cases than it should, or if a planted defect passes every check. `python components/approval-gate/test_answer.py` runs the cases of the `answer` command and plants forty-eight defects in it. `python components/approval-gate/test_sign_approval.py` runs the signer against a fake `openssl` and a local HTTP server, signs once for real with a throwaway key, and plants forty-two defects in it. Its redirect case answers 301, 302, 303, 307 and 308 in turn and checks that only the first address gets a request. `python components/approval-gate/test_check_resume.py` makes two throwaway RSA pairs with `openssl`, runs a case for the accepted answer and one for each refusal (unsigned, another key, each claim rule of `answer`, another run, expired) and for each `precondition`, and plants twenty-six defects in `check-resume` and two in the reader of `fix_test.py` that it uses, one check removed at a time, each of which must fail its own case. It is skipped, with a message, when openssl is missing. |

## Lesson

An approval step fails in ways that look like approval:

- The wait ran out and the workflow went on. Some engines end a wait at its limit the same way they end it on an answer. The engine spike in this repository saw exactly that. So the gate treats the end of a wait as no answer, and no answer as no.
- The person approved a draft, and the action changed after that. The comment text, the statement or the target was edited between the approval and the run. So the answer must carry the hash of the exact action it approves, and the gate compares it with the action that will run.
- The approval came from the wrong place. Another agent passed on "they said yes" from a different conversation, or an agent answered by itself. An approval counts only when a named person gives it directly, through a channel the workflow trusts. The gate refuses a relay through a channel it does not trust. A relay through the trusted channel looks the same to the gate as the person's own answer, so only the identity that the wiring takes from the channel's sign-in stops it.
- An old approval was used again. A yes given for one run let a later run go ahead. The request ID ties the answer to one run, and a record of used approvals stops a second use. The workflow must always say which approvals were used. A missing list is not an empty list.
- A late yes. The approver answered after the limit, and the workflow treated it as on time. An answer after `expires_at` does not count.
- The action that ran was not the action that was approved. The step that ran it took the statement from somewhere else, such as an agent's output. So `decide` returns the approved action, and the step runs only that.

The approver must see what will run, not a summary of it. The request text shows the kind, the target, the exact payload, the start of its hash and the limit. It also says what happens with no answer: nothing. `request` refuses an action whose `kind` or `target` holds a control, format, line separator or paragraph separator character (Unicode categories Cc, Cf, Zl, Zp), a newline included, and an action whose shown text holds one other than the newlines between its lines. A terminal acts on those characters, so the approver could read another action than the one that is hashed. The refusal is a `precondition` with the reason "the action holds a control or format character, so the text shown could differ from the action". Those four categories are not the only code points that a terminal draws as nothing or reorders (a Hangul filler, a braille blank, a run of Hebrew letters), so the shown kind, target and payload are written as JSON with every character outside ASCII as a `\u` escape (the kind and the target in quotes), and the approver reads the escape. Only the shown text changes: the hash is taken over the action as it is, so the digest and the signed bytes are the same. The hash covers the whole action and `decide` returns the whole action to run, but the text shows only `kind`, `target` and `payload`. So `request` and the signer refuse an action that holds any other key, with the reason `the action holds keys the approver would not see:` and the key names, written as JSON strings.

## Use

Build the request when the workflow has an action to propose:

```
python components/approval-gate/approval_gate.py request request.json
```

```json
{
  "action": {
    "kind": "run_sql_on_copy",
    "target": "StackOverflow2013 copy",
    "payload": {"database": "StackOverflow2013_copy", "statement": "CREATE INDEX ix_Posts_OwnerUserId ON dbo.Posts (OwnerUserId);"}
  },
  "run_key": "morning-check:2026-01-14",
  "resume_url": "http://127.0.0.1:8080/resume/1234",
  "approvers": ["dba.on.call"],
  "expires_in_minutes": 120
}
```

`resume_url` is the link of the wait that the approver's answer comes back to. The request keeps it, and `answer` refuses a token that was not signed for it. It is not part of the request ID, so a retry of the same run builds the same ID and waits at another link.

The engine stores `request`, sends `shows` to the approver, and waits until the limit. An answer must carry the request ID and the payload hash from the request:

```json
{
  "request_id": "8c1eb5eb21c9a7bf",
  "payload_hash": "<the request's payload_hash>",
  "decision": "approve",
  "approver": "dba.on.call",
  "approver_kind": "person",
  "channel": "chat",
  "answered_at": "2026-01-14T07:42:00Z"
}
```

When the wait ends, for any reason, the engine calls `decide` with the stored request and the answer, or `null` when nobody answered:

```
python components/approval-gate/approval_gate.py decide decide.json
```

```json
{
  "request": {"...": "the stored request"},
  "answer": null,
  "trusted_channels": ["chat"],
  "already_used": []
}
```

The wiring fills `approver`, `approver_kind`, `channel` and `answered_at` itself, never from the body of the answer. The first three come from the verified token claims and the config, through the `answer` command (see "The signed answer"), and `answered_at` is the host clock at the `answer` step (see "The signed answer"). A signed resume link proves only that the caller had the link, and a field in the body is the caller's own claim. The gate refuses an answer dated after its decision, so pass `now` from the clock that stamped `answered_at`, or from one that is not behind it.

The answer's `request_id`, `payload_hash` and `decision` must come from what the person approved, for example as values signed into the link or token that the person used. Never copy them from the stored request into the answer. Then the hash check would compare the request with itself.

The engine goes on to the action only when `continue` in the output is `true`, and the exit code is `0` when the engine reads one. A missing output, an error or any other value is a stop. The step that carries out the action runs only the `action` from the `decide` output. If it holds the action from elsewhere, it computes the hash of that action the same way and stops when it differs from `payload_hash` in the output. The engine stores `record` with the run, so the audit shows who approved what, when, through which channel, and what the gate decided. `record` keeps the request's hash and the answer's hash apart, with the answer's own request ID and decision, so a refused answer shows what the person approved, not only what the request asked. A `waiting` outcome means the engine called too early. It can wait and call again, and the answer still has to arrive before `expires_at`.

`now` is optional in both inputs and defaults to the current UTC time. The tests set it, so they give the same answer on any day.

The gate reads its input as bytes, as UTF-8, or as UTF-16 when the input starts with a byte order mark. So a host whose code page is not UTF-8 cannot change the payload that the approver sees and that the hash binds. `NaN` and `Infinity` are not JSON, and the gate refuses them. Times are ISO 8601 with a UTC offset, such as `2026-01-14T07:42:00Z`. They may have any number of fraction digits, and the gate keeps six, so a time with seven digits reads the same on every Python from 3.10.

## The signed answer

A resume link proves only that the caller had the link. So the approver signs, and the answer comes from the signature. The `answer` command builds the answer that `decide` takes:

```
python components/approval-gate/approval_gate.py answer answer.json
```

```json
{
  "jwt_payload": {"iss": "agent-workflows-lab", "sub": "dba.on.call", "aud": "http://127.0.0.1:8080/resume/1234", "iat": 1768376400, "exp": 1768381800, "jti": "<the token's random ID>", "decisions": [{"request_id": "8c1eb5eb21c9a7bf", "payload_hash": "<64 lowercase hex>", "decision": "approve"}]},
  "request": {"...": "the stored request, with its created_at and resume_url"},
  "approvers": ["dba.on.call"],
  "channel": "approver-key",
  "key_owner": "dba.on.call",
  "trusted_channels": ["approver-key"]
}
```

- `jwt_payload` is the claims of a token whose signature the engine verified, or `null` when no token came back. Only `null` means no token: a missing `jwt_payload` key is a `precondition`, so a typo in the wiring cannot read as "nobody answered". `channel` and `key_owner` come from the config, the same way: `channel` is the channel that the key stands for, and `key_owner` is the name of the person who holds the key, which is the public key of the engine's credential. Nothing from an agent's output may be merged into this input, because a writer of the object can set every field of it, `jwt_payload`, `channel` and `key_owner` alike, and then no field is the engine's own. Nothing else in the input is read except `request` and the optional `now`. A `body`, `query` or `headers` in the input are ignored, because they are the caller's own claim. `approvers` and `trusted_channels` are read by `decide`, not here, so the wiring can pass one config object to both.
- It takes the one `decisions` entry whose `request_id` is the request's. `approver` is `sub`. `approver_kind` is `person` and `channel` is the config's, both only when `jwt_payload` is an object. `jti` is the token's own ID, so the record names the one token. `answered_at` is the host clock at that moment, the clock that `decide` uses for `now`. Any other claim, even one named `approver` or `channel`, is not read.
- No token, or no entry for the request: `status` `empty`, `continue` true, `answer` `null`. `decide` then says `waiting` or `expired`, as it does for no answer.
- A token that breaks a rule is `ok` with `continue` false, outcome `invalid` and `answer` `null`, with one reason for each broken rule: `the token has no sub` (missing or blank), `the token's decisions is not a list`, `the token's iss is not agent-workflows-lab`, `the token was not signed for the resume link of this request` (`aud` is not the request's `resume_url`, compared as exact text), `the token's iat is missing or is not a whole number`, `the token's exp is missing or is not a whole number`, `the token has expired` (`exp` is at or before the time of the answer), `the token was signed more than 300 seconds before the request was built` (`iat` is more than 300 seconds before the request's `created_at`, which allows for clock skew), `the token was signed more than 300 seconds after the clock of this step` (`iat` is more than 300 seconds after `now`, which allows for the same skew in the other direction, and an `iat` exactly 300 seconds after `now` passes), `the token's sub is not the owner of the key` (`sub` differs from `key_owner`, compared as exact text), `the token has two decisions for this request`, `the decision's payload_hash is not 64 lowercase hex characters`, `the decision is neither approve nor reject`. Each request is judged alone, so a decision for another request in the same token is not an error.
- `precondition` when the input cannot be read: it is not an object, it has no `request` or a request with no `request_id`, `jwt_payload` is missing, or is neither an object nor `null`, and for a token: no `channel`, no `key_owner`, a request with no `resume_url` or a `created_at` that is not a time. `now` that is not a time is a `precondition` too.
- The exit code is `0` only when `continue` is true, which is when `decide` may be called.

The time claims matter because the request ID comes from the run key and the action, so a retry of the same run builds the same ID. A token signed for the first try has the first try's `aud` and an `iat` before the retry's `created_at`, and `answer` refuses it for both reasons.

The `request_id`, `payload_hash` and `decision` in the answer are the ones the approver signed. `decide` compares them with the stored request, so a token for another payload or another run is refused there.

## Before the wait ends

A wait that ends on any answer lets anyone who can reach the resume call close it: the decide step then approves nothing, but the requests of that wait can no longer be approved. The `check-resume` command says whether an answer may end the wait, so the rule lives here and not in each engine. An engine with no signed resume of its own calls it first and ends the wait only when `resume` is true, passing `jwt_payload` on as the verified claims. On `resume` false it does not resume, and the run keeps waiting.

```
python components/approval-gate/approval_gate.py check-resume [input.json] [--settings fix-test.json]
```

```json
{
  "authorization": "Bearer <the compact token>",
  "body": null,
  "requests": [
    {"finding_id": "...", "request": {"request_id": "8c1eb5eb21c9a7bf", "run_key": "nightly-2026-01-14", "resume_url": "...", "created_at": "...", "...": "..."}, "shows": "..."}
  ]
}
```

- `authorization` is the raw Authorization header of the call that would resume the wait, or `null` when it came with none. A missing key is a `precondition`. `body` is optional: the raw body of that call as text, the object the engine parsed from it, or `null` (the same as no `body` key). `requests` is the `requests` of the build step for this wait, the list that `engines/morning-check/approval_decide.py` takes: `{finding_id, request, shows}`, of which only `request` is read, and of it only `request_id`, `run_key`, `resume_url` and `created_at`. Every request must have all four, and all must have one `run_key` and one `resume_url`, or the input is a `precondition`. Any other key is a `precondition` with its name, so nothing in the input can name the key, the key owner, the clock or the claims.
- `sign_approval.py` sends the token twice, as `Authorization: Bearer <token>` and as the body `{"token": "<token>"}`. An engine whose wait passes no request header to the flow (Windmill CE) passes `authorization` `null` and the body as `body`. The body's token is read by the same rule as a header (`Bearer ` and that token) and judged by the same functions. With a header and a body token, the two must be one token. No body, a blank body and a missing, null or blank `token` carry no token. To decide, such an engine passes `"Bearer " + ` the body's token as `authorization`, so the two steps read the same token, and decide checks that its claims are `jwt_payload`.
- On an engine that ends the wait on any call of the link, before any step can run (Windmill CE), "keeps waiting" means that on `resume` false the flow starts a new wait, which lasts until the request's `expires_at`. n8n keeps the same link for the new wait, because it makes one resume token for each execution. An engine that makes a new link for each wait, such as Windmill CE, must give the approver the new link. The earlier token's `aud` and the earlier approval file's `resume_url` name the earlier link. The engine can write the new link in a new approval file. The approver signs again for it, and a token for an earlier link is refused on its `aud`.
- The approver's public key and its owner are the fix test's own: the `approver_public_key` and the `approver_key_owner` of its settings file, `~/.step-runner/fix-test.json` (or `--settings`), read and judged as `fix_test.py` reads and judges it. The token is read and its RS256 signature checked by `fix_test.py`'s own `read_token` and `verify_signature`, so there is one check of the signature, not a copy.
- The engine passes the output of its last `check-resume` call of the wait to the decide step as `resume_check` (`null` when it never ran). When that output says `precondition` and the wait then ran out with no answer that counted, the decide step gives its reasons as `resume_refused_precondition`, and the fixes report says that the answers were refused, so `expired` after a broken setup does not read as an approver who did not answer.
- Output: `{"status": "ok", "continue": true, "resume": true, "reasons": [], "jwt_payload": {...}}` when the answer may end the wait, and `{"status": "ok", "continue": false, "resume": false, "reasons": ["..."]}` when it may not. `continue` is `resume`, so the step runner's rule for every 200 holds. `jwt_payload` is there only when `resume` is true. The exit code is `0` only then.
- `resume` false, `status` `ok`, one case at a time, in this order:
  - body: `the body of the answer is not a JSON object`, `the body of the answer has a key more than once`, `the token in the body of the answer is not a string`, and `the token in the body of the answer is not the token of the Authorization header` (also when the header is not `Bearer` and a token).
  - unsigned: `the answer carries no signed token: the Authorization header is not Bearer and a token` unless the header is the scheme `Bearer` in any case, one space and three base64url parts joined by dots (`BEARER`, which `approval_decide.py` uses as `gate.BEARER`, so the two steps read one header one way), and the reasons of `read_token` for a token that is not three base64url parts or whose header does not say RS256 (`alg: none` among them).
  - another key: `the signature of the token does not verify against the approver's public key`, which is also the reason for claims changed after signing.
  - a claim that `answer` refuses, with `answer`'s own functions and words, all reasons at once: `sub` missing, `decisions` not a list, `iss` not this system, `aud` not the wait's `resume_url`, `iat` missing, `exp` missing or at or before the host clock (`the token has expired`), `iat` more than 300 seconds before the latest `created_at` of the requests (a token of an earlier try of the same run, which waits at another link), `iat` more than 300 seconds after the host clock, and `sub` not the `approver_key_owner`. So a token that decide would call invalid never ends the wait.
  - another run: `the token's decisions are not for the requests of this wait`, unless the token has at least one decision and every decision is an object whose `request_id` is the `request_id` of one of the wait's `requests` and is the request ID of the wait's `run_key` and the decision's `payload_hash`. A request the approver skipped has no decision, so a token for some of the wait's requests resumes: the requests in `jwt_payload`'s `decisions` are decided, and the others stay undecided. A token with no decision fits any wait and is refused. Then, for each request of the wait, `the token has two decisions for this request` and `the decision is neither approve nor reject`. A reject is a decision: a token that rejects resumes, and decide says `rejected`.
- `precondition`, `resume` false: the input is not an object, has another key, has no `authorization` key, or has no `requests` list whose every `request` has `request_id`, `run_key`, `resume_url` and `created_at`, with one `run_key` and one `resume_url` for all; the settings file cannot be read, has no `approver_public_key`, or names one that is not absolute (the fix test's own reasons); the settings file has no `approver_key_owner`; the key file cannot be read, or openssl cannot load it as a public key (a file that is not a key, an empty file, a private key, a file of two or more PEM blocks); openssl is not on PATH or cannot check the signature. `error` when the command itself failed. Neither ever resumes.
- The decide step still judges each request with `answer` and `decide`, and the fix test still checks the token's signature.

## The approver's side

The approver runs `sign_approval.py` on their own machine. It uses the standard library and the `openssl` command, which ships with Git for Windows, macOS and Linux.

```
python components/approval-gate/sign_approval.py reports/morning-check-2026-01-14.approval.json --approver dba.on.call
```

- It reads the approval file (below). For each request it rebuilds the shown text, the payload hash and the request ID from the `action`, with this component's own functions, and refuses the whole file when any value differs. Nothing is shown from a file that fails.
- It prints each request's `shows` text and asks `approve`, `reject` or `skip`, typed in full. Anything else asks again, and the end of the input stops the run with nothing signed.
- It signs one RS256 token with `openssl dgst -sha256 -sign`. openssl asks for the key's passphrase on the terminal, for each approval. The script never takes the passphrase, never passes `-passin`, and refuses a key that is not an `ENCRYPTED PRIVATE KEY`, so a student who skipped the passphrase is told so.
- It refuses a plain `http` link unless the host is `127.0.0.1`, `::1` or `localhost`, because the token would cross the network in the clear. It also refuses a link that cannot be parsed, such as `http://[::1/ok`, before anything is shown.
- It POSTs the token to `resume_url` with `Authorization: Bearer <token>` and prints the HTTP status only, never the token. It follows no redirect, so the token goes only to the address in the file. Exit `0` for a 2xx answer, or when every request was skipped and nothing was sent. Exit `1` for everything else.

`--key` names the private key (default `~/.approval/key.pem`).

### Key setup

Make the key once, on the approver's own machine:

```
mkdir ~/.approval
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc -out ~/.approval/key.pem
openssl pkey -in ~/.approval/key.pem -pubout -out ~/.approval/key.pub.pem
```

The first command asks for a passphrase, and the second asks for it again. Keep `key.pem` on that machine. Only `key.pub.pem` goes to the workflow. If PowerShell cannot find `openssl`, run the commands in Git Bash, or put the `usr\bin` folder of the Git installation on `PATH`. In a Git Bash window that is a terminal emulator, the passphrase prompt may need `winpty` in front of the command.

### How the engine verifies

The engine that waits for the answer must check the token's signature before it passes anything on. Set it up with a JWT credential that has these values:

- Key type: PEM key. Algorithm: RS256.
- Public key: the contents of `key.pub.pem`. Private key: blank. The engine can then verify tokens but cannot make one.
- Do not use HS256. That credential would hold the secret that signs, so anyone who can read the workflow's credentials could approve.

A call with no token, a wrong key or `alg: none` is refused by the engine, and the run stays waiting. The engine is not asked to check `exp`, `iss` or `aud`. `answer` checks them, against the clock of the `answer` step and the stored request, and refuses the token with its own reason. So an engine that checks `exp` too only refuses sooner. The wiring gives only the verified claims to `answer`, as `jwt_payload`. The settings of one engine are the job of the wiring for that engine. This component cannot see them.

### The claims

| Claim | Value |
|---|---|
| `iss` | `agent-workflows-lab`. `answer` refuses any other. |
| `sub` | the approver's name, from `--approver`. It must be listed in the request's `approvers`, and it must be the `key_owner` that the config names next to the key. |
| `aud` | the `resume_url` of the approval file, which is the request's `resume_url`. `answer` refuses any other. |
| `iat` | when the token was signed, as whole seconds. `answer` refuses it more than 300 seconds before the request's `created_at`, and more than 300 seconds after the clock of the step, because the approval record says when the approver signed. |
| `exp` | `expires_at` of the approval file, as whole seconds. `answer` refuses a token whose `exp` is at or before the time of the answer. |
| `jti` | a random ID for the token. `answer` carries it into the answer, and `decide` into the record. |
| `decisions` | a list with one `{request_id, payload_hash, decision}` for each request that was approved or rejected. A skipped request has no entry. |

### The approval file

The workflow writes `<run_key>.approval.json` and puts its path in the report:

```json
{
  "run_key": "morning-check:2026-01-14",
  "resume_url": "http://127.0.0.1:8080/resume/1234",
  "expires_at": "2026-01-14T09:10:00Z",
  "requests": [
    {
      "request_id": "<the request's request_id>",
      "payload_hash": "<the request's payload_hash>",
      "action": {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;"}},
      "shows": "<the shows text from the request command>"
    }
  ]
}
```

`resume_url` must be an `http` or `https` URL that can be parsed, and a plain `http` URL must name `127.0.0.1`, `::1` or `localhost`. `expires_at` has a time zone. Each request has all four fields. The signer refuses the file when two requests have the same `request_id`, or when any value differs from what it rebuilds from the `action`. It also refuses the whole file when an action holds a key other than `kind`, `target` and `payload`, and, before the comparison with `shows`, when an action holds a control, format, line separator or paragraph separator character, so a file written without the `request` command is refused too.

### What this does not prove

1. That the key holder is the named person. A shared or stolen key plus its passphrase signs as them.
2. That the person read the payload. The signer shows it as text, and refuses an action whose characters could change what a terminal prints, but it cannot make anyone read it.
3. That the host is clean. An agent with a shell in the same account that learns the passphrase can sign.
4. The engine checks no `aud`, `iss` or `exp`, so any token from that key passes the engine. The binding to the key owner, the wait, the time and the payload is in the claims. `answer` checks `iss`, `aud`, `iat`, `exp` and `sub`, and `decide` checks the payload.
5. The credential is not part of a workflow export, so a credential set to HS256 or `none` passes every file test. Only a live run covers it.
6. One credential means one key, so one approver. The config names the owner of that key as `key_owner`, and `answer` refuses a `sub` that differs, so the holder of the key cannot sign as another name in `approvers`.
7. `answered_at` is the host clock at the `answer` step, with its fraction of a second when it has one, so an answer 0.5 seconds after `expires_at` is late. A slow step near the limit makes an on-time yes late. That fails closed. The signer never extends `exp`, so the morning check's decide step holds back an approval that cannot finish its fix test before `exp` (the fix test reads the clock again and refuses an expired token), and the report says so (#493).
8. The raw token stays in the run data. The wiring that receives the call stores the whole request, including its `Authorization` header, and the engine used in this lab does not hide it. The lab does not try to redact it. `answer` refuses the token once `exp` has passed, and refuses it for any other wait, because `aud` is the resume link of one wait. A used approval cannot be used again. Until then anyone who can read the run data and the link of that wait can send the token again. Treat the run data as sensitive.

## Single use

The gate keeps no state, so the caller records each approval that let an action run. `already_used` is the list of request IDs whose approval was used, as strings. Pass `[]` when none was. A missing or `null` list, or a list of anything other than strings, is a `precondition`, because the gate cannot check single use without it.

With `run-ledger`, the step that carries out the action takes a claim first: it calls `run_ledger_begin_step` with the effect key `approval-used:<request_id>`, the name that `run-ledger` gives. The step runs the action only when the decision is `go`. A retry gets `already_done` and skips it. That claim is the lock for single use. `run-ledger` does not list the effect keys that it holds, so it cannot fill `already_used`. A caller that keeps used IDs in a store of its own passes them in `already_used` as a second check.

## Status

The `status` and `continue` fields follow rule 3 of `CONTRIBUTING.md`, as amended in pull request #20. The status says whether the gate could do its job. `continue`, `outcome` and `reasons` say what it found.

- An answer that does not count is a job done. The gate read the answer and refused it. So the status is `ok`, `continue` is false, `outcome` is `invalid`, and `reasons` says why. These answers do not count:
  - The approver is not named in the request.
  - `approver_kind` is not `person`.
  - The workflow names no trusted channel, or the answer came through a channel that it does not trust.
  - The request ID or the payload hash is not the one in the request.
  - The decision is neither `approve` nor `reject`.
  - The answer came after `expires_at`.
  - The answer is older than the request, or dated after the decision.

  A stored action whose hash changed after the request was built gets the same verdict. So does an approval that was already used.
- `precondition` is only for input that the gate cannot read or that is incomplete. The workflow must fix its wiring, not ask the approver again. These inputs are a `precondition`:
  - The input is not a JSON object, it holds `NaN` or `Infinity`, or it has no `request`.
  - For `request`, an action whose `kind`, `target` or shown text holds a control or format character, an action with a key other than `kind`, `target` and `payload`, or no `resume_url`.
  - The request has no `request_id`, `action`, `payload_hash`, `approvers`, `created_at` or `expires_at`, or it names no approver.
  - A time in `now`, `request.created_at`, `request.expires_at` or `answer.answered_at` is not ISO 8601 or has no time zone.
  - The answer is not a JSON object.
  - For `answer`, no `jwt_payload` key (only `null` means no token), and for a token: no `channel` or `key_owner`, a request with no `resume_url`, or a `created_at` that is not a time.
  - `already_used` is missing, `null`, or not a list of request IDs.
- An answer with no `answered_at` is a `precondition` too. The wiring stamps `answered_at` when the answer arrives, like `approver` and `channel`. Without it, the gate cannot tell whether the answer came in time.
- `continue` is true only for `ok` with `outcome` `approved`. The exit code of `decide` is `0` only then.
