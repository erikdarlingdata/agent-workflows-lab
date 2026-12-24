"""fix-test: run an approved set of query variants through sp_CompareQueryVariants (the DarlingData procedure, installed in
master) on a copy of the database, as a login that cannot change data.

usage:
    python fix_test.py [--settings settings.json] [input.json]

Reads one JSON object from the named file, or from standard input, and prints one JSON
object. The contract is in README.md. Standard library only.

The input is exactly `run_key`, `request_id`, `payload_hash`, `action` (the compare_query_variants
action from approval-gate) and `approval_token` (the approver's signed token). Any other key is
refused. The program, the server, the login, the password file, the copy, the approver's public key
and the result folder come from the settings file (`~/.step-runner/fix-test.json`, or the file
that --settings names), never from the input.

The step checks the approval itself: the RS256 signature of the token against the public key of
the settings file, then approve, the request ID, the hash of the action, iss, exp and the key
owner. It claims `<result_dir>/<run_key>.fix-<request_id>.json` (the result_dir of the settings file) before
it runs anything, so a second call with the same key returns the stored result and runs nothing.

It runs ONE batch through sqlcmd. Each variant goes into the batch as the hex of its UTF-16
text, inside CONVERT(nvarchar(max), 0x...), so no quote, GO or $( in a variant can change
the batch. The password reaches sqlcmd only in the child's SQLCMDPASSWORD.

Exit code: 0 when the status is ok, 1 for every other status.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # keep __pycache__ out of this folder and out of approval-gate
HERE = os.path.dirname(os.path.abspath(__file__))
# The hash, the request ID and the claim rules are approval-gate's own functions, never a copy: a copy could
# drift, and then the approver would approve one action while a different one runs.
sys.path.insert(0, os.path.join(HERE, "..", "approval-gate"))
from approval_gate import (  # noqa: E402
    ISSUER, check_decisions_list, check_entry_decision, check_entry_hash, check_exp_number, check_iss, check_key_owner,
    check_not_expired, check_one_entry, check_sub, entries_for, payload_hash, request_id_for)

KIND = "compare_query_variants"
# The whole input. The program, the server, the login, the password file and the result folder are in the settings file, so
# the input cannot name them, and a key of the input that is not here is refused. The result folder holds the claim that
# stops one approval from running twice, and the token does not tie the folder (#42, K), so an input that named it could
# send the same signed document with another folder and get a fresh claim.
INPUT_KEYS = ("run_key", "request_id", "payload_hash", "action", "approval_token")
TOKEN_PART = re.compile(r"[A-Za-z0-9_-]+")
TOKEN_ALGORITHM = "RS256"
# What `openssl dgst -verify` prints when the signature does not verify: "Verification failure" (3.x), "Verification Failure" (1.1).
VERIFY_FAILED = re.compile(rb"(?i)^verification failure\r?$", re.MULTILINE)
# The approver's key as `openssl pkey -pubout` writes it: one PEM block of a SubjectPublicKeyInfo (issue 251).
PUBLIC_KEY_PEM = re.compile(rb"-----BEGIN PUBLIC KEY-----\r?\n([A-Za-z0-9+/=\r\n]+)-----END PUBLIC KEY-----")
RSA_ALGORITHM = bytes.fromhex("06092a864886f70d0101010500")  # the OID rsaEncryption and NULL parameters
NOT_VERIFIED = "the signature of the token does not verify against the approver's public key"
KEY_NOT_READ = "the approver's public key file is not a PEM public key that the check can read, so the signature of the token cannot be checked"
KEY_MANY_BLOCKS = "the approver's public key file holds more than one PEM block, so the signature of the token cannot be checked"
KEY_NOT_RSA = "the approver's public key is not an RSA key (rsaEncryption), so it cannot check an RS256 signature"
RSA_MIN_BITS = 2048  # RFC 7518 section 3.3: a key for RS256 is 2048 bits or larger
# openssl refuses a larger modulus, and a larger exponent, only inside dgst -verify, where it reads as a signature that does not verify
RSA_MAX_BITS = 16384
RSA_MAX_EXPONENT_BITS = 64
KEY_TOO_SMALL = ("the approver's RSA key is {bits} bits, under the minimum of {minimum} bits for RS256 (RFC 7518 section 3.3), so the "
                 "signature of the token is not checked")
SETTINGS_TEXT_KEYS = ("server", "database", "copy_of", "login", "password_file", "approver_public_key", "approver_key_owner", "result_dir")
CONTROL_MARKER = "fix_test_control_twin"  # the extended property that install.sql sets on the twin that it made, with the value <instance>/<the copy>
HARNESS = "master.dbo.sp_CompareQueryVariants"  # the three-part name every check reads
# The call is two-part: a procedure named sp_ in master runs in the context of the database it is called from, so the variants run in the
# copy. The procedure has no database parameter, so a three-part call would run them in master.
HARNESS_CALL = "dbo.sp_CompareQueryVariants"
HASH_ADVICE = ("Run install.sql again, check HARNESS_REFUSALS, COLUMNS and the harness temp table names of query-variants against the new text, "
               "and then set harness_sha256")
SEPARATOR = "\x1f"  # a control character, which sqlcmd -k2 replaces with a space in every cell
RUN_KEY = re.compile(r"[A-Za-z0-9._-]{1,80}")
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
WINDOWS_DEVICE = re.compile(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?")
DEFAULT_TIMEOUT_SECONDS = 300
# The most of sqlcmd's output, stdout and stderr together, that the step keeps in memory. At more the step kills sqlcmd and answers error with the
# claim kept, because the variants ran or were running. The harness output is a check row and a few rows of cells cut at 256 characters, so a call
# that writes this much is a variant that loops and prints (#476).
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
# The least time that run_sqlcmd waits for each reader of a pipe after sqlcmd has ended or was killed, when the time limit is already spent (#514).
READER_GRACE_SECONDS = 1
# The one openssl call that checks the signature of the token. The step-runner limit of the fix-test entry must cover this, the sqlcmd
# limit and the start-up margin (issue 166).
OPENSSL_TIMEOUT_SECONDS = 30
# The margin of the same entry limit for start-up, the claim and the result file. The step-runner limit of the fix-test entry is the sqlcmd
# limit (DEFAULT_TIMEOUT_SECONDS), OPENSSL_TIMEOUT_SECONDS and this, so the three parts are named in one place (issue 175).
START_UP_MARGIN_SECONDS = 15
# The columns of the first result set of sp_CompareQueryVariants, in its order: one row for each variant. With #parameters it has three more, and the
# step makes no such table.
COLUMNS = ["variant_id", "variant_name", "results_match", "types_match", "type_differences", "control_caught", "original_repeats", "result_rows",
           "missing_rows", "extra_rows", "counts_differ", "difference_summary", "difference_sample", "order_matches", "cpu_ms_avg", "cpu_ms_min",
           "cpu_ms_median", "cpu_ms_max", "duration_ms_avg", "duration_ms_min", "duration_ms_median", "duration_ms_max", "duration_vs_original",
           "memory_granted_mb", "memory_used_mb", "dop", "threads", "top_waits", "query_plan", "plan_type", "error_message"]
# The columns that the step does not read: none of them decides a match. difference_sample holds rows of the copy and query_plan holds the text of a
# variant, so they stay out of the output, the claim file and the next model step.
UNREAD_COLUMNS = ("original_repeats", "difference_summary", "difference_sample", "memory_granted_mb", "memory_used_mb", "dop", "threads", "top_waits",
                  "query_plan", "plan_type")
# The columns of the second result set, one row for each timed run. The step skips it: the first one has the times of each variant.
RUN_COLUMNS = ("variant_id", "variant_name", "run", "run_order", "cpu_ms", "duration_ms", "memory_granted_mb", "memory_used_mb", "dop", "threads",
               "top_waits")
INTEGER_COLUMNS = ("result_rows", "missing_rows", "extra_rows", "counts_differ")
# The cpu and duration columns are decimals (sqlcmd prints .50, .000 and 4.057), and so is duration_vs_original.
DECIMAL_COLUMNS = ("cpu_ms_avg", "cpu_ms_min", "cpu_ms_median", "cpu_ms_max", "duration_ms_avg", "duration_ms_min", "duration_ms_median",
                   "duration_ms_max", "duration_vs_original")
# order differs: the rows are the same and in another order, which the procedure reports only with @check_order = 1. The step does not pass it, so the
# value is read to refuse a procedure that gives it anyway, and it never matches.
RESULTS_MATCH = ("original", "yes", "NO", "types differ", "order differs", "untrusted", "error")
TYPES_MATCH = ("original", "yes", "NO", "not checked")
# The column order_matches is returned whatever @check_order is: not checked for a variant when it is 0.
ORDER_MATCHES = ("original", "yes", "NO", "not checked")
CONTROL_CAUGHT = ("yes", "NO", "could not run")
# The refusals of the procedure for its input, with the text it raises (RAISERROR, severity 11, error 50000), before any variant runs. The failure
# of the original (its shape cannot be worked out, error 50000 too, with the error of SQL Server in the text) is not one of them.
HARNESS_REFUSALS = (
    "Don't call me inside a transaction. A variant that errors rolls the transaction back, and my work tables with it. Commit or roll back first.",
    "Create #variants first: variant_id integer, variant_name nvarchar(100), variant_sql nvarchar(max). The lowest variant_id is the original.",
    "#variants needs the columns variant_id integer, variant_name nvarchar(100), and variant_sql nvarchar(max).",
    "@runs has to be between 1 and 20.",
    "Every row in #variants needs a variant_id, and at least one is NULL.",
    "Every variant_id in #variants has to be an integer, and at least one is not, or is too big for one.",
    "variant_id has to be different in every row of #variants. The lowest one is the original, and two rows with it would both run as the original.",
    "#variants is empty, or the original has no SQL in it.",
    "The original returns no columns. Pass the columns in @result_columns instead.",
    "Couldn't build the capture tables from the result columns. Check @result_columns: it has to be a column list for a table definition, "
    "e.g. N'user_id integer NULL, display_name nvarchar(40) NULL'.",
    "Couldn't build the capture tables: the original's rows are too wide, or have too many columns, for a table. A table holds up to 1,023 of the "
    "original's columns, and about 8,060 bytes in a row. Return fewer or narrower columns.",
)
# The refusals that have the name of a column in their text (RAISERROR with %s), matched whole.
HARNESS_REFUSAL_PATTERNS = (
    re.compile(r"Column .+ in @result_columns is NOT NULL\. Every column has to allow NULL, because the check on the comparison sets a value to NULL\."),
    re.compile(r"Column .+ in @result_columns is (?i:text|ntext|image|rowversion), which can't be captured and compared\. "
               r"Use (?:varchar\(max\)|nvarchar\(max\)|varbinary\(max\)|binary\(8\)) for it instead\."),
)
# sqlcmd's own line when the login did not finish in -l seconds: the run never logged in, so nothing ran. Only the whole line counts, as
# for QUERY_TIMEOUT. A network error alone is not this line: with -l 5 a client that is still running at the step's limit got past the
# login, and a network error can come after the variants started (#104 finding 1).
LOGIN_TIMEOUT = re.compile(r"(?im)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?login timeout expired\.?[ \t\r]*$")
# The line that sqlcmd -b prints for a batch that the server failed: `Msg <number>, Level <11 to 25>, State ...`. A warning, a PRINT or a
# message of level 10 or less is not it.
SERVER_ERROR = re.compile(r"(?m)^[ \t]*Msg \d+, Level (?:1[1-9]|2[0-5])\b")
# sqlcmd -t ran out. The sqlcmd of the ODBC tools then exits 0 and prints "Timeout expired" on stderr, with or without rows.
# Only the whole line counts, with the "Sqlcmd: Error: <driver> :" lead that some builds print and an optional "Query". With -r1
# sqlcmd also writes PRINT text and low severity messages to stderr, and a full run that ends with "the cache timeout expired at
# noon" there is not a stop at the -t limit. A "Login timeout expired" line is not this line either: it is LOGIN_TIMEOUT.
QUERY_TIMEOUT = re.compile(r"(?im)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?(?:query )?timeout expired\.?[ \t\r]*$")
# sqlcmd's own refusal of the login: it starts a line, with or without the "Sqlcmd: Error: <driver> :" lead, and the line after `Msg 18456` does too.
# The same words inside another line (a PRINT line of a variant, which -r1 sends to stderr) are not it. On Windows a kill from outside exits with
# 1, so the exit code does not tell the two apart there (#137, field-2 finding 1). The Go sqlcmd (v1.9.0) prints `mssql: login error: <the server's text>`,
# and it prints it on STDOUT, twice, with exit 1 (#167): the optional lead takes that line, and refusal_only reads it on stdout.
LOGIN_REFUSED = re.compile(r"(?im)^[ \t]*(?:sqlcmd: error: (?:[^\r\n]*?: )?)?(?:mssql: )?(?:login error: )?(?:login failed for user|cannot open database)")
# A character that a file name cannot hold on every system. NUL ends a name in the system call, and a lone surrogate (U+D800 to U+DFFF, which
# includes U+DC80 to U+DCFF, the range Python reads as the raw bytes 0x80 to 0xFF on Linux) cannot be encoded as UTF-8. A valid pair of
# surrogates is one character above U+FFFF once the JSON is read, so it never matches (#158).
LONE_SURROGATE = re.compile("[\ud800-\udfff]")
HARNESS_SHA256 = re.compile(r"[0-9A-Fa-f]{64}")
# What fn_my_permissions gives the login on a fresh lab copy, after install.sql. Anything else is refused.
ALLOWED_SERVER_PERMISSIONS = ("CONNECT SQL", "VIEW ANY DATABASE")
# VIEW DEFINITION on the copy is metadata only: install.sql grants it so that the compare with the snapshot of the catalog sees every kind of object (#391).
# From SQL Server 2022 fn_my_permissions also lists VIEW SECURITY DEFINITION and VIEW PERFORMANCE DEFINITION, which VIEW DEFINITION implies and which are metadata only too.
ALLOWED_DATABASE_PERMISSIONS = ("CONNECT", "SELECT", "VIEW DEFINITION", "VIEW SECURITY DEFINITION", "VIEW PERFORMANCE DEFINITION",
                                "VIEW ANY COLUMN ENCRYPTION KEY DEFINITION", "VIEW ANY COLUMN MASTER KEY DEFINITION")
# The rights that let a login change something, or give the login a way to.
CHANGING_RIGHTS = ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "TAKE OWNERSHIP")
INSTANCE_SETTINGS = ("xp_cmdshell", "Ole Automation Procedures", "clr enabled", "Ad Hoc Distributed Queries")
# Limits on what an action may ask for. An action with 500 variants of 200000 characters each reached sqlcmd as a 400 MB batch.
MAX_RUNS = 20
MAX_VARIANTS = 20
MAX_VARIANT_CHARS = 100000
MAX_RESULT_COLUMNS_CHARS = 4000  # the column list goes into the batch as hex: no cap made a 50 million character list a 200 MB batch (#63 N3)
# error_message is text from the copy (a conversion error prints the value), and it goes into the output, the claim file
# and the next model step, so it is cut.
ERROR_MESSAGE_LIMIT = 300
# timeout_seconds is the limit on the one call to sqlcmd, and the step kills the client when it runs out. It is split in three:
# sqlcmd -l gives the login LOGIN_TIMEOUT_SECONDS, sqlcmd -t cancels the batch on the server, and the CANCEL_MARGIN_SECONDS that
# are left are the margin in which sqlcmd cancels before the step kills the client, because a killed client does not always
# stop the query on the server. sqlcmd takes -t from 1 to 65534, so timeout_seconds runs from 11 to 65544.
LOGIN_TIMEOUT_SECONDS = 5
CANCEL_MARGIN_SECONDS = 5
MIN_TIMEOUT_SECONDS = LOGIN_TIMEOUT_SECONDS + CANCEL_MARGIN_SECONDS + 1
MAX_TIMEOUT_SECONDS = LOGIN_TIMEOUT_SECONDS + CANCEL_MARGIN_SECONDS + 65534
# Said at the end of every error whose claim stays. The stored result is what a second call with the same run_key gets back, and
# an engine reads the reason, not the README.
RETRY_NOTE = "The claim stays, so a retry needs a new run_key and a new approval."


def tsql_list(names):
    return ", ".join(f"N'{name}'" for name in names)


def rights_test(securable, name, with_execute):
    """A T-SQL test that is true when the login has a right that changes something on the securable."""
    rights = (("EXECUTE",) if with_execute else ()) + CHANGING_RIGHTS
    return "\n        OR ".join(f"HAS_PERMS_BY_NAME({name}, N'{securable}', N'{right}') = 1" for right in rights)


def names_of(source, where):
    """The names of what the allow list refuses, as one text. NULL when there is none."""
    return (f"STUFF\n    (\n        (\n            SELECT\n                N', ' + p.permission_name\n            FROM {source} AS p\n"
            f"            WHERE {where}\n            ORDER BY\n                p.permission_name\n            FOR XML PATH(N''), TYPE\n"
            f"        ).value(N'.[1]', N'nvarchar(max)'),\n        1,\n        2,\n        N''\n    )")


# The objects that carry a right that changes something for the login, found once and kept in a temp table, so that the count and the
# names of the check row read one answer. A column grant is lower than the object, so HAS_PERMS_BY_NAME on the whole object does not
# see it, and neither does fn_my_permissions at database scope. UPDATE is the one changing right that a column can hold, so an object
# with it on any column counts, once (#42, field-2 A). Each object costs up to 7 calls to HAS_PERMS_BY_NAME and a copy can hold tens
# of thousands of objects, so the count and the names no longer ask twice (#42, field-2 C).
OBJECT_MATCHES = f"""SELECT
    n.full_name
INTO #fix_test_objects
FROM sys.objects AS o
CROSS APPLY
(
    SELECT
        full_name = QUOTENAME(SCHEMA_NAME(o.schema_id)) + N'.' + QUOTENAME(o.name)
) AS n
WHERE o.is_ms_shipped = 0
AND   o.parent_object_id = 0
AND
(
    {rights_test("OBJECT", "n.full_name", True)}
    OR EXISTS
       (
           SELECT
               1/0
           FROM sys.columns AS c
           WHERE c.object_id = o.object_id
           AND   HAS_PERMS_BY_NAME(n.full_name, N'OBJECT', N'UPDATE', c.name, N'COLUMN') = 1
       )
);

"""

# The SELECT of the catalog of the copy (#391). install.sql writes the snapshot with exactly this text (it is the derived table of its INSERT), and the
# step reads the copy now with it, as fix_test, so the two sides of the compare are one definition. An offline case fails when install.sql holds
# another text. The text is ASCII and holds no sqlcmd variable, since the batch is sent with sqlcmd -x.
CATALOG_SELECT = """        SELECT
            kind = 'object',
            schema_name = SCHEMA_NAME(o.schema_id),
            object_name = o.name,
            object_type = o.type,
            object_id = o.object_id,
            create_date = o.create_date,
            value = CONVERT(nvarchar(max), NULL)
        FROM sys.objects AS o
        WHERE o.is_ms_shipped = 0

        UNION ALL

        SELECT
            'columns',
            SCHEMA_NAME(o.schema_id),
            o.name,
            o.type,
            o.object_id,
            o.create_date,
            STUFF
            (
                (
                    SELECT
                        N',' +
                        CONVERT
                        (
                            nvarchar(max),
                            CONCAT
                            (
                                c.column_id, N':', c.name, N':', c.user_type_id, N':', c.max_length, N':', c.precision, N':', c.scale, N':',
                                c.is_nullable, N':', c.is_computed, N':', c.is_identity, N':', c.collation_name, N':',
                                CONVERT(varchar(64), HASHBYTES('SHA2_256', cc.definition), 2)
                            )
                        )
                    FROM sys.columns AS c
                    LEFT JOIN sys.computed_columns AS cc
                      ON  cc.object_id = c.object_id
                      AND cc.column_id = c.column_id
                    WHERE c.object_id = o.object_id
                    ORDER BY
                        c.column_id
                    FOR XML PATH(N''), TYPE
                ).value(N'./text()[1]', N'nvarchar(max)'),
                1,
                1,
                N''
            )
        FROM sys.objects AS o
        WHERE o.is_ms_shipped = 0
        AND   o.type IN ('U', 'V')

        UNION ALL

        SELECT
            'module',
            SCHEMA_NAME(o.schema_id),
            o.name,
            o.type,
            o.object_id,
            o.create_date,
            CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2)
        FROM sys.sql_modules AS m
        JOIN sys.objects AS o
          ON o.object_id = m.object_id
        WHERE o.is_ms_shipped = 0

        UNION ALL

        SELECT
            'row_count',
            SCHEMA_NAME(o.schema_id),
            o.name,
            o.type,
            o.object_id,
            o.create_date,
            CONCAT
            (
                CONVERT(nvarchar(30), SUM(p.rows)),
                N':' +
                STUFF
                (
                    (
                        SELECT
                            N',' +
                            CASE
                                WHEN o.type = 'U'
                                THEN CONVERT(nvarchar(max), pt.hobt_id)
                            END
                        FROM sys.partitions AS pt
                        WHERE pt.object_id = o.object_id
                        AND   pt.index_id IN (0, 1)
                        ORDER BY
                            pt.partition_number
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    1,
                    N''
                )
            )
        FROM sys.objects AS o
        JOIN sys.partitions AS p
          ON  p.object_id = o.object_id
          AND p.index_id IN (0, 1)
        WHERE o.is_ms_shipped = 0
        AND   o.type IN ('U', 'V')
        GROUP BY
            o.schema_id,
            o.name,
            o.type,
            o.object_id,
            o.create_date

        UNION ALL

        SELECT
            'schema',
            sc.name,
            N'',
            N'SCHEMA',
            NULL,
            NULL,
            USER_NAME(sc.principal_id)
        FROM sys.schemas AS sc
        WHERE sc.schema_id < 16384
        AND   sc.name NOT IN (N'sys', N'INFORMATION_SCHEMA', N'guest')

        UNION ALL

        SELECT
            'type',
            SCHEMA_NAME(t.schema_id),
            t.name,
            N'TYPE',
            NULL,
            NULL,
            CONCAT(t.user_type_id, N':', t.system_type_id, N':', t.max_length, N':', t.precision, N':', t.scale, N':', t.is_nullable, N':', t.is_table_type)
        FROM sys.types AS t
        WHERE t.is_user_defined = 1

        UNION ALL

        SELECT
            'xml_schema_collection',
            SCHEMA_NAME(x.schema_id),
            x.name,
            N'XML SCHEMA COLLECTION',
            NULL,
            x.create_date,
            CONVERT(nvarchar(20), x.xml_collection_id)
        FROM sys.xml_schema_collections AS x
        WHERE x.schema_id <> SCHEMA_ID(N'sys')

        UNION ALL

        SELECT
            'partition_function',
            N'',
            pf.name,
            N'PARTITION FUNCTION',
            NULL,
            pf.create_date,
            CONCAT
            (
                pf.function_id, N':', pf.fanout, N':', pf.boundary_value_on_right, N':',
                STUFF
                (
                    (
                        SELECT
                            N',' + CONVERT(nvarchar(max), CONVERT(nvarchar(4000), r.value))
                        FROM sys.partition_range_values AS r
                        WHERE r.function_id = pf.function_id
                        ORDER BY
                            r.boundary_id
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    1,
                    N''
                )
            )
        FROM sys.partition_functions AS pf

        UNION ALL

        SELECT
            'partition_scheme',
            N'',
            ps.name,
            N'PARTITION SCHEME',
            NULL,
            NULL,
            CONCAT(ps.data_space_id, N':', ps.function_id)
        FROM sys.partition_schemes AS ps

        UNION ALL

        SELECT
            'sequence',
            SCHEMA_NAME(q.schema_id),
            q.name,
            q.type,
            q.object_id,
            q.create_date,
            CONCAT
            (
                CONVERT(nvarchar(100), q.start_value), N':', CONVERT(nvarchar(100), q.increment), N':', CONVERT(nvarchar(100), q.minimum_value), N':',
                CONVERT(nvarchar(100), q.maximum_value), N':', q.is_cycling, N':', q.user_type_id
            )
        FROM sys.sequences AS q

        UNION ALL

        SELECT
            'synonym',
            SCHEMA_NAME(sy.schema_id),
            sy.name,
            sy.type,
            sy.object_id,
            sy.create_date,
            sy.base_object_name
        FROM sys.synonyms AS sy

        UNION ALL

        SELECT
            'extended_property',
            ISNULL(CASE e.class WHEN 1 THEN OBJECT_SCHEMA_NAME(e.major_id) WHEN 3 THEN SCHEMA_NAME(e.major_id) END, N''),
            CASE e.class
                WHEN 0 THEN N''
                WHEN 1 THEN ISNULL(OBJECT_NAME(e.major_id), N'') + CASE WHEN e.minor_id > 0 THEN N'.' + ISNULL(COL_NAME(e.major_id, e.minor_id), N'') ELSE N'' END
                WHEN 3 THEN N''
                ELSE CONCAT(e.major_id, N':', e.minor_id)
            END,
            e.class_desc,
            CASE e.class WHEN 1 THEN e.major_id END,
            NULL,
            CONCAT(e.name, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(4000), e.value)), 2))
        FROM sys.extended_properties AS e

        UNION ALL

        SELECT
            'database_ddl_trigger',
            N'',
            tr.name,
            tr.type,
            tr.object_id,
            tr.create_date,
            CONCAT(tr.is_disabled, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(max), m.definition)), 2))
        FROM sys.triggers AS tr
        LEFT JOIN sys.sql_modules AS m
          ON m.object_id = tr.object_id
        WHERE tr.parent_class = 0"""

CATALOG_COLUMNS = ("kind", "schema_name", "object_name", "object_type", "object_id", "create_date", "value")
CATALOG_TEXT_COLUMN = {"kind": "varchar(30)", "schema_name": "nvarchar(128)", "object_name": "nvarchar(128)", "object_type": "nvarchar(60)", "value": "nvarchar(max)"}
CATALOG_LISTED = 5  # the items that the reason of a changed catalog names; the count of the rest follows


def catalog_compare(tag):
    """T-SQL that reads the catalog of the copy now and the snapshot of it, and leaves the differences in #fix_test_diff<tag> (one `item` text each).
    The snapshot is the rows of master.dbo.fix_test_copy_catalog for DB_NAME() and the create_date of this database. A compare is made again
    from both sides with a tag of its own, so the compare after the variants reads nothing that the one before it left. The columns are
    compared in a binary collation, so the collation of master or of the copy cannot hide a change of case or of a name.
    It compares the kinds of the snapshot (object, columns, module, row_count, schema, type, xml_schema_collection, partition_function, partition_scheme,
    sequence, synonym, extended_property, database_ddl_trigger) and no others.
    What index work moves is not a difference: indexes and statistics are not in the snapshot, and two kinds of row move with them. An `object`
    row of type PK or UQ whose parent is a table of the snapshot is a key constraint, which is an index. A `row_count` row of a view that is in the
    snapshot, and is the same view now, appears when an index on the view gives it partitions. Nothing else is left out."""
    now, then, diff = f"#fix_test_now{tag}", f"#fix_test_then{tag}", f"#fix_test_diff{tag}"
    columns = ",\n    ".join(f"{name} {CATALOG_TEXT_COLUMN[name]} COLLATE Latin1_General_100_BIN2 {'NOT NULL' if name != 'value' else 'NULL'}" if name in CATALOG_TEXT_COLUMN
                              else f"{name} {'integer' if name == 'object_id' else 'datetime'} NULL" for name in CATALOG_COLUMNS)
    listed = ", ".join(CATALOG_COLUMNS)
    plain = ", ".join(f"s.{name}" for name in CATALOG_COLUMNS)
    same_view = lambda table, row: (f"EXISTS\n            (\n                SELECT\n                    1/0\n                FROM {table} AS v\n"
                                    f"                WHERE v.kind = N'object'\n                AND   v.object_type = N'V'\n"
                                    f"                AND   v.object_id = {row}.object_id\n                AND   v.create_date = {row}.create_date\n            )")
    view_rows = (f"{{row}}.kind = N'row_count'\n        AND   {{row}}.object_type = N'V'\n        AND   {same_view(then, '{row}')}\n"
                 f"        AND   {same_view(now, '{row}')}")
    exempt_added = ("NOT\n    (\n        x.kind = N'object'\n        AND   x.object_type IN (N'PK', N'UQ')\n        AND   EXISTS\n            (\n"
                    "                SELECT\n                    1/0\n                FROM sys.objects AS o\n"
                    f"                JOIN {then} AS t\n                  ON  t.kind = N'object'\n                  AND t.object_type = N'U'\n"
                    "                  AND t.object_id = o.parent_object_id\n                WHERE o.object_id = x.object_id\n            )\n    )")
    return f"""CREATE TABLE {now}
(
    {columns}
);

CREATE TABLE {then}
(
    {columns}
);

INSERT {now} ({listed})
SELECT
    {plain}
FROM
(
{CATALOG_SELECT}
) AS s;

INSERT {then} ({listed})
SELECT
    {", ".join(f"c.{name}" for name in CATALOG_COLUMNS)}
FROM master.dbo.fix_test_copy_catalog AS c
WHERE c.copy_name = DB_NAME()
AND   c.copy_create_date =
      (
          SELECT
              d.create_date
          FROM sys.databases AS d
          WHERE d.database_id = DB_ID()
      );

SELECT
    item = CONVERT(nvarchar(400), CONCAT(d.kind, N' ', d.schema_name, CASE WHEN d.schema_name <> N'' AND d.object_name <> N'' THEN N'.' ELSE N'' END, d.object_name, N' ', d.change))
INTO {diff}
FROM
(
    SELECT
        x.kind,
        x.schema_name,
        x.object_name,
        change = CASE
                     WHEN EXISTS
                          (
                              SELECT
                                  1/0
                              FROM {then} AS t
                              WHERE t.kind = x.kind
                              AND   t.schema_name = x.schema_name
                              AND   t.object_name = x.object_name
                              AND   t.object_type = x.object_type
                          )
                     THEN N'changed'
                     ELSE N'added'
                 END
    FROM
    (
        SELECT {listed} FROM {now}
        EXCEPT
        SELECT {listed} FROM {then}
    ) AS x
    WHERE {exempt_added}
    AND   NOT
          (
              {view_rows.format(row="x").replace(chr(10), chr(10) + "      ")}
          )

    UNION ALL

    SELECT
        g.kind,
        g.schema_name,
        g.object_name,
        N'gone'
    FROM
    (
        SELECT {listed} FROM {then}
        EXCEPT
        SELECT {listed} FROM {now}
    ) AS g
    WHERE NOT EXISTS
          (
              SELECT
                  1/0
              FROM {now} AS n
              WHERE n.kind = g.kind
              AND   n.schema_name = g.schema_name
              AND   n.object_name = g.object_name
              AND   n.object_type = g.object_type
          )
    AND   NOT
          (
              {view_rows.format(row="g").replace(chr(10), chr(10) + "      ")}
          )
) AS d;

"""


def catalog_count_sql(tag):
    return f"(SELECT COUNT_BIG(*) FROM #fix_test_diff{tag})"


def catalog_names_sql(tag):
    """The first CATALOG_LISTED items of the differences, in the order of their text, as one text. NULL when there is none."""
    return (f"STUFF\n    (\n        (\n            SELECT TOP ({CATALOG_LISTED})\n                N', ' + d.item\n            FROM #fix_test_diff{tag} AS d\n"
            "            ORDER BY\n                d.item\n            FOR XML PATH(N''), TYPE\n        ).value(N'.[1]', N'nvarchar(max)'),\n        1,\n        2,\n        N''\n    )")


def catalog_difference_text(count, names):
    """The differences between the catalog of the copy and its snapshot as one text, for the reason of the check and of the compare after the
    variants: the count, the items that were listed, and the count of the rest."""
    try:
        rest = int(count) - CATALOG_LISTED
    except ValueError:
        rest = 0
    more = f" and {rest} more" if rest > 0 else ""
    return f"{count} {'item' if count == '1' else 'items'}: {names}{more}"


# The checks, in the order of the columns of the one row that the run batch returns first. Each is (column, T-SQL, wanted).
# A wanted value is the text of the 0 or 1 that passes. None is a value that is only read, for the reason of another check.
# {database_hex}, {source_hex} and {sha_hex} are the hex of the configured copy, the source instance and the harness hash.
CHECKS = (
    ("database_name", "DB_NAME()", None),
    ("server_name", "CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName'))", None),
    ("database_is_copy", "CASE WHEN DB_NAME() COLLATE Latin1_General_100_BIN2 = CONVERT(nvarchar(128), 0x{database_hex}) THEN 1 ELSE 0 END", "1"),
    ("marker_present", """CASE
        WHEN EXISTS
             (
                 SELECT
                     1/0
                 FROM sys.extended_properties AS ep
                 WHERE ep.class = 0
                 AND   ep.name = N'agent_workflows_copy'
             )
        THEN 1
        ELSE 0
    END""", "1"),
    ("marker_matches", """CASE
        WHEN EXISTS
             (
                 SELECT
                     1/0
                 FROM sys.extended_properties AS ep
                 WHERE ep.class = 0
                 AND   ep.name = N'agent_workflows_copy'
                 AND   CONVERT(nvarchar(4000), ep.value) COLLATE Latin1_General_100_BIN2 =
                           CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + DB_NAME()
             )
        THEN 1
        ELSE 0
    END""", "1"),
    ("is_source_instance", "CASE WHEN CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) = CONVERT(nvarchar(128), 0x{source_hex}) THEN 1 ELSE 0 END", "0"),
    ("is_sysadmin", "IS_SRVROLEMEMBER(N'sysadmin')", "0"),
    ("is_db_owner", "IS_MEMBER(N'db_owner')", "0"),
    ("is_db_datawriter", "IS_MEMBER(N'db_datawriter')", "0"),
    ("is_db_ddladmin", "IS_MEMBER(N'db_ddladmin')", "0"),
    ("server_permissions_extra", f"""
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.fn_my_permissions(NULL, N'SERVER') AS p
        WHERE p.permission_name NOT IN ({tsql_list(ALLOWED_SERVER_PERMISSIONS)})
    )""", "0"),
    ("server_permissions_extra_names", names_of("sys.fn_my_permissions(NULL, N'SERVER')", f"p.permission_name NOT IN ({tsql_list(ALLOWED_SERVER_PERMISSIONS)})"), None),
    ("database_permissions_extra", f"""
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.fn_my_permissions(NULL, N'DATABASE') AS p
        WHERE p.permission_name NOT IN ({tsql_list(ALLOWED_DATABASE_PERMISSIONS)})
    )""", "0"),
    ("database_permissions_extra_names", names_of("sys.fn_my_permissions(NULL, N'DATABASE')", f"p.permission_name NOT IN ({tsql_list(ALLOWED_DATABASE_PERMISSIONS)})"), None),
    ("objects_with_changing_rights", """
    (
        SELECT
            COUNT_BIG(*)
        FROM #fix_test_objects AS m
    )""", "0"),
    ("objects_with_changing_rights_names", """
    STUFF
    (
        (
            SELECT TOP (5)
                N', ' + m.full_name
            FROM #fix_test_objects AS m
            ORDER BY
                m.full_name
            FOR XML PATH(N''), TYPE
        ).value(N'.[1]', N'nvarchar(max)'),
        1,
        2,
        N''
    )""", None),
    ("schemas_with_changing_rights", f"""
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.schemas AS s
        WHERE s.schema_id < 16384 /* the schemas of the fixed database roles are 16384 and up, and a member of the role owns its schema */
        AND
        (
            HAS_PERMS_BY_NAME(QUOTENAME(s.name), N'SCHEMA', N'EXECUTE') = 1
            OR {rights_test("SCHEMA", "QUOTENAME(s.name)", False)}
        )
    )""", "0"),
    ("impersonable_principals", """
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.database_principals AS dp
        WHERE dp.principal_id <> USER_ID()
        AND   HAS_PERMS_BY_NAME(QUOTENAME(dp.name), N'USER', N'IMPERSONATE') = 1
    )
    +
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.server_principals AS sp
        WHERE sp.principal_id <> SUSER_ID()
        AND   HAS_PERMS_BY_NAME(QUOTENAME(sp.name), N'LOGIN', N'IMPERSONATE') = 1
    )""", "0"),
    ("other_databases", """
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.databases AS d
        WHERE d.database_id <> DB_ID()
        AND   d.name NOT IN (N'master', N'tempdb', N'msdb')
        AND   HAS_DBACCESS(d.name) = 1
        AND   NOT ({exempt})
    )""", "0"),
    ("linked_servers", """
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.servers AS s
        WHERE s.server_id > 0
    )""", "0"),
    ("instance_settings_on", f"""
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.configurations AS c
        WHERE c.name IN ({tsql_list(INSTANCE_SETTINGS)})
        AND   c.value_in_use = 1
    )""", "0"),
    ("instance_settings_on_names", f"""
    STUFF
    (
        (
            SELECT
                N', ' + c.name
            FROM sys.configurations AS c
            WHERE c.name IN ({tsql_list(INSTANCE_SETTINGS)})
            AND   c.value_in_use = 1
            ORDER BY
                c.name
            FOR XML PATH(N''), TYPE
        ).value(N'.[1]', N'nvarchar(max)'),
        1,
        2,
        N''
    )""", None),
    ("is_trustworthy", """
    (
        SELECT
            CONVERT(integer, d.is_trustworthy_on)
        FROM sys.databases AS d
        WHERE d.database_id = DB_ID()
    )""", "0"),
    ("is_db_chaining", """
    (
        SELECT
            CONVERT(integer, d.is_db_chaining_on)
        FROM sys.databases AS d
        WHERE d.database_id = DB_ID()
    )""", "0"),
    # The procedure is in master and the checks read it with three-part names. OBJECT_DEFINITION from the copy is NULL for it, so the hash
    # comes from master.sys.sql_modules, which the login reads with VIEW DEFINITION.
    ("harness_exists", f"CASE WHEN OBJECT_ID(N'{HARNESS}', N'P') IS NULL THEN 0 ELSE 1 END", "1"),
    ("harness_executable", f"HAS_PERMS_BY_NAME(N'{HARNESS}', N'OBJECT', N'EXECUTE')", "1"),
    ("harness_definition_visible", f"HAS_PERMS_BY_NAME(N'{HARNESS}', N'OBJECT', N'VIEW DEFINITION')", "1"),
    ("harness_sha256", f"""
    (
        SELECT
            CONVERT(varchar(64), HASHBYTES('SHA2_256', sm.definition), 2)
        FROM master.sys.sql_modules AS sm
        WHERE sm.object_id = OBJECT_ID(N'{HARNESS}')
    )""", None),
    ("harness_unchanged", f"""
    CASE
        WHEN EXISTS
             (
                 SELECT
                     1/0
                 FROM master.sys.sql_modules AS sm
                 WHERE sm.object_id = OBJECT_ID(N'{HARNESS}')
                 AND   HASHBYTES('SHA2_256', sm.definition) = 0x{{sha_hex}}
             )
        THEN 1
        ELSE 0
    END""", "1"),
    ("harness_executes_as", f"""
    (
        SELECT
            COUNT_BIG(*)
        FROM master.sys.sql_modules AS sm
        WHERE sm.object_id = OBJECT_ID(N'{HARNESS}')
        AND   sm.execute_as_principal_id IS NOT NULL
    )""", "0"),
    ("harness_signatures", f"""
    (
        SELECT
            COUNT_BIG(*)
        FROM master.sys.crypt_properties AS cp
        WHERE cp.class = 1
        AND   cp.major_id = OBJECT_ID(N'{HARNESS}')
    )""", "0"),
    # A local object of the name of the call (a procedure, a renamed procedure or a synonym that the agents' principal made, db_ddladmin allows
    # each) is found in the copy before the procedure of master. OBJECT_ID sees each of them, since fix_test holds VIEW DEFINITION on the copy, and
    # the 229 that the call gets is read as the same reason (when the object was not seen before anything ran). The guarantee is the
    # database-level DENY EXECUTE of the next check, which no grant overrides.
    ("local_object_absent", f"CASE WHEN OBJECT_ID(N'{HARNESS_CALL}') IS NULL THEN 1 ELSE 0 END", "1"),
    # fix_test's own row in sys.database_permissions: a login sees its own rows, and the effective right alone (0 with or without the
    # DENY) does not show the DENY.
    ("deny_execute_in_copy", """CASE
        WHEN EXISTS
             (
                 SELECT
                     1/0
                 FROM sys.database_permissions AS dp
                 WHERE dp.class = 0
                 AND   dp.permission_name = N'EXECUTE'
                 AND   dp.state = 'D'
                 AND   dp.grantee_principal_id = DATABASE_PRINCIPAL_ID()
             )
        THEN 1
        ELSE 0
    END""", "1"),
    # The login has a user in master for the call. What it may change there: ALTER, CONTROL and TAKE OWNERSHIP on the procedure, and ALTER,
    # INSERT, UPDATE, DELETE and CONTROL on master. A right that cannot be read counts as held.
    ("master_changing_rights", f"""
    (
        SELECT
            SUM(r.held)
        FROM
        (
            VALUES
                (ISNULL(HAS_PERMS_BY_NAME(N'{HARNESS}', N'OBJECT', N'ALTER'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'{HARNESS}', N'OBJECT', N'CONTROL'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'{HARNESS}', N'OBJECT', N'TAKE OWNERSHIP'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'ALTER'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'INSERT'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'UPDATE'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'DELETE'), 1)),
                (ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'CONTROL'), 1))
        ) AS r (held)
    )""", "0"),
    # The agents' user holds db_ddladmin, so it can make a synonym with a temp table as its base object (CREATE SYNONYM dbo.x FOR tempdb.dbo.#cqv_original_results
    # stores [#cqv_original_results], and a name that a variant reads finds the temp table of the session, which is the session of the harness). Neither
    # text check of a variant sees it, as the name that a variant holds is an ordinary two-part name. PARSENAME gives the last part, whatever the part count,
    # and a # in front is a temp table, also a global one. A synonym that fix_test cannot see is the next check's.
    ("no_temp_synonym", """CASE
        WHEN EXISTS
             (
                 SELECT
                     1/0
                 FROM sys.synonyms AS s
                 WHERE PARSENAME(s.base_object_name, 1) LIKE N'#%'
             )
        THEN 0
        ELSE 1
    END""", "1"),
    # A DENY VIEW DEFINITION on a schema that the agents' user owns (or on an object of it) to fix_test, to public or to a role of fix_test hides what is in it
    # from sys.synonyms and OBJECT_ID, while a read of it still works, and a DENY that is made after install.sql ran does the same. fix_test sees the DENY rows
    # of its own, of public and of the roles it is in (a fixed role takes no DENY: error 4617), so any such row other than the database-level DENY EXECUTE that
    # install.sql makes is a refusal. A DENY row to a principal that fix_test cannot name counts as present: it could be a role that fix_test is in.
    ("no_other_deny", """CASE
        WHEN EXISTS
             (
                 SELECT
                     1/0
                 FROM sys.database_permissions AS dp
                 WHERE dp.state = 'D'
                 AND   NOT
                       (
                           dp.class = 0
                           AND dp.permission_name = N'EXECUTE'
                           AND dp.grantee_principal_id = DATABASE_PRINCIPAL_ID()
                       )
                 AND   (
                           dp.grantee_principal_id = DATABASE_PRINCIPAL_ID()
                           OR dp.grantee_principal_id = DATABASE_PRINCIPAL_ID(N'public')
                           OR USER_NAME(dp.grantee_principal_id) IS NULL
                           OR IS_MEMBER(USER_NAME(dp.grantee_principal_id)) = 1
                       )
             )
        THEN 0
        ELSE 1
    END""", "1"),
    # The catalog of the copy against its snapshot (#391). The compare is made before the check row (build_checks), into temp tables of the
    # session, so the count and the names read one answer. No row of the snapshot for this database name and create_date means that the copy
    # has no snapshot or was made again since, and the differences are then not asked.
    ("catalog_snapshot_present", "CASE WHEN EXISTS (SELECT 1/0 FROM #fix_test_then) THEN 1 ELSE 0 END", "1"),
    ("catalog_differences", catalog_count_sql(""), "0"),
    ("catalog_differences_names", catalog_names_sql(""), None),
)
CHECK_COLUMNS = tuple(name for name, _, _ in CHECKS)


def fail(status, reasons, **more):
    return dict({"status": status, "continue": False, "already_done": False, "reasons": reasons}, **more)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def hex_of(text):
    """The UTF-16LE bytes of text as a T-SQL hex literal body: CONVERT(nvarchar(max), 0x<this>) is text again."""
    return text.encode("utf-16-le").hex()


# The settings that the step reads with a leading ~ as the home folder, in the order that check_settings reports them.
HOME_SETTINGS = ("result_dir", "approver_public_key", "password_file")
# The settings whose path must be absolute once ~ is read. A relative path is another file for each working directory: for the
# approver's key that means that whoever can write to the working directory of the step can approve their own action (#97, field-2 4).
ABSOLUTE_SETTINGS = HOME_SETTINGS


def names_another_home(path):
    """True for a ~ that is not alone and not followed by a slash or a backslash: ~root/x reads as the home folder of the account
    root with os.path.expanduser, and the step takes only the home folder of the account it runs as (#97)."""
    return path.startswith("~") and len(path) > 1 and path[1] not in "/\\"


def reads_an_empty_home(path):
    """A leading ~ that reads an empty home (HOME or USERPROFILE set to an empty text) makes the path start at the root of the drive,
    so a result folder, a key or a password file would be read from the root with no sign of it in the settings file (#111)."""
    return path.startswith("~") and os.path.expanduser("~").rstrip("/\\") == ""


def home_path(path):
    """A leading ~ alone or before a slash is the home folder. Every setting in HOME_SETTINGS is read through this, so that none of
    them reads ~name as another account's home. check_settings refuses such a path before any of them is read, and read here
    it stays as written, so it names no file that exists."""
    return path if names_another_home(path) else os.path.expanduser(path)


def result_folder(settings):
    """The result folder of the settings file, with a leading ~ read as the home folder. The test for an absolute path and the step read it
    the same way, so a result_dir of ~/results is the folder in the home and never a folder named ~ in the working directory (#63 K3)."""
    return home_path(settings["result_dir"])


def is_absolute_folder(path):
    """A relative result folder is a different folder for each working directory, and so a different claim for the same approval."""
    return os.path.isabs(home_path(path))


def unusable_character_reason(text):
    """The reason for a text that holds a NUL or a lone surrogate, or None. The NUL reason comes first when both are there."""
    if "\x00" in text:
        return "the settings file's result_dir holds a NUL character"
    if LONE_SURROGATE.search(text):
        return "the settings file's result_dir holds a lone surrogate character"
    return None


NO_CONTROL_DATABASE = ("the settings file has no control_database, so nothing is counted as matching: run install.sql with control_db set to the name of the twin "
                       "of the copy (retake_snapshot as before), and set control_database in the settings file to that name. The twin is what shows that a variant "
                       "reads the data and does not compute the original's rows")


def valid_control_database(name, copy):
    """The twin's name is text of 1 to 128 characters that SQL Server can hold, and it is not the copy (the step compares the names as the server does, in any case)."""
    try:
        hex_of(name)
    except UnicodeEncodeError:
        return False
    return 1 <= len(name) <= 128 and name.casefold() != copy.casefold() if isinstance(copy, str) else 1 <= len(name) <= 128


def check_settings(settings):
    """Reasons the settings file cannot be used. Exact and in a fixed order. The file is the one place that names the
    program, the server, the login, the password file, the copy, the approver's key and the result folder."""
    reasons = []
    for field in SETTINGS_TEXT_KEYS:
        if not isinstance(settings.get(field), str) or not settings[field].strip():
            reasons.append(f"the settings file has no {field}")
    for field in HOME_SETTINGS:
        value = settings.get(field)
        if field == "result_dir" and isinstance(value, str) and unusable_character_reason(value):
            # Refused before any claim, and before the other tests of the path, which would give a second reason for the same value (#158).
            # The reason does not carry the character, so it prints as it is. Without it the step gave error with UnicodeEncodeError or
            # ValueError before the claim, or for U+DC80 to U+DCFF ran the variants and then could not store the result.
            reasons.append(unusable_character_reason(value))
        elif isinstance(value, str) and names_another_home(value):
            reasons.append(f"the settings file's {field} must not start with ~ and a name: only a ~ alone or before a slash is the home folder")
        elif field in ABSOLUTE_SETTINGS and isinstance(value, str) and value.strip() and (reads_an_empty_home(value) or not is_absolute_folder(value)):
            reasons.append(f"the settings file's {field} must be an absolute path")
    control = settings.get("control_database")
    if not isinstance(control, str) or not control.strip():
        reasons.append(NO_CONTROL_DATABASE)
    elif not valid_control_database(control, settings.get("database")):
        reasons.append("the settings file's control_database must be the name of the twin: 1 to 128 characters, text that SQL Server can hold, and not the name of the copy")
    timeout = settings.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if not is_int(timeout) or not MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS:
        reasons.append(f"the settings file's timeout_seconds must be a whole number from {MIN_TIMEOUT_SECONDS} to {MAX_TIMEOUT_SECONDS}")
    if "sqlcmd" in settings and (not isinstance(settings["sqlcmd"], str) or not settings["sqlcmd"].strip()):
        reasons.append("the settings file's sqlcmd must be the name or path of sqlcmd")
    if not isinstance(settings.get("harness_sha256"), str) or not HARNESS_SHA256.fullmatch(settings["harness_sha256"]):
        reasons.append("the settings file's harness_sha256 must be the 64 hexadecimal digits that install.sql printed")
    return reasons


def default_settings_path():
    return Path.home() / ".step-runner" / "fix-test.json"


def load_settings(path):
    """(settings, reasons). The settings file is a JSON object. A file that cannot be read is a reason, and the step makes no call."""
    try:
        with open(path, "rb") as f:
            settings = json.loads(f.read().decode("utf-8-sig"), parse_constant=refuse_constant)
        if not isinstance(settings, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as problem:
        return {}, [f"the settings file could not be read as a JSON object: {problem.__class__.__name__}"]
    return settings, []


def check_input(document):
    """(reasons, run_key, request_id, action). Every reason is exact and in a fixed order."""
    reasons = []
    for key in sorted(k for k in document if k not in INPUT_KEYS)[:10]:
        if key == "config":
            reasons.append("the input has a config, and the step takes its program, server, login and password file from the settings file only")
        elif key == "result_dir":
            reasons.append("the input has a result_dir, and the step takes the result folder from the settings file only")
        else:
            reasons.append(f"the input has a key that the step does not take: {key[:40]!r}")
    run_key, request_id = document.get("run_key"), document.get("request_id")
    if not isinstance(run_key, str) or not RUN_KEY.fullmatch(run_key) or run_key in (".", "..") or WINDOWS_DEVICE.fullmatch(run_key):
        reasons.append("run_key must be 1 to 80 letters, digits, dots, underscores or hyphens, and not a Windows device name")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        reasons.append("request_id must be 1 to 64 letters, digits, underscores or hyphens")
    digest = document.get("payload_hash")
    if not isinstance(digest, str) or not digest:
        reasons.append("payload_hash is missing")
    token = document.get("approval_token")
    if not isinstance(token, str) or not token.strip():
        reasons.append("approval_token is missing")
    action = document.get("action")
    if not isinstance(action, dict):
        reasons.append("action is missing")
        return reasons, run_key, request_id, {}
    payload = action.get("payload") if isinstance(action.get("payload"), dict) else None
    if action.get("kind") != KIND:
        reasons.append(f"action.kind must be {KIND}")
    if payload is None:
        reasons.append("action.payload is missing")
        return reasons, run_key, request_id, action
    copy = payload.get("copy")
    if not isinstance(copy, dict) or not isinstance(copy.get("server"), str) or not isinstance(copy.get("database"), str):
        reasons.append("action.payload.copy needs a server and a database")
    source = payload.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("server"), str) or not source["server"].strip() \
            or not isinstance(source.get("database"), str):
        reasons.append("action.payload.source needs a server and a database")
    runs = payload.get("runs")
    if not is_int(runs) or not 1 <= runs <= MAX_RUNS:
        reasons.append(f"action.payload.runs must be a whole number from 1 to {MAX_RUNS}")
    columns = payload.get("result_columns")
    if columns is not None and (not isinstance(columns, str) or not columns.strip()):
        reasons.append("action.payload.result_columns must be null or the column list as text")
    elif isinstance(columns, str) and len(columns) > MAX_RESULT_COLUMNS_CHARS:
        reasons.append(f"action.payload.result_columns is {len(columns)} characters, and the most that it takes is {MAX_RESULT_COLUMNS_CHARS}")
    variants = payload.get("variants")
    if not isinstance(variants, list) or len(variants) < 2:
        reasons.append("action.payload.variants needs the original and at least one other variant")
        return reasons, run_key, request_id, action
    if len(variants) > MAX_VARIANTS:
        reasons.append(f"action.payload.variants holds {len(variants)} variants, and the most that one run takes is {MAX_VARIANTS}")
        return reasons, run_key, request_id, action
    seen = set()
    original = original_variant_sql(variants)
    original_wrapper = None if original is None else wrapper_parts(original)
    original_body = original if original_wrapper is None else original_wrapper[0]
    if original is not None and sql_tokens(original_body) is None:
        # The checks of the objects and of the literals compare each variant with the original. An original that cannot be cut (an ODBC escape such
        # as {d '2013-01-01'} or {fn ...}, an unclosed quote, bracket or comment, a character outside ASCII outside a string) gives them nothing to
        # compare with, and a variant that types out its rows would pass them, so the run is refused.
        reasons.append("the original (the variant with the lowest variant_id) has text that the checks cannot read (an ODBC escape such as {d '...'} or "
                       "{fn ...}, an unclosed quote, bracket or comment, or a character outside ASCII outside a string), so no variant can be compared "
                       "with it and the run is refused")
        return reasons, run_key, request_id, action
    for number, variant in enumerate(variants, 1):
        where = f"action.payload.variants[{number}]"
        if not isinstance(variant, dict) or not is_int(variant.get("variant_id")):
            reasons.append(f"{where} needs a whole number variant_id")
            continue
        if variant["variant_id"] in seen:
            reasons.append(f"{where} repeats variant_id {variant['variant_id']}")
        seen.add(variant["variant_id"])
        name, sql = variant.get("variant_name"), variant.get("variant_sql")
        if not isinstance(name, str) or not 1 <= len(name) <= 100:
            reasons.append(f"{where} needs a variant_name of 1 to 100 characters")
        if not isinstance(sql, str) or not sql.strip():
            reasons.append(f"{where} needs variant_sql")
        elif len(sql) > MAX_VARIANT_CHARS:
            reasons.append(f"{where} variant_sql is {len(sql)} characters, and the most that a variant takes is {MAX_VARIANT_CHARS}")
            continue
        if isinstance(sql, str) and names_harness_temp_table(sql):
            reasons.append(f"{where} variant_sql names a temp table of the harness ({HARNESS_TEMP_PREFIX}), which a variant must not read or write")
        if isinstance(sql, str) and names_odd_temp_table(sql):
            reasons.append(f"{where} variant_sql has a # name with a character outside ASCII, which the copy's collation can read as a letter of a temp "
                           f"table of the harness ({HARNESS_TEMP_PREFIX}), so a variant must not hold one")
        # a text that the two refusals above hold is refused for them, and is not reported twice
        if isinstance(sql, str) and original is not None and variant.get("variant_sql") is not original and not names_harness_temp_table(sql) \
                and not names_odd_temp_table(sql):
            # A wrapped original (#394): each variant must be wrapped as the original is, with the same parameter list and values, and every check
            # below reads its body against the body of the original. The text that runs is the whole wrapped text.
            body = sql
            if original_wrapper is not None:
                parts = wrapper_parts(sql)
                if parts is None:
                    reasons.append(f"{where} variant_sql is not in the shape of the original, a call EXECUTE sys.sp_executesql N'<body>', N'<parameter list>', "
                                   "@name = <value>, ...; with every quote of the body doubled, nothing after the ;, and no backslash directly before a line "
                                   "break, so it is refused")
                else:
                    body = parts[0]
                    if parts[1] != original_wrapper[1]:
                        reasons.append(f"{where} variant_sql has another parameter list than the original, so it is refused")
                    elif parts[2] != original_wrapper[2]:
                        reasons.append(f"{where} variant_sql has other values for the parameters than the original, so it is refused")
            for written, why in unnamed_object_reads(body, original_body)[:5]:
                if why == "unreadable":
                    reasons.append(f"{where} variant_sql has text that the check of the objects it reads cannot cut with certainty (an unclosed quote, bracket or "
                                   "comment, or a character outside ASCII outside a string), so it is refused")
                elif why == "dynamic":
                    reasons.append(f"{where} variant_sql has EXEC, EXECUTE or sp_executesql, which runs a string or a procedure that the check of the objects "
                                   "it reads cannot read, so it is refused")
                elif why == "use":
                    reasons.append(f"{where} variant_sql has USE, which changes the database that the text runs in, so a variant must not hold it")
                elif why == "metadata":
                    reasons.append(f"{where} variant_sql calls {written[:80]}, which reads an object by its name or its ID, and the original does not call it, "
                                   "so a variant must not")
                elif why == "unclear":
                    reasons.append(f"{where} variant_sql has the name {written[:80]!r}, which the check of the objects it reads cannot fold with certainty (a "
                                   "comment inside it, an empty end, or a character outside ASCII), so it is refused")
                else:
                    reasons.append(f"{where} variant_sql reads {written[:80]!r}, an object that the original does not name, so a variant must not read it")
            if body.strip() and reads_none_of_the_originals(body, original_body):
                reasons.append(f"{where} variant_sql reads none of the objects that the original reads, so its results cannot come from the data, and it is refused")
            count, base = variant_literal_count(body, original_body), literal_count(original_body)
            if count is not None and base is not None and count > base + LITERAL_MARGIN:
                reasons.append(f"{where} variant_sql holds {count} literals (a long one counts one for each {LITERAL_CHARS} characters), more than the {base} of the original plus {LITERAL_MARGIN}, so it may type out results "
                               "instead of reading them, and it is refused")
            for route in routes_not_in_the_original(body, original_body):
                reasons.append(f"{where} variant_sql holds {route}, which the original does not hold, and {route} turns names into values, so it is refused")
        for field, text in (("variant_name", name), ("variant_sql", sql), ("result_columns", columns)):
            try:
                if isinstance(text, str):
                    hex_of(text)
            except UnicodeEncodeError:
                reasons.append(f"{where} {field} is not text that SQL Server can hold")
    return reasons, run_key, request_id, action


# The batch that morning-check runs a parameterized query in (#394), for the original and for every variant: EXECUTE sys.sp_executesql N'<body>',
# N'<parameter list>', @name = <value>, ...;  with each quote of the body doubled. The parse is written out here, because a component names no engine.
# A text of exactly that shape is read as its body: the checks of a variant read the body against the body of the original, and the parameter list and
# the values of a variant must be the original's. Any other text that holds EXEC, EXECUTE or sp_executesql is dynamic SQL, as before.
WRAPPER_HEAD = "EXECUTE sys.sp_executesql N'"
WRAPPER_STRING = r"N?'[^']*(?:''[^']*)*'"
WRAPPER_VALUE = (r"(?:-?[0-9]+(?:\.[0-9]+)?(?:e[+-][0-9]+)?|\$-?[0-9]+(?:\.[0-9]+)?|" + WRAPPER_STRING + r"|\{guid'[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                 r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}'\}|0x[0-9A-Fa-f]*|NULL)")
WRAPPER_ITEM = r"@[A-Za-z_#@$][\w#@$]* = " + WRAPPER_VALUE
# what follows the body: the closing quote, the parameter list as an N string, the values, and the ; that ends the text
WRAPPER_TAIL = re.compile(r"', (N'[^']*(?:''[^']*)*'), (" + WRAPPER_ITEM + "(?:, " + WRAPPER_ITEM + ")*);")
# SQL Server joins a backslash directly before a line break with the next line inside a string, so the body that runs is not the text that is read
BACKSLASH_BREAK = re.compile(r"\\[\r\n]")


def wrapper_parts(text):
    """(body, parameter list, values) when the text is exactly the batch above, else None. The body is the N string with each doubled quote one quote, and
    it ends at the first quote that is not doubled: what follows must be the tail, with nothing after its ;, so a lone quote that ends the string early
    leaves text that is no tail. The parameter list is the N string as written, and the values are the items as written."""
    if not text.startswith(WRAPPER_HEAD) or BACKSLASH_BREAK.search(text):
        return None
    at = len(WRAPPER_HEAD)
    while True:
        at = text.find("'", at)
        if at < 0:
            return None
        if not text.startswith("''", at):
            break
        at += 2
    found = WRAPPER_TAIL.fullmatch(text, at)
    if found is None:
        return None
    return text[len(WRAPPER_HEAD):at].replace("''", "'"), found.group(1), found.group(2)


def original_variant_sql(variants):
    """The text of the original, the variant with the lowest variant_id, or None when no variant has an id and a text."""
    ready = [v for v in variants if isinstance(v, dict) and is_int(v.get("variant_id")) and isinstance(v.get("variant_sql"), str)]
    return min(ready, key=lambda v: v["variant_id"])["variant_sql"] if ready else None


def now_utc():
    return datetime.now(timezone.utc)


def check_request_id(run_key, request_id, action):
    """The request ID is approval-gate's ID for this run and this action, so a new request_id cannot run the same action again."""
    if request_id != request_id_for(run_key, payload_hash(action)):
        return ["request_id is not the ID that approval-gate makes for this run_key and this action"]
    return []


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def read_token(token):
    """(signing_input, signature, claims, reasons). The token is three base64url parts. The header must say RS256, so a
    token with alg none, or another algorithm, never reaches openssl. The claims are read here and trusted only after the
    signature verifies."""
    parts = token.split(".")
    if len(parts) != 3 or not all(TOKEN_PART.fullmatch(part) for part in parts):
        return None, None, None, ["approval_token is not a compact token of three base64url parts"]
    try:
        header = json.loads(b64url_decode(parts[0]).decode("utf-8"), parse_constant=refuse_constant)
        claims = json.loads(b64url_decode(parts[1]).decode("utf-8"), parse_constant=refuse_constant)
        signature = b64url_decode(parts[2])
    except (ValueError, RecursionError):  # bad base64, bad UTF-8, bad JSON, a JSON constant that is not JSON, or a part nested too deep (#493 item 1)
        return None, None, None, ["approval_token does not decode as a header, claims and a signature"]
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return None, None, None, ["approval_token does not decode as a header, claims and a signature"]
    if header.get("alg") != TOKEN_ALGORITHM:
        return None, None, None, ["the token's header does not say RS256"]
    if base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii") != parts[2]:
        return None, None, None, ["the token's third part is not the standard base64url text of its signature"]
    return (parts[0] + "." + parts[1]).encode("ascii"), signature, claims, []


def der_item(data, at, tag):
    """(contents, end) of the DER item with this tag at `at` of `data`. ValueError for any other tag, a length that is not the
    shortest or that runs past the data."""
    if at + 2 > len(data) or data[at] != tag:
        raise ValueError("not the DER item that was expected")
    size, at = data[at + 1], at + 2
    if size & 0x80:
        count = size & 0x7F
        if not 1 <= count <= 4 or at + count > len(data) or data[at] == 0:
            raise ValueError("a DER length that this reader does not take")
        size, at = int.from_bytes(data[at:at + count], "big"), at + count
        if size < 0x80:
            raise ValueError("a DER length that is not the shortest")
    if at + size > len(data):
        raise ValueError("a DER item that runs past the data")
    return data[at:at + size], at + size


def pem_block_count(pem):
    """The -----BEGIN texts in the key file's text, at any place in a line, so a BEGIN line of a PEM block of any kind counts,
    and so does a note line that holds the text. openssl reads a block at each BEGIN line, so the reader takes a file of exactly
    one (#304): a private key beside the approver's public key is a setup mistake, and is refused."""
    return pem.count(b"-----BEGIN")


def rsa_key_size(pem):
    """(the size in bytes of the RSA key in the PEM text, the PEM block it was read from, reasons). The key is read here, with no
    second process: the file's one PEM block (pem_block_count; a file of two or more blocks of any kind is KEY_MANY_BLOCKS), which
    PUBLIC_KEY_PEM matches, of a SubjectPublicKeyInfo whose algorithm is rsaEncryption
    with NULL parameters, and an RSAPublicKey of a positive modulus and an odd public exponent of 3 or more (under an exponent
    of 1 the padded digest itself verifies as a signature) of at most RSA_MAX_EXPONENT_BITS bits, with a modulus of at most
    RSA_MAX_BITS bits (openssl refuses larger ones only inside the check, where they read as a signature that does not verify). Anything else, and any byte left over at any level, is refused: a
    key of another kind with KEY_NOT_RSA, a modulus under RSA_MIN_BITS bits with KEY_TOO_SMALL, the rest with KEY_NOT_READ.
    openssl is given that block alone, never the file: openssl also loads blocks that the pattern skips, so the key whose kind
    and size are checked here is the key that verifies."""
    match, blocks = PUBLIC_KEY_PEM.search(pem), pem_block_count(pem)
    if blocks > 1:
        return None, None, [KEY_MANY_BLOCKS]
    if match is None or blocks != 1:
        return None, None, [KEY_NOT_READ]
    try:
        der = base64.b64decode(b"".join(match.group(1).split()), validate=True)
        spki, end = der_item(der, 0, 0x30)
        algorithm, at = der_item(spki, 0, 0x30)
        key, key_end = der_item(spki, at, 0x03)
        if end != len(der) or key_end != len(spki):
            raise ValueError("bytes after the key")
        if algorithm != RSA_ALGORITHM:
            return None, None, [KEY_NOT_RSA]
        if key[:1] != b"\x00":
            raise ValueError("a bit string with unused bits")
        rsa, end = der_item(key, 1, 0x30)
        modulus, at = der_item(rsa, 0, 0x02)
        exponent, rsa_end = der_item(rsa, at, 0x02)
        if end != len(key) or rsa_end != len(rsa) or not modulus or not exponent or (modulus[0] | exponent[0]) & 0x80 \
                or not exponent[-1] & 1 or int.from_bytes(exponent, "big") < 3:
            raise ValueError("an RSAPublicKey that is not a positive modulus and an odd exponent of 3 or more")
    except ValueError:  # bad base64 (binascii.Error is a ValueError) or DER that this reader does not follow
        return None, None, [KEY_NOT_READ]
    bits = int.from_bytes(modulus, "big").bit_length()
    if not bits or bits > RSA_MAX_BITS or int.from_bytes(exponent, "big").bit_length() > RSA_MAX_EXPONENT_BITS:
        return None, None, [KEY_NOT_READ]
    if bits < RSA_MIN_BITS:
        return None, None, [KEY_TOO_SMALL.format(bits=bits, minimum=RSA_MIN_BITS)]
    return (bits + 7) // 8, match.group(0) + b"\n", []


def verify_signature(signing_input, signature, key_path):
    """Reasons the RS256 signature does not verify. The key must be an RSA public key of RSA_MIN_BITS bits or more (rsa_key_size), and a signature that is not
    exactly the key's size in bytes does not verify, as a JWT library says; neither reaches openssl. openssl does the check, on
    files in a new temporary folder (the PEM block that was read, the signing input and the signature), in one call. Only openssl's own verdict (VERIFY_FAILED on standard output) is a signature
    that does not verify. Any other failure, such as a key file that openssl cannot load as a public key, is a check that could
    not be made."""
    openssl = shutil.which("openssl")
    if openssl is None:
        return ["the openssl command was not found on PATH, so the signature of the token cannot be checked"]
    try:
        with open(key_path, "rb") as f:
            size, block, reasons = rsa_key_size(f.read())
    except OSError as problem:
        return [f"the approver's public key file could not be read: {problem.__class__.__name__}"]
    if reasons:
        return reasons
    if len(signature) != size:  # openssl reads only the key's size of signature bytes and ignores the rest (issue 251)
        return [NOT_VERIFIED]
    with tempfile.TemporaryDirectory(prefix="fix-test-") as folder:
        block_path, data_path, signature_path = (os.path.join(folder, name) for name in ("public-key.pem", "signing-input", "signature"))
        for path, content in ((block_path, block), (data_path, signing_input), (signature_path, signature)):
            with open(path, "wb") as f:
                f.write(content)
        try:
            done = run_openssl([openssl, "dgst", "-sha256", "-verify", block_path, "-signature", signature_path, data_path])
        except (subprocess.TimeoutExpired, OSError) as problem:
            return [f"the openssl command could not check the signature: {problem.__class__.__name__}"]
    if done.returncode != 0 and VERIFY_FAILED.search(done.stdout or b""):
        return [NOT_VERIFIED]
    if done.returncode != 0:
        return ["openssl could not load the approver's public key, so the signature of the token cannot be checked"]
    return []


def run_openssl(command):
    return subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=OPENSSL_TIMEOUT_SECONDS)


def check_claims(claims, request_id, action, settings):
    """The claims of a token whose signature verified: approval-gate's own rules for iss, exp, sub and the one decision,
    then that the decision is approve and is for this action."""
    reasons = (check_sub(claims) + check_decisions_list(claims) + check_iss(claims) + check_exp_number(claims)
               + check_not_expired(claims, now_utc()) + check_key_owner(claims, settings["approver_key_owner"]))
    if reasons:
        return reasons
    entries = entries_for(claims, request_id)
    reasons = check_one_entry(entries)
    if reasons:
        return reasons
    if not entries:
        return ["the token has no decision for this request"]
    entry = entries[0]
    reasons = check_entry_hash(entry) + check_entry_decision(entry)
    if reasons:
        return reasons
    return check_approved(entry) + check_entry_is_for_action(entry, action)


def check_approved(entry):
    return [] if entry["decision"] == "approve" else [f"the token's decision for this request is {entry['decision']}, not approve"]


def check_entry_is_for_action(entry, action):
    return [] if entry["payload_hash"] == payload_hash(action) else ["the decision's payload_hash is not the hash of the action"]


def check_token(token, request_id, action, settings):
    """Reasons the step may not run: the signature of the token, then its claims. Nothing in the input can make this pass
    but a token that the approver's key signed for this request."""
    signing_input, signature, claims, reasons = read_token(token)
    if reasons:
        return reasons
    key_path = home_path(settings["approver_public_key"])
    try:
        with open(key_path, "rb"):
            pass
    except OSError as problem:
        return [f"the approver's public key file could not be read: {problem.__class__.__name__}"]
    reasons = verify_signature(signing_input, signature, key_path)
    return reasons or check_claims(claims, request_id, action, settings)


def check_target_text(action, settings):
    configured = f"{settings['server']}/{settings['database']}"
    if action.get("target") != configured:
        return [f"the action's target {str(action.get('target'))[:200]!r} is not the configured copy {configured!r}"]
    return []


def check_copy(action, settings):
    copy = action["payload"]["copy"]
    if copy["server"] != settings["server"] or copy["database"] != settings["database"]:
        return [f"the action's copy {copy['server'][:100]}/{copy['database'][:100]} is not the configured copy "
                f"{settings['server']}/{settings['database']}"]
    return []


def check_copy_of(action, settings):
    source = action["payload"]["source"]["database"]
    if source != settings["copy_of"]:
        return [f"the finding's database {source[:100]!r} is not the configured copy_of {settings['copy_of']!r}"]
    return []


def check_hash(action, digest):
    if payload_hash(action) != digest:
        return ["payload_hash is not the hash of the action, so this is not the action that was approved"]
    return []


def twin_marker_batch(name):
    """T-SQL that leaves @fix_test_twin_marked at 1 when the database `name` holds the extended property fix_test_control_twin (class 0) with the
    value <this instance>/<the database of this session>, which install.sql sets on a twin that it made, and at 0 for anything else, a missing
    database included. The property is read from the twin's own sys.extended_properties (the login has VIEW DEFINITION there). EXECUTE of a string
    needs no right, where sys.sp_executesql would hit the DENY EXECUTE of the database."""
    hexed = hex_of(name)
    return ("DECLARE @fix_test_twin_marked integer = 0;\n\n"
            f"IF DB_ID(CONVERT(nvarchar(128), 0x{hexed})) IS NOT NULL\nBEGIN\n    BEGIN TRY\n"
            "        CREATE TABLE #fix_test_twin (n integer NOT NULL);\n\n"
            f"        DECLARE @fix_test_twin_sql nvarchar(max) = N'INSERT #fix_test_twin (n) SELECT COUNT_BIG(*) FROM ' + QUOTENAME(CONVERT(nvarchar(128), 0x{hexed})) +\n"
            f"            N'.sys.extended_properties AS ep WHERE ep.class = 0 AND ep.name = N''{CONTROL_MARKER}'' AND CONVERT(nvarchar(4000), ep.value) COLLATE Latin1_General_100_BIN2 = '\n"
            "            + N'CONVERT(nvarchar(128), SERVERPROPERTY(N''ServerName'')) + N''/'' + DB_NAME();';\n\n"
            "        EXECUTE (@fix_test_twin_sql);\n\n"
            "        SELECT @fix_test_twin_marked = CASE WHEN t.n >= 1 THEN 1 ELSE 0 END FROM #fix_test_twin AS t;\n"
            "    END TRY\n    BEGIN CATCH\n        SET @fix_test_twin_marked = 0;\n    END CATCH;\nEND;\n\n")


def exempt_database(other):
    """The test of sys.databases `d` for the one database that other_databases leaves out (an `other` of (name, marked), or None for no database). The name is
    compared in a binary collation, so it leaves out that name and no other. A marked twin is left out only when the marker was read (twin_marker_batch)."""
    if other is None:
        return "1 = 0"
    name, marked = other
    by_name = f"d.name COLLATE Latin1_General_100_BIN2 = CONVERT(nvarchar(128), 0x{hex_of(name)})"
    return f"{by_name}\n        AND   @fix_test_twin_marked = 1" if marked else by_name


def build_checks(payload, settings, other=None):
    """The check SELECT: one row of named values, kept in #fix_test_checks and returned first. The batch never names a
    database, so DB_NAME() is the one that sqlcmd -d gave. The expected names and the harness hash are hex, like the variants.
    `other` is (name, marked) of the one database that other_databases leaves out: in the call on the copy the twin, and only when it holds the marker
    (marked is true); in the call on the twin the copy, by name."""
    fills = {"database_hex": hex_of(settings["database"]), "source_hex": hex_of(payload["source"]["server"]),
             "sha_hex": settings["harness_sha256"].upper(), "exempt": exempt_database(other)}
    columns = ",\n".join(f"    {name} = {sql.format(**fills)}" for name, sql, _ in CHECKS)
    shown = ",\n".join(f"    c.{name}" for name in CHECK_COLUMNS)
    marker = twin_marker_batch(other[0]) if other is not None and other[1] else "DECLARE @fix_test_twin_marked integer = 0;\n\n"
    # The empty RAISERROR WITH NOWAIT sends the check row to the client now. A small result stays in the server's output buffer
    # until it fills or something flushes it, so without this a call that ends in the variants (the -t limit, a killed client)
    # would show no check row, although the checks had passed and the variants had started.
    return (OBJECT_MATCHES + catalog_compare("") + marker + f"SELECT\n{columns}\nINTO #fix_test_checks;\n\nSELECT\n{shown}\nFROM #fix_test_checks AS c;\n\n"
            "RAISERROR(N'', 0, 1) WITH NOWAIT;\n\n")


def build_gate():
    """Stop the batch, in the same session as the checks, unless every check has its wanted value. A NULL fails."""
    wanted = "\n    AND   ".join(f"c.{name} = {want}" for name, _, want in CHECKS if want is not None)
    return f"IF NOT EXISTS\n(\n    SELECT\n        1/0\n    FROM #fix_test_checks AS c\n    WHERE {wanted}\n)\nBEGIN\n    RETURN;\nEND;\n\n"


# The hash of the rows of #variants. A variant runs in the same session as the batch, and a temp table needs no right,
# so a variant could change the text of a later variant or add one. The batch hashes the rows before the harness and
# after it, and a difference is reported as a FIXTEST_TAMPER row. The hash catches only a change that is still there when
# the harness returns: a variant that rewrites a later variant with a text that puts the old text back when it runs is not
# seen (#42, E). The step does not rely on the procedure to copy #variants before the first variant, so a change to
# #variants while a variant runs is only caught here, when it is still there after the procedure returns. What stands
# in front of this hash is the approver reading the exact text of every variant. The check of query-variants does not parse
# T-SQL: it refuses an UPDATE of any table, #variants too (UPDATE has no exception), and it lets an INSERT into a session #temp
# table and a DROP TABLE of one through only when the same text made that table earlier or the original writes it, so an INSERT into #variants or a DROP of
# #variants or #results is refused (#493 item 3).
VARIANTS_HASH = """HASHBYTES
    (
        'SHA2_256',
        CONVERT
        (
            varchar(max),
            (
                SELECT
                    CONVERT(varchar(64), HASHBYTES('SHA2_256', CONCAT(v.variant_id, NCHAR(31), v.variant_name, NCHAR(31), v.variant_sql)), 2)
                FROM #variants AS v
                ORDER BY
                    v.variant_id
                FOR XML PATH('')
            )
        )
    )"""


def build_catalog_after():
    """The compare of the catalog after the harness returns, in the same batch and session, next to the FIXTEST_TAMPER compare. It is the compare of the
    check row again, with temp tables of its own, and it returns one row marked FIXTEST_CATALOG with the count of differences and the first of them. An
    error in it returns the row with the word error and the message. Either voids the run (parse_variants)."""
    return ("BEGIN TRY\n" + catalog_compare("_after") +
            f"    IF EXISTS (SELECT 1/0 FROM #fix_test_diff_after)\n    BEGIN\n        SELECT 'FIXTEST_CATALOG', {catalog_count_sql('_after')}, {catalog_names_sql('_after')};\n    END;\n"
            "END TRY\n"
            "BEGIN CATCH\n"
            "    SELECT 'FIXTEST_CATALOG', N'error', ERROR_MESSAGE();\n"
            "END CATCH;\n")


def build_run_batch(payload, settings, other=None):
    """The one batch, pure ASCII. It checks, stops when a check fails, and only then runs the variants, all in one session.
    Variants are hex, so nothing in them is read as T-SQL, GO or a sqlcmd variable. `other` is as for build_checks; None leaves out the twin
    of the settings (marked), or no database when the settings name none."""
    if other is None and isinstance(settings.get("control_database"), str):
        other = (settings["control_database"], True)
    rows = ",\n".join(
        f"    ({v['variant_id']}, CONVERT(nvarchar(100), 0x{hex_of(v['variant_name'])}), CONVERT(nvarchar(max), 0x{hex_of(v['variant_sql'])}))"
        for v in payload["variants"])
    columns = payload.get("result_columns")
    columns_sql = "NULL" if columns is None else f"CONVERT(nvarchar(max), 0x{hex_of(columns)})"
    # QUOTED_IDENTIFIER is off in sqlcmd, and the .value() calls of the check row fail without it.
    # An error in the harness comes back as one row marked FIXTEST_ERROR, with its number, severity and text.
    return ("SET NOCOUNT ON;\nSET QUOTED_IDENTIFIER ON;\n\n" + build_checks(payload, settings, other) + build_gate() +
            "CREATE TABLE #variants (variant_id integer NOT NULL, variant_name nvarchar(100) NOT NULL, variant_sql nvarchar(max) NOT NULL);\n"
            f"INSERT #variants WITH (TABLOCK) (variant_id, variant_name, variant_sql) VALUES\n{rows};\n\n"
            f"DECLARE\n    @variants_hash varbinary(32) = {VARIANTS_HASH};\n\n"
            "BEGIN TRY\n"
            f"    EXECUTE {HARNESS_CALL} @runs = {payload['runs']}, @result_columns = {columns_sql};\n"
            "END TRY\n"
            "BEGIN CATCH\n"
            "    SELECT 'FIXTEST_ERROR', ERROR_NUMBER(), ERROR_SEVERITY(), ERROR_MESSAGE();\n"
            "END CATCH;\n\n"
            "BEGIN TRY\n"
            f"    IF ISNULL({VARIANTS_HASH}, 0x) <> ISNULL(@variants_hash, 0x)\n"
            "    BEGIN\n"
            "        SELECT 'FIXTEST_TAMPER';\n"
            "    END;\n"
            "END TRY\n"
            "BEGIN CATCH\n"
            "    SELECT 'FIXTEST_TAMPER';\n"
            "END CATCH;\n" +
            "\n" + build_catalog_after())


def read_password(settings):
    """(password, reason). The file holds only the password."""
    try:
        with open(home_path(settings["password_file"]), encoding="utf-8") as f:
            password = f.read().strip("\r\n")
    except (OSError, UnicodeDecodeError):
        return None, "the password file could not be read"
    if not password:
        return None, "the password file is empty"
    return password, None


class Unreached(Exception):
    """sqlcmd ended by itself with an exit code over 0, no rows and its own login timeout line: the run never logged in, so nothing
    ran and the claim is released."""


class CallFailed(Exception):
    """The call failed or ran out of time (sqlcmd -t, or the client killed at timeout_seconds) with nothing that shows that no variant
    ran. `out` is what it printed before that. A check row in it with every check passed, or no check row at all, means the variants
    may have run, and the step keeps the claim. A check row with a failed check means nothing ran, because the gate stopped the batch."""

    def __init__(self, message, out=""):
        super().__init__(message)
        self.out = out


class BatchFailed(Exception):
    """sqlcmd ended by itself with an exit code over 0, no rows on stdout, a server error line on stderr (`Msg <n>, Level <11 to 25>`)
    and no line of its -t limit. The check row goes to the client before the gate (RAISERROR WITH NOWAIT), and sqlcmd writes out what
    it got when it ends, so a call with no check row on stdout and an error from the server failed before the checks, and no variant
    ran. The claim is released. Any other call with no check row keeps it (#104 finding 1)."""


class Refused(Exception):
    """sqlcmd reached the server and the login was refused."""


def scrub(text, password):
    return text.replace(password, "<password>") if password else text


def child_environment(password):
    """The environment of sqlcmd: ours without any SQLCMD* variable, in any letter case, plus the password. A SQLCMDUSER,
    SQLCMDINI or SQLCMDPASSWORD that the account already has must not reach a run as this login."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SQLCMD")}
    env["SQLCMDPASSWORD"] = password
    return env


def sqlcmd_arguments(exe, settings, path):
    """-x: no sqlcmd variable substitution. -b: exit on error. -h -1 -W: rows only, trimmed.
    -k2: control characters in the data become a space, so a cell can hold no separator or line break.
    -r1: messages go to stderr, so stdout holds only the result rows. There is no -P: the password is in the environment.
    -l: the login gives up after LOGIN_TIMEOUT_SECONDS, so a slow login cannot use up the margin of -t.
    -t: sqlcmd cancels the batch on the server a few seconds before the step kills the client (see query_timeout)."""
    return [exe, "-S", settings["server"], "-d", settings["database"], "-U", settings["login"], "-x", "-b", "-h", "-1", "-W",
            "-k2", "-r1", "-l", str(LOGIN_TIMEOUT_SECONDS), "-t", str(query_timeout(settings)), "-s", SEPARATOR, "-i", path]


def timeout_of(settings):
    return settings.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)


def query_timeout(settings):
    """The whole seconds for sqlcmd -t: the login's and the margin's seconds under timeout_seconds. check_settings keeps
    timeout_seconds from MIN_TIMEOUT_SECONDS to MAX_TIMEOUT_SECONDS, which makes this 1 to 65534, the range of sqlcmd -t."""
    return timeout_of(settings) - LOGIN_TIMEOUT_SECONDS - CANCEL_MARGIN_SECONDS


class OutputTooLarge(Exception):
    """sqlcmd wrote more than MAX_OUTPUT_BYTES to stdout and stderr together, and the step killed it (#476). `out` and `err` are what was read."""

    def __init__(self, out, err):
        super().__init__(f"sqlcmd wrote more than {MAX_OUTPUT_BYTES} bytes, so the step stopped it")
        self.out = out
        self.err = err


def run_sqlcmd(command, env, timeout):
    """Run sqlcmd and return (as subprocess.run does) its exit code and its stdout and stderr, read through two threads that keep MAX_OUTPUT_BYTES
    in all, the two streams together, and not a byte more (#476). A variant that loops and prints would otherwise fill the memory of the runner
    host before the time limit. At the first byte over the cap sqlcmd is killed and OutputTooLarge carries what was kept. At the time limit it is
    killed and TimeoutExpired carries it. Each reader is joined only for the time that is left, and at least READER_GRACE_SECONDS, so a child of
    sqlcmd that outlives it and holds the pipe cannot hold the call past its limit: the call then answers with TimeoutExpired (OutputTooLarge when
    the cap was passed), and the reader that is still running closes its pipe when the pipe ends."""
    started = time.monotonic()
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    kept = {"out": bytearray(), "err": bytearray()}
    state = {"kept": 0, "over": False}
    lock = threading.Lock()

    def drain(pipe, into):
        try:
            while True:
                chunk = pipe.read1(65536)
                if not chunk:
                    return
                with lock:
                    room = MAX_OUTPUT_BYTES - state["kept"]
                    taken = chunk[:max(0, room)]
                    into.extend(taken)
                    state["kept"] += len(taken)
                    if len(taken) < len(chunk) and not state["over"]:
                        state["over"] = True
                        process.kill()
        finally:
            pipe.close()  # the reader that uses a pipe closes it, so a reader that is still running never has its pipe closed under it

    readers = [threading.Thread(target=drain, args=(process.stdout, kept["out"]), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, kept["err"]), daemon=True)]
    for reader in readers:
        reader.start()
    expired = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        expired = True
        process.kill()
        process.wait()
    now = time.monotonic()
    until = now + READER_GRACE_SECONDS if expired else max(started + timeout, now + READER_GRACE_SECONDS)
    for reader in readers:
        reader.join(max(0.0, until - time.monotonic()))
    held = any(reader.is_alive() for reader in readers)
    if state["over"]:
        raise OutputTooLarge(bytes(kept["out"]), bytes(kept["err"]))
    if expired or held:
        raise subprocess.TimeoutExpired(command, timeout, output=bytes(kept["out"]), stderr=bytes(kept["err"]))
    return subprocess.CompletedProcess(command, process.returncode, bytes(kept["out"]), bytes(kept["err"]))


def call_sqlcmd(batch, settings, password):
    """Run one batch. Returns stdout. The password is only in the child's SQLCMDPASSWORD."""
    exe = shutil.which(settings.get("sqlcmd", "sqlcmd"))
    if exe is None:
        raise FileNotFoundError("sqlcmd was not found")
    env = child_environment(password)
    fd, path = tempfile.mkstemp(prefix="fix-test-", suffix=".sql")
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as f:
            f.write(batch)
        command = sqlcmd_arguments(exe, settings, path)
        try:
            done = run_sqlcmd(command, env, timeout_of(settings))
        except subprocess.TimeoutExpired as problem:
            raise killed_client(problem, timeout_of(settings), password)
        except OutputTooLarge as problem:  # the claim stays: the variants ran or were running (#476)
            raise CallFailed(str(problem), scrub(problem.out.decode("utf-8", "replace"), password))
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    out = scrub(done.stdout.decode("utf-8", "replace"), password)
    err = scrub(done.stderr.decode("utf-8", "replace"), password)
    if not ended_cleanly(done.returncode) and (not out.strip() or refusal_only(done.returncode, out)):
        text = joined_text(err, out)
        if login_refused(done.returncode, text):
            raise Refused()
        if never_logged_in(done.returncode, err):
            raise Unreached("the server could not be reached")
        said = failed_with_exit_code(done.returncode, ' '.join(text.split())[:200])
        if failed_before_the_checks(done.returncode, out, err):
            raise BatchFailed(said)
        raise CallFailed(said)
    if not ended_cleanly(done.returncode):  # rows came back and the exit code is still not 0: the call ran, whatever stderr says
        raise failed_after_rows(done.returncode, out, err)
    if stopped_at_time_limit(out, err):  # the -t limit: the ODBC sqlcmd exits 0, and the batch was cancelled on the server
        raise CallFailed(f"sqlcmd stopped the batch at its own time limit of {query_timeout(settings)} seconds", out)
    return out


def joined_text(err, out):
    """Stderr and stdout as one text, with a line break between them. The Go sqlcmd's refusal can be on stdout (#167), and a last line of
    stderr with no line break would otherwise take the refusal into its own line, so the refusal would no longer start a line (#178)."""
    return err + "\n" + out


def ended_cleanly(code):
    """Only an exit code of 0 is a clean end. A code under 0 is a death by a signal, so the rows before it may be only a part of the
    output, and the tamper check comes after the rows of the harness (#126)."""
    return code == 0


def login_refused(code, text):
    """True for a call that ended by itself with an exit code over 0 and a refused-login text. A code under 0 is a death by a signal and
    says nothing of what ran: stderr can hold a PRINT line of a variant with the same words (#126)."""
    return code > 0 and LOGIN_REFUSED.search(text) is not None


def refusal_only(code, out):
    """True when stdout holds nothing but refusal lines and the call ended by itself with an exit code over 0. The Go sqlcmd writes its refusal of
    the login to stdout (#167). Any other line on stdout, a row of the harness or the refusal words inside other text, makes it rows again and the
    claim stays. A variant's text cannot start a line with the refusal words: every call that reached the batch prints the check row first, and that row
    starts with the database name, so the first line of its stdout is never a refusal line. Both readings of a line must hold (#178, #184): the line
    feed split agrees with LOGIN_REFUSED, whose (?m)^ starts a line only after a line feed, and splitlines() agrees with split_check, which reads the
    check row with splitlines(), so a check row after U+2028 is a row of its own and keeps the claim."""
    lines = [line for line in out.split("\n") if line.strip()]  # line feeds only: the reading of LOGIN_REFUSED (#178)
    pieces = [line for line in out.splitlines() if line.strip()]  # split_check reads the check row with splitlines(), so both readings must hold (#184)
    return code > 0 and bool(lines) and all(LOGIN_REFUSED.match(line) for line in lines + pieces)


def failed_after_rows(code, out, err):
    """The error for a call that returned rows and still ended with an exit code that is not 0: the call ran, whatever stderr says, so
    the claim stays (#104 finding 1, side effect)."""
    return CallFailed(f"sqlcmd failed with exit code {code} after it returned rows", out)


def failed_with_exit_code(code, text):
    """What the reason says of a sqlcmd that ended with an exit code and no rows. With nothing on stderr there is no text, and the
    reason ends at the exit code: kept_error cuts the trailing dots and spaces, which left `exit code 1:.` after a bare colon."""
    return f"sqlcmd failed with exit code {code}: {text}" if text else f"sqlcmd failed with exit code {code}"


def stopped_at_time_limit(out, err):
    """True when sqlcmd wrote the line of its own -t limit. Only stderr is read: stdout holds the rows of the harness, and an
    error_message in one of them is text from the copy that can say anything, "Query timeout expired" among it."""
    return QUERY_TIMEOUT.search(err) is not None


def killed_client(problem, seconds, password):
    """The error for a client that the step killed at its limit. The claim stays whatever stderr says, unless the check row shows a
    failed check (the caller reads it): with -l 5 a client that still runs at the limit got past the login, and a network error
    can come after the variants started (#104 finding 1, part c)."""
    partial = problem.stdout if isinstance(problem.stdout, bytes) else b""
    return CallFailed(f"sqlcmd did not finish in {seconds} seconds", scrub(partial.decode("utf-8", "replace"), password))


def never_logged_in(code, err):
    """True for a call that ended by itself with an exit code over 0 and sqlcmd's own login timeout line. A code under 0 is a death
    by a signal, which says nothing of what ran."""
    return code > 0 and LOGIN_TIMEOUT.search(err) is not None


def failed_before_the_checks(code, out, err):
    """True for a call that ended by itself with an exit code over 0 and no row on stdout (the caller has checked the rows), when
    stderr has a server error line and not the line of the -t limit. A code under 0 is a death by a signal: sqlcmd may have lost
    stdout that it had not written, and stderr also carries PRINT text and warnings from the variants, so only a server error line
    on a call that ended by itself shows that the batch failed before the checks. Any other call keeps the claim (#104 finding 1)."""
    return code > 0 and SERVER_ERROR.search(err) is not None and not stopped_at_time_limit(out, err)


def lines_of(stdout):
    """The lines of the output that are not blank. Only a line feed ends one: sqlcmd can leave U+0085, U+2028 and U+2029 in a cell, and
    splitlines() would cut a row there."""
    return [line.rstrip("\r") for line in stdout.split("\n") if line.strip()]


def rows_of(stdout):
    return [line.split(SEPARATOR) for line in lines_of(stdout)]


def flag_check(column, reason, when=None):
    """A check on one value of the check row. It passes when the value is the wanted one: a NULL, or a value that is
    not there, is a failed check. `when` is a test of the row that says whether the check is asked at all."""
    wanted = {name: want for name, _, want in CHECKS}[column]

    def check(cells, settings):
        if (when is None or when(cells)) and cells[column] != wanted:
            return [reason(cells, settings)]
        return []
    return check


def harness_there(cells):
    return cells["harness_exists"] == "1"


def role_reason(label, function, column):
    return lambda cells, settings: f"the login is a member of {label} ({function} gave {cells[column]})"


def extra_names(cells, column):
    return cells[column + "_names"]


NO_SNAPSHOT_REASON = ("master.dbo.fix_test_copy_catalog holds no snapshot of this copy for its name and create_date: the copy has no snapshot, "
                      "or it was made again since. The admin takes one with install.sql, run on the copy with retake_snapshot=1")
CATALOG_CHANGED_AFTER = "the catalog of the copy changed while the variants ran, so the run is void: it differs from its snapshot in "
CATALOG_ERROR_AFTER = "the compare of the catalog of the copy after the variants failed, so the run is void: "

# In the order of CHECKS. Every one must pass before anything runs. Each reason is exact.
RIGHTS_CHECKS = (
    flag_check("database_is_copy", lambda cells, settings:
               f"the connection is in database {cells['database_name']!r}, not the configured copy {settings['database']!r}"),
    flag_check("marker_present", lambda cells, settings: "the database has no extended property agent_workflows_copy"),
    flag_check("marker_matches", lambda cells, settings:
               "the extended property agent_workflows_copy does not hold this instance and database as <instance>/<database>, "
               "so this is not the copy that was marked", when=lambda cells: cells["marker_present"] == "1"),
    flag_check("is_source_instance", lambda cells, settings:
               f"the instance {cells['server_name']!r} is the instance of the source database, and a copy must not run on it"),
    flag_check("is_sysadmin", role_reason("sysadmin", "IS_SRVROLEMEMBER", "is_sysadmin")),
    flag_check("is_db_owner", role_reason("db_owner", "IS_MEMBER", "is_db_owner")),
    flag_check("is_db_datawriter", role_reason("db_datawriter", "IS_MEMBER", "is_db_datawriter")),
    flag_check("is_db_ddladmin", role_reason("db_ddladmin", "IS_MEMBER", "is_db_ddladmin")),
    flag_check("server_permissions_extra", lambda cells, settings:
               f"the login has server permissions that are not on the allow list: {extra_names(cells, 'server_permissions_extra')}"),
    flag_check("database_permissions_extra", lambda cells, settings:
               f"the login has database permissions that are not on the allow list: {extra_names(cells, 'database_permissions_extra')}"),
    flag_check("objects_with_changing_rights", lambda cells, settings:
               f"the login has a right that can change data on {cells['objects_with_changing_rights']} objects, "
               f"for example {extra_names(cells, 'objects_with_changing_rights')}"),
    flag_check("schemas_with_changing_rights", lambda cells, settings:
               f"the login has a right that can change data on {cells['schemas_with_changing_rights']} schemas"),
    flag_check("impersonable_principals", lambda cells, settings:
               f"the login can impersonate {cells['impersonable_principals']} users or logins"),
    flag_check("other_databases", lambda cells, settings:
               f"the login can open {cells['other_databases']} other databases besides the copy, master, tempdb and msdb"),
    flag_check("linked_servers", lambda cells, settings: f"the instance has {cells['linked_servers']} linked servers"),
    flag_check("instance_settings_on", lambda cells, settings:
               f"the instance has these settings on: {extra_names(cells, 'instance_settings_on')}"),
    flag_check("is_trustworthy", lambda cells, settings: f"the copy has TRUSTWORTHY on (the value is {cells['is_trustworthy']})"),
    flag_check("is_db_chaining", lambda cells, settings: f"the copy has DB_CHAINING on (the value is {cells['is_db_chaining']})"),
    flag_check("harness_exists", lambda cells, settings: f"{HARNESS} is not in the database"),
    flag_check("harness_executable", lambda cells, settings: f"the login cannot execute {HARNESS}", when=harness_there),
    flag_check("harness_definition_visible", lambda cells, settings:
               f"the login cannot view the definition of {HARNESS}, so the step cannot check it", when=harness_there),
    flag_check("harness_unchanged", lambda cells, settings:
               f"{HARNESS} is not the harness that was installed: its SHA-256 is {cells['harness_sha256']}, "
               f"and settings.harness_sha256 is {settings['harness_sha256'].upper()}. {HASH_ADVICE}", when=harness_there),
    flag_check("harness_executes_as", lambda cells, settings:
               f"{HARNESS} runs with EXECUTE AS, so its variants would not run as this login", when=harness_there),
    flag_check("harness_signatures", lambda cells, settings:
               f"{HARNESS} is signed, so its variants could run with the rights of the signature", when=harness_there),
    flag_check("local_object_absent", lambda cells, settings:
               f"the database has an object named {HARNESS_CALL}, which the call would find before the procedure of master"),
    flag_check("deny_execute_in_copy", lambda cells, settings:
               "the login has no database-level DENY EXECUTE in the database, so a local object named "
               f"{HARNESS_CALL} that it may execute would run in place of the procedure of master"),
    flag_check("master_changing_rights", lambda cells, settings:
               f"the login holds {cells['master_changing_rights']} rights in master that change something (ALTER, CONTROL or TAKE OWNERSHIP on "
               f"{HARNESS}, or ALTER, INSERT, UPDATE, DELETE or CONTROL on master)"),
    flag_check("no_temp_synonym", lambda cells, settings:
               "the database has a synonym whose base object is a temp table, which a variant could read from the session of the harness "
               "(the temp tables of the harness hold the rows of the original)"),
    flag_check("no_other_deny", lambda cells, settings:
               "the database has a DENY for the login, for public or for a role of the login other than the database-level DENY EXECUTE of the login, "
               "which can hide a synonym or another object from the checks of this step"),
    flag_check("catalog_snapshot_present", lambda cells, settings: NO_SNAPSHOT_REASON),
    flag_check("catalog_differences", lambda cells, settings:
               "the catalog of the copy differs from its snapshot in " + catalog_difference_text(cells["catalog_differences"], cells["catalog_differences_names"]),
               when=lambda cells: cells["catalog_snapshot_present"] == "1"),
)


def split_check(stdout):
    """(cells, rest). The first row of the output is the check row, and the rest is the harness's. A ValueError when there is no check row."""
    lines = lines_of(stdout)
    if not lines:
        raise ValueError("the batch returned no check row")
    # the check row holds no data of the tables, so any line separator ends it, and a refusal text before one is never read as a check row.
    # What follows the separator on the first line is dropped: sqlcmd ends the check row with a line end, so that text is no row of the harness.
    row = [piece for piece in lines[0].splitlines() if piece.strip()][0].split(SEPARATOR)
    if len(row) != len(CHECK_COLUMNS):
        raise ValueError(f"the check row has {len(row)} values, not {len(CHECK_COLUMNS)}")
    return dict(zip(CHECK_COLUMNS, row)), "\n".join(lines[1:])


def check_rights(cells, settings):
    """Reasons from the copy, the login's rights and the harness. [] when every check passes."""
    return [reason for check in RIGHTS_CHECKS for reason in check(cells, settings)]


def check_row_width(number, row):
    if len(row) != len(COLUMNS):
        raise ValueError(f"row {number} has {len(row)} values, not {len(COLUMNS)}")


def check_ids(variants, expected_ids):
    if sorted(v["variant_id"] for v in variants) != sorted(expected_ids):
        raise ValueError("the harness returned rows for other variants than the ones it was given")


def row_count_matches(variant, original):
    """The procedure compares the rows with EXCEPT, which drops duplicates, so a variant that loses or adds duplicate rows
    would read as yes by that alone. A variant is counted as matching only when it also returns as many rows as the original (and
    the procedure's own counts_differ, the distinct rows with another count, is 0). Equal counts do not show equal rows: A, A, B and
    A, B, B have 3 rows each, which is what counts_differ is for (#63 N5)."""
    return variant["result_rows"] == original["result_rows"]


def has_no_difference(variant):
    """A yes row has no missing and no extra row. The procedure gives no other yes row, but the step does not take its word for it (#63 N5)."""
    return variant["missing_rows"] == 0 and variant["extra_rows"] == 0


def counts_as_match(variant, original):
    """The fail-closed reading of "only yes" (issue 384): the variant has results_match yes, the same column types as the original, a check on the
    comparison that caught a planted difference, the same number of rows, and no missing, extra or recounted row. The procedure gives yes with
    control_caught `could not run` for an original with no rows and for one that holds only NULL, which proves nothing."""
    return (variant["results_match"] == "yes" and variant["types_match"] == "yes" and variant["control_caught"] == "yes"
            and row_count_matches(variant, original) and has_no_difference(variant) and variant["counts_differ"] == 0)


def original_of(variants):
    return [v for v in variants if v["results_match"] == "original"][0]


def matching_ids(variants):
    original = original_of(variants)
    if not original["result_rows"]:
        return []
    return [v["variant_id"] for v in variants if counts_as_match(v, original)]


def has_match(variants):
    return bool(matching_ids(variants))


def row_reasons(variants):
    """Why a variant is not counted as matching although it is not a plain no: a yes row that fails one of the rules above, a row with
    types differ or untrusted, and why nothing can be counted when the original has no rows."""
    original = original_of(variants)
    reasons = []
    empty = not original["result_rows"]
    if empty:
        reasons.append("the original returned no rows, so no variant can be shown to match it")
    for v in variants:
        label = f"variant {v['variant_id']}"
        if v["results_match"] == "types differ":
            reasons.append(f"{label} has results_match types differ ({v['type_differences']}), so it is not counted as matching")
        elif v["results_match"] == "order differs":
            reasons.append(f"{label} has results_match order differs: its rows are the original's in another order, so it is not counted as matching")
        elif v["results_match"] == "untrusted":
            reasons.append(f"{label} has results_match untrusted: the check on the comparison failed, so it is not counted as matching")
        elif v["results_match"] != "yes" or empty:
            continue
        elif not row_count_matches(v, original):
            reasons.append(f"{label} has results_match yes but returned {v['result_rows']} rows, and the original returned "
                           f"{original['result_rows']}, so it is not counted as matching")
        elif not has_no_difference(v):
            reasons.append(f"{label} has results_match yes but missing_rows {v['missing_rows']} and extra_rows {v['extra_rows']}, "
                           "so it is not counted as matching")
        elif v["counts_differ"] != 0:
            reasons.append(f"{label} has results_match yes but counts_differ {v['counts_differ']}, so it is not counted as matching")
        elif v["types_match"] != "yes":
            reasons.append(f"{label} has results_match yes but types_match {v['types_match']}, so it is not counted as matching")
        elif v["control_caught"] != "yes":
            reasons.append(f"{label} has results_match yes but control_caught {v['control_caught']}, so it is not counted as matching")
    return reasons


HARNESS_TEMP_PREFIX = "#cqv_"  # the prefix of every temp table of the procedure; a variant runs in its session and could read the original's rows


def names_harness_temp_table(sql):
    """True when the text holds the prefix of the procedure's temp tables, in any case. A variant that reads them can copy the original's rows."""
    return HARNESS_TEMP_PREFIX in sql.lower()


# A # name as SQL Server reads it: the # and the ASCII letters, digits and _ $ # @ after it, up to the first character outside them. A character outside
# ASCII there ends the ASCII run, so this finds the first one. The name run of query-variants rule 25 (odd_temp_name_characters) takes every
# character outside ASCII as part of the name, and this reads the same text. No fold is made: an accent-insensitive collation folds more letters
# than any fold in Python (a fullwidth c, a dotless i, a letter with a mark), so the text is refused whatever the letter would fold to.
ODD_TEMP_NAME = re.compile(r"#[A-Za-z0-9_$#@]*[^\x00-\x7f]")


def names_odd_temp_table(sql):
    """True when a # name in the text holds a character outside ASCII. Under the default collation of the copy, a fullwidth c (U+FF43) after the # is
    a c, so #, U+FF43 and qv_original_results find the temp table #cqv_original_results, which names_harness_temp_table does not see."""
    return ODD_TEMP_NAME.search(sql) is not None


# The objects that a variant reads (#386). A variant may read only the objects that the original names, because a table that the agents fill with
# SELECT ... INTO, or a ## global temp table that another session fills, holds the original's rows under a name that looks like any other table, and
# a variant that reads only that table gets results_match yes. query-variants refuses the same reads (its rule 28) and fix_test reads the text itself.
# The text is cut into tokens (a string, a comment, a [name] and a "name" are one token each, so a FROM inside one is not read), and a name is a read
# where it follows FROM, JOIN, APPLY or USING, or a comma of a FROM list. A text that cannot be cut with certainty (an unclosed quote, bracket or
# comment, a character outside ASCII outside a string, a comment inside a name) is refused, because a parse that cannot tell must not pass.
SQL_TOKEN = re.compile(
    r"(?P<space>[ \t\r\n\f\v]+)|(?P<comment>--[^\r\n]*)|(?P<open>/\*)|(?P<string>[Nn]?'(?:[^']|'')*')|(?P<bracket>\[(?:[^\]]|\]\])*\])"
    r"|(?P<quoted>\"(?:[^\"]|\"\")*\")|(?P<variable>@+[\w$#@]*)|(?P<temp>#+[\w$#@]*)|(?P<word>[\w$][\w$#@]*)|(?P<other>.)", re.S)
NAME_KINDS = ("word", "bracket", "quoted", "temp")
# the punctuation that T-SQL uses outside a name, a string and a variable, which the parse models. Any other character that stands alone makes the text
# unreadable: SQL Server reads a control character as white space and runs an ODBC escape such as {oj t1 LEFT OUTER JOIN t2 ON ...}, so a name after one
# would not be read as the name after FROM, JOIN, APPLY or a comma of a FROM list.
SQL_PUNCTUATION = ".,;()=<>!+-*/%&|^~:@"
# built-in rowset functions, by a one-part name, which read no object of the copy
BUILT_IN_ROWSETS = ("string_split", "openjson", "generate_series")
# where a FROM list ends, at the depth of its FROM
# a word that starts dynamic SQL or a call of a procedure, whose objects a text parse cannot read (a string, a variable, a procedure of any name)
DYNAMIC_WORDS = ("exec", "execute", "sp_executesql")
# a word that starts a statement, at depth 0: the first one after a WITH list is the statement of the common table expressions, and a second one
# in the same statement (no ; between) ends their scope, because the end of the statement cannot be told for certain there. SET is one: a SET statement
# ends it, and the SET of an UPDATE is allowed by inner_word_allowed.
STATEMENT_WORDS = ("select", "insert", "update", "delete", "merge", "declare", "set", "exec", "execute", "drop", "create", "alter", "truncate", "if",
                   "while", "begin", "waitfor", "print", "throw")
# the statement words that a first word's own statement holds once at depth 0: the first SELECT of an INSERT, the first SET of an UPDATE. The allowance of an
# INSERT is used up at a VALUES or a DEFAULT at depth 0 (INSERT ... VALUES (...) and INSERT ... DEFAULT VALUES have no SELECT of their own), and at an EXEC,
# which is a statement word that no allowance holds, so a SELECT after them is a statement of its own.
FIRST_INNER_WORDS = {"insert": ("select",), "update": ("set",)}
# The statement words end it too, so that the comma of UPDATE #t SET a = 1, b = 2 and of INSERT #t VALUES (1), (2) after a FROM list with no ; is no FROM-list comma.
# THROW is not reserved (it can be a table alias), so it ends the list only as a statement: a number, a variable, a ; or the end of the text follows it.
FROM_LIST_ENDS = ("where", "group", "having", "order", "union", "except", "intersect", "option", "select", "insert", "update", "delete", "merge", "declare",
                  "set", "if", "while", "begin", "print", "truncate", "waitfor")


def ends_from_list(tokens, at):
    """True when the word at tokens[at] ends the FROM list at its depth: a word of FROM_LIST_ENDS, FOR (except FOR SYSTEM_TIME), THROW as a statement, and WINDOW when a name, AS and
    ( follow it, which is a WINDOW clause. WINDOW is not reserved, so SQL Server takes it as a table alias, with or without AS, and the FROM list goes on
    after the next comma."""
    kind, text = tokens[at][:2]
    if kind != "word":
        return False
    low = text.lower()
    if low in FROM_LIST_ENDS:
        return True
    if low == "for":
        return at + 1 >= len(tokens) or tokens[at + 1][1].lower() != "system_time"
    if low == "throw":
        after = tokens[at + 1] if at + 1 < len(tokens) else None
        return after is None or after[0] == "variable" or after[:2] == ("other", ";") or (after[0] == "word" and after[1][:1].isdigit())
    if low == "window":
        return at + 3 < len(tokens) and tokens[at + 1][0] in NAME_KINDS and tokens[at + 2][0] == "word" and tokens[at + 2][1].lower() == "as" \
            and tokens[at + 3][:2] == ("other", "(")
    return False


def comment_end(sql, start):
    """The index after the block comment that opens at sql[start:start + 2], or None when the text ends inside it. SQL Server nests /* */, so a /* inside
    the comment needs a */ of its own, and a -- or a quote inside it is no more than text."""
    depth, at = 1, start + 2
    while depth:
        opened, closed = sql.find("/*", at), sql.find("*/", at)
        if closed < 0:
            return None
        if 0 <= opened < closed:
            depth, at = depth + 1, opened + 2
        else:
            depth, at = depth - 1, closed + 2
    return at


def sql_tokens(sql):
    """[(kind, text, after_comment, start, end)] without the spaces and the comments, or None when the text cannot be cut with certainty. A -- comment
    ends at a CR or a LF, as it does in SQL Server, and a block comment nests."""
    tokens, comment, pos = [], False, 0
    while pos < len(sql):
        found = SQL_TOKEN.match(sql, pos)
        kind, text, pos = found.lastgroup, found.group(), found.end()
        if kind == "space":
            continue
        if kind == "open":
            pos = comment_end(sql, found.start())
            if pos is None:
                return None
            comment = True
            continue
        if kind == "comment":
            comment = True
            continue
        if kind == "other" and (text in "'\"[" or ord(text) > 127 or text not in SQL_PUNCTUATION):
            return None
        tokens.append((kind, text, comment, found.start(), found.end()))
        comment = False
    return tokens


def unquote_part(kind, text):
    if kind == "bracket":
        return text[1:-1].replace("]]", "]")
    if kind == "quoted":
        return text[1:-1].replace('""', '"')
    return text


def read_object_name(tokens, at):
    """(parts, unclear, end): the dotted name that starts at tokens[at]. A part is the text of the name or None for an empty one (tempdb..t)."""
    parts, unclear, end = [tokens[at]], False, at + 1
    while end < len(tokens) and tokens[end][:2] == ("other", "."):
        unclear = unclear or tokens[end][2]
        end += 1
        if end < len(tokens) and tokens[end][0] in NAME_KINDS:
            unclear = unclear or tokens[end][2]
            parts.append(tokens[end])
            end += 1
        elif end < len(tokens) and tokens[end][:2] == ("other", "."):
            parts.append(None)
        else:
            parts.append(None)
            unclear = True
    return parts, unclear, end


# the words that start a statement when one is the first token of the text (a statement of the first token that is no word of this list is a procedure call)
STATEMENT_START_WORDS = STATEMENT_WORDS + ("with", "use")


def starts_dynamic_sql(kind, text):
    """True for the word EXEC, EXECUTE or sp_executesql, and for a bracketed or double-quoted token whose inside folds to one of them: the first statement
    of a batch with no EXEC is a call too, and SQL Server reads [sp_executesql] and "sp_executesql" as the procedure."""
    if kind == "word":
        return text.lower() in DYNAMIC_WORDS
    if kind in ("bracket", "quoted"):
        name = unquote_part(kind, text)
        return name.isascii() and name.lower() in DYNAMIC_WORDS
    return False


def first_statement_name(tokens):
    """The index of the first token after any leading ; when it is a name that starts no statement, else None. SQL Server runs the first statement of a batch
    that starts with a name as a call of the procedure of that name, with no EXEC, so the call reads whatever its text reads. A bracketed or double-quoted
    token never starts a statement. A word is a statement word only in ASCII, so a letter that upper-cases to an ASCII letter is a name."""
    at = 0
    while at < len(tokens) and tokens[at][:2] == ("other", ";"):
        at += 1
    if at == len(tokens) or tokens[at][0] not in NAME_KINDS:
        return None
    kind, text = tokens[at][:2]
    if kind == "word" and text.isascii() and (text.lower() in STATEMENT_START_WORDS or text.lower() in DYNAMIC_WORDS):
        return None
    return at


def object_key(parts):
    """The name as written, with the brackets and double quotes of each part dropped and no fold of its letters, or None when a part holds a character
    outside ASCII, which a collation can fold to another letter. The copy may be case-sensitive (SQL_Latin1_General_CP1_CS_AS), where posts and Posts are
    two tables, so the parts are compared as written and a variant that changes only the letter case of a name is refused. One part is dbo.<part>:
    the user of the step has no DEFAULT_SCHEMA, so dbo."""
    names = ["" if part is None else unquote_part(part[0], part[1]) for part in parts]
    if any(not name.isascii() for name in names):
        return None
    if len(names) == 1 and not names[0].startswith("#"):
        names.insert(0, "dbo")
    return tuple(names)


def objects_read(sql):
    """(reads, dynamic): reads is [(written, key, unclear, one_part, call, own)] for every name that the text reads and that is not a session temp table (a name
    whose last part starts with one #, which names_harness_temp_table and names_odd_temp_table own) or a table variable; own is True for a one-part name of a common table
    expression of the statement it is in (from its WITH to the end of the statement); dynamic is True when the text holds EXEC, EXECUTE or sp_executesql. written is the name as the text has it. None when the text cannot be cut."""
    tokens = sql_tokens(sql)
    if tokens is None:
        return None
    reads, ctes, stack, expect, at, dynamic = [], set(), [{"from": False, "opener": ""}], False, 0, False
    listing, naming, started, allow = False, False, "", set()
    first = first_statement_name(tokens)
    if first is not None:
        parts, unclear, end = read_object_name(tokens, first)
        key = object_key(parts)
        reads.append((" ".join(sql[tokens[first][3]:tokens[end - 1][4]].split()), key, unclear or key is None, len(parts) == 1, False, False))
    while at < len(tokens):
        kind, text = tokens[at][:2]
        low = text.lower() if kind == "word" else ""
        before = tokens[at - 1] if at else ("", "", False, 0, 0)
        if expect:
            # :: and the name after it (FROM ::fn_listextendedproperty(...)) is a read of that name; the :: of a type method in a select list (geography::Point) is
            # no read, as no name is expected there
            scoped = at + 2 < len(tokens) and (kind, text) == ("other", ":") and tokens[at + 1][:2] == ("other", ":") and tokens[at + 2][0] in NAME_KINDS
            start = at + 2 if scoped else at
            name_kind, name_text = tokens[start][:2]
            if name_kind in NAME_KINDS and not (name_kind == "word" and name_text.lower() in ("select", "values", "with")):
                parts, unclear, end = read_object_name(tokens, start)
                last = parts[-1]
                last_text = "" if last is None else unquote_part(last[0], last[1])
                if not (last_text.startswith("#") and not last_text.startswith("##")):
                    key = object_key(parts)
                    written = " ".join(sql[tokens[start][3]:tokens[end - 1][4]].split())
                    call = end < len(tokens) and tokens[end][:2] == ("other", "(") and not (len(parts) == 1 and parts[0][0] != "word")
                    own = not scoped and len(parts) == 1 and key is not None and key[0] == "dbo" and key[1] in ctes
                    reads.append((written, key, unclear or key is None, len(parts) == 1 and not scoped, call, own))
                stack[-1]["from"], expect, at = True, False, end
                continue
            if (kind, text) == ("other", "("):
                stack.append({"from": False, "opener": ""})
                at += 1
                continue
            expect = False
        if starts_dynamic_sql(kind, text):
            dynamic = True
        top = len(stack) == 1
        if top and kind == "word":
            if low == "with" and not started and at + 1 < len(tokens) and tokens[at + 1][0] in NAME_KINDS:
                listing, naming = True, True
            elif low in STATEMENT_WORDS:
                if follows_set_operator(tokens, at):
                    pass
                elif listing:
                    listing, naming, started, allow = False, False, low, set(FIRST_INNER_WORDS.get(low, ()))
                elif not started:
                    started, allow = low, set(FIRST_INNER_WORDS.get(low, ()))
                elif not inner_word_allowed(started, allow, low, before[1].lower() if before[0] == "word" else ""):
                    end_cte_scope(ctes)
            elif low in ("values", "default") and started == "insert":
                allow.clear()
            elif low == "go":
                end_cte_scope(ctes)
                listing, naming, started, allow = False, False, "", set()
        elif top and (kind, text) == ("other", ";"):
            end_cte_scope(ctes)
            listing, naming, started, allow = False, False, "", set()
        if top and kind in NAME_KINDS and cte_name_registered(listing, naming) and cte_header_follows(tokens, at):
            name = unquote_part(kind, text)
            if name.isascii():
                ctes.add(name)
            naming = False
        elif top and (kind, text) == ("other", ",") and listing:
            naming = True
        if kind == "word" and low == "from":
            if before[1].lower() != "distinct" and stack[-1]["opener"] != "trim":
                stack[-1]["from"], expect = True, True
        elif kind == "word" and low in ("join", "apply", "using"):
            expect = True
        elif (kind, text) == ("other", ",") and stack[-1]["from"]:
            expect = True
        elif (kind, text) == ("other", "("):
            if top and not bracket_keeps_scope(tokens, at):
                end_cte_scope(ctes)
            stack.append({"from": False, "opener": before[1].lower() if before[0] == "word" else ""})
        elif (kind, text) == ("other", ")"):
            if len(stack) > 1:
                stack.pop()
        elif (kind, text) == ("other", ";"):
            stack[-1]["from"] = False
        elif ends_from_list(tokens, at):
            stack[-1]["from"] = False
        at += 1
    return reads, dynamic


# The words before a ( where a SELECT or a WITH in the brackets is a subquery of the statement that stands there, and the signs: an operator, a comma, another
# bracket. After any other word, a name, a number, a ) or a ;, the bracket starts a statement of its own, and SQL Server ends the statement before it.
QUERY_BRACKET_WORDS = ("from", "join", "apply", "in", "exists", "union", "except", "intersect", "as", "any", "some", "where", "and", "or", "not", "on", "when",
                       "then", "else", "case", "having", "by", "select", "distinct", "between", "like")
QUERY_BRACKET_SIGNS = ",=<>!+-*/%&|^~:("


def bracket_keeps_scope(tokens, at):
    """True when the ( at tokens[at], at depth 0, does not start a statement of its own: it holds no SELECT or WITH, or the word or sign before it takes a
    subquery there. ALL takes one after UNION or an operator (x > ALL (SELECT ...)), and not after FOR SYSTEM_TIME. Where the reader cannot tell, it is False,
    and a name of a common table expression that the bracket reads is read as dbo.<name>."""
    nxt = at + 1
    while nxt < len(tokens) and tokens[nxt][:2] == ("other", "("):
        nxt += 1
    if not (nxt < len(tokens) and tokens[nxt][0] == "word" and tokens[nxt][1].lower() in ("select", "with")) or at == 0:
        return True
    kind, text = tokens[at - 1][:2]
    if kind == "other":
        return text in QUERY_BRACKET_SIGNS
    if kind != "word":
        return False
    low = text.lower()
    if low == "all":
        before = tokens[at - 2] if at >= 2 else ("", "")
        return (before[0] == "word" and before[1].lower() == "union") or (before[0] == "other" and before[1] in QUERY_BRACKET_SIGNS)
    return low in QUERY_BRACKET_WORDS


def follows_set_operator(tokens, at):
    """True when the SELECT at tokens[at] follows UNION, EXCEPT or INTERSECT, or UNION ALL: a part of the same statement. A SELECT after another ALL (FOR
    SYSTEM_TIME ALL) is a statement of its own."""
    kind, text = tokens[at - 1][:2] if at else ("", "")
    low = text.lower()
    if kind == "word" and low in ("union", "except", "intersect"):
        return True
    return kind == "word" and low == "all" and at >= 2 and tokens[at - 2][0] == "word" and tokens[at - 2][1].lower() == "union"


def inner_word_allowed(started, allow, low, before):
    """True for a statement word that the statement of the first word holds and that does not start another: once, and at its place. An INSERT holds its
    first SELECT, an UPDATE its first SET (allow holds what is left), and a MERGE holds an INSERT, an UPDATE or a DELETE right after THEN and the SET right
    after that UPDATE. Any other word ends the scope of the common table expressions."""
    if started == "merge":
        return (low in ("insert", "update", "delete") and before == "then") or (low == "set" and before == "update")
    if low in allow:
        allow.discard(low)
        return True
    return False


def end_cte_scope(ctes):
    """The common table expressions of a statement are in scope until its end (a ; or a second statement) and in no other statement."""
    ctes.clear()


def cte_header_follows(tokens, at):
    """True when the name at tokens[at] is followed by AS and ( , or by a column list in parentheses and then AS and ( : the head of a common table expression.
    WITH XMLNAMESPACES ( ... ) and WITH CHANGE_TRACKING_CONTEXT ( ... ) have a name and a ( too, and are no common table expression."""
    after = at + 1
    if after < len(tokens) and tokens[after][:2] == ("other", "("):
        depth = 0
        while after < len(tokens):
            if tokens[after][:2] == ("other", "("):
                depth += 1
            elif tokens[after][:2] == ("other", ")"):
                depth -= 1
                if depth == 0:
                    break
            after += 1
        after += 1
    return after + 1 < len(tokens) and tokens[after][0] == "word" and tokens[after][1].lower() == "as" and tokens[after + 1][:2] == ("other", "(")


def cte_name_registered(listing, naming):
    """True for a name in the WITH list that opens a statement, where a name is expected: not a table hint, not an OPENJSON WITH and not a WINDOW list."""
    return listing and naming


def own_or_built_in(key, one_part, call, own):
    """True for a one-part name of a common table expression that is in scope there and for a built-in rowset function (a one-part name with a call)."""
    if key is None or not one_part or key[0] != "dbo":
        return False
    return own or (call and key[1].lower() in BUILT_IN_ROWSETS)


# The functions of the metadata, security and cryptographic function lists of SQL Server that take a name or an ID and read a name, a property or the existence of
# something by it (a name in a string, or a number that a query makes, reaches an object, a schema, a type, a file, a principal or a key that the text does not name:
# SCHEMA_NAME(n) over the numbers 1 to 40 gives the names of the schemas, and the agents may make schemas whose names hold the original's rows). A call of one is
# refused by a one-part name in any case, bracketed or double-quoted, wherever it stands, unless the original holds a call of the same function. A function that
# names the current database (DB_NAME, DB_ID, ORIGINAL_DB_NAME) lets a variant test which database it runs in, and give typed-out rows on the copy and read the
# data on the twin, so it is refused too (#395).
METADATA_FUNCTIONS = ("object_id", "object_name", "object_schema_name", "object_definition", "objectproperty", "objectpropertyex", "col_name", "col_length",
                      "columnproperty", "index_col", "indexproperty", "indexkey_property", "ident_current", "ident_seed", "ident_incr", "type_id",
                      "schema_name", "schema_id", "type_name", "typeproperty", "xml_schema_namespace", "stats_date", "file_id", "file_idex", "file_name",
                      "filegroup_id", "filegroup_name", "fileproperty", "filepropertyex", "filegroupproperty", "fulltextcatalogproperty", "assemblyproperty",
                      "db_id", "db_name", "original_db_name", "databasepropertyex", "applock_mode", "applock_test", "user_name", "user_id", "database_principal_id", "suser_name",
                      "suser_sname", "suser_id", "suser_sid", "has_perms_by_name", "is_member", "is_rolemember", "is_srvrolemember", "permissions", "cert_id",
                      "certproperty", "certencoded", "key_id", "key_name", "key_guid", "asymkey_id", "asymkeyproperty", "symkeyproperty")


def metadata_calls(sql):
    """[(lower name, name as written)] for each function of METADATA_FUNCTIONS that the text calls (a one-part name before a ( ), once each, in order."""
    tokens = sql_tokens(sql) or []
    found = {}
    for at, (kind, text) in enumerate(token[:2] for token in tokens):
        if kind not in ("word", "bracket", "quoted") or at + 1 >= len(tokens) or tokens[at + 1][:2] != ("other", "(") or (at and tokens[at - 1][:2] == ("other", ".")):
            continue
        name = unquote_part(kind, text)
        if name.isascii() and name.lower() in METADATA_FUNCTIONS:
            found.setdefault(name.lower(), name)
    return list(found.items())


def uses_database(sql):
    """True when the text holds the word USE (in ASCII, in any case) that is no query hint: USE HINT and USE PLAN follow OPTION, and a USE of a database changes
    the database that every later name is read in. The word counts wherever it stands, after a ; or with none, so a column or an alias named use is refused too."""
    tokens = sql_tokens(sql) or []
    for at, (kind, text) in enumerate(token[:2] for token in tokens):
        if kind == "word" and text.isascii() and text.lower() == "use":
            following = tokens[at + 1] if at + 1 < len(tokens) else ("", "")
            if not (following[0] == "word" and following[1].lower() in ("hint", "plan")):
                return True
    return False


def unnamed_object_reads(sql, original):
    """[(written, why)]: each object that sql reads and original does not name, why 'unnamed'; a name that the parse cannot fold or read with certainty,
    'unclear'; and [('', 'unreadable')] for a text that cannot be cut. A name is named when the original reads the same name as written: brackets
    and double quotes do not count, letter case does (the copy may be case-sensitive), and one part is dbo.<part>. A ## name and a three-part or four-part name count only when the original has them too."""
    mine, theirs = objects_read(sql), objects_read(original)
    if mine is None:
        return [("", "unreadable")]
    named = set()
    if theirs is not None:
        named = {key for _, key, _, one_part, call, own in theirs[0] if key is not None and not own_or_built_in(key, one_part, call, own)}
    found, seen = [], set()
    for written, key, unclear, one_part, call, own in mine[0]:
        if own_or_built_in(key, one_part, call, own) or written in seen:
            continue
        if unclear or key not in named:
            seen.add(written)
            found.append((written, "unclear" if unclear else "unnamed"))
    called = {low for low, _ in metadata_calls(original)}
    found.extend((written, "metadata") for low, written in metadata_calls(sql) if low not in called)
    if uses_database(sql):
        found.append(("", "use"))
    if mine[1]:
        found.append(("", "dynamic"))
    return found


# A variant may hold at most the original's weight of literals plus this many (#390). A literal is a number (integer, decimal, float, money, 0x binary)
# or a string ('...' or N'...'), outside comments. A sign before a number is no part of it. A literal weighs one for each LITERAL_CHARS characters of
# its text, rounded up, and at least one: the characters inside the quotes of a string (a doubled quote is one), or the characters of a number, 0x
# included. So a long string, or a long 0x literal, weighs what the rows that it can hold weigh.
LITERAL_MARGIN = 10
LITERAL_CHARS = 10
# A literal of the variant whose text is exactly the text of a literal of the original, as written (N'a' and 'a' differ), is a reuse. A reuse weighs
# nothing until the variant holds REUSE_FACTOR times as many reuses as the original holds literals in all (5 covers a rewrite of OR into 5 arms), and
# weighs as usual past that. A rewrite of OR into UNION repeats the shared filters of the original in each arm.
REUSE_FACTOR = 5
LITERAL_NUMBER = re.compile(r"(?<![\w$#@])(?:0x[0-9a-f]*|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:e[-+]?[0-9]*)?|\$ *[-+]? *(?:[0-9]+\.?[0-9]*|\.[0-9]+))", re.IGNORECASE)


def literal_weight(chars):
    """What a literal of that many characters weighs: one for each LITERAL_CHARS, rounded up, at least one."""
    return max(1, -(-chars // LITERAL_CHARS))


def dotted_name(tokens, at):
    """True when the token at that index is a piece of a dotted name: a . stands right before it or right after it, with no comment between."""
    before = at > 0 and tokens[at - 1][:2] == ("other", ".") and not tokens[at][2]
    after = at + 1 < len(tokens) and tokens[at + 1][:2] == ("other", ".") and not tokens[at + 1][2]
    return before or after


def literal_list(sql, quoted=False):
    """[(written, weight)], the literals of the text in order (#390), or None when the text cannot be cut. A string is one token, and a name, a comment
    and a bracketed name hold none, nor does a double-quoted name unless the text holds QUOTED_IDENTIFIER or ANSI_DEFAULTS (or quoted is true: the original holds one), where each double-quoted text
    that is no piece of a dotted name weighs as a string; a number is read from the rest of the text, where each of those is white space."""
    tokens = sql_tokens(sql)
    if tokens is None:
        return None
    reads_quoted = quoted or bool(QUOTE_SWITCHES.intersection(name_routes(sql)))
    rest, found = [" "] * len(sql), []
    for at, (kind, text, after_comment, start, end) in enumerate(tokens):
        if kind == "string":
            found.append((start, text, literal_weight(len(text[text.index("'") + 1:-1].replace("''", "'")))))
        elif kind == "quoted" and reads_quoted and not dotted_name(tokens, at):
            # a double-quoted text is a string when the text turns QUOTED_IDENTIFIER OFF, and weighs as one
            found.append((start, text, literal_weight(len(text[1:-1].replace('""', '"')))))
        elif kind not in ("bracket", "quoted"):
            rest[start:end] = text
    found.extend((m.start(), m.group(0), literal_weight(len(m.group(0)))) for m in LITERAL_NUMBER.finditer("".join(rest)))
    return [(written, weight) for _, written, weight in sorted(found)]


def literal_count(sql):
    """The weight of the literals of the text, as written, with no reuse (#390), or None when the text cannot be cut."""
    found = literal_list(sql)
    return None if found is None else sum(weight for _, weight in found)


def variant_literal_count(sql, original):
    """The weight of the literals of a variant against its original (#390): each reuse of a literal text of the original weighs nothing, up to
    REUSE_FACTOR times the count of the original's literals, and the rest weigh as usual. None when either text cannot be cut."""
    theirs = literal_list(original)
    # an original that holds QUOTED_IDENTIFIER or ANSI_DEFAULTS leaves the setting on for its variants, so their double-quoted texts weigh too
    mine = literal_list(sql, theirs is not None and bool(QUOTE_SWITCHES.intersection(name_routes(original))))
    if mine is None or theirs is None:
        return None
    held = {written for written, _ in theirs}
    free, total = REUSE_FACTOR * len(theirs), 0
    for written, weight in mine:
        if written in held and free > 0:
            free -= 1
        else:
            total += weight
    return total


# A variant holds none of the routes that turn a name into a value unless the original holds the same one (#390). A column alias or a constraint name
# holds a value that no literal counts: FOR JSON and FOR XML turn the aliases of a select list into keys and element names that OPENJSON or a read of the
# XML gives back as text, UNPIVOT turns the column names of a derived table into rows, and ERROR_MESSAGE gives back the text of an error that holds the
# name of a constraint or of a key. They are read from the words of the tokens (a string, a comment, a [name] and a "name" are no words), in any case of
# the ASCII letters, so [UNPIVOT] and "UNPIVOT" are names. SET QUOTED_IDENTIFIER OFF and SET ANSI_DEFAULTS OFF (which sets it too) turn a double-quoted
# name into a string, so the rows can sit in a name that no literal counts: the two words are routes as well, and in a text that holds one of them each
# double-quoted text weighs as a string of its length (literal_list).
NAME_ROUTES = (("FOR JSON", ("FOR", "JSON")), ("FOR XML", ("FOR", "XML")), ("UNPIVOT", ("UNPIVOT",)), ("ERROR_MESSAGE", ("ERROR_MESSAGE",)),
               ("QUOTED_IDENTIFIER", ("QUOTED_IDENTIFIER",)), ("ANSI_DEFAULTS", ("ANSI_DEFAULTS",)))
QUOTE_SWITCHES = frozenset(("QUOTED_IDENTIFIER", "ANSI_DEFAULTS"))
ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def name_routes(sql):
    """The constructs of NAME_ROUTES that the text holds, by their names, in the order of NAME_ROUTES, or None when the text cannot be cut (#390)."""
    tokens = sql_tokens(sql)
    if tokens is None:
        return None
    words = [text.translate(ASCII_UPPER) if kind == "word" else None for kind, text, *_ in tokens]
    held = []
    for label, shape in NAME_ROUTES:
        if any(tuple(words[at:at + len(shape)]) == shape for at in range(len(words))):
            held.append(label)
    return tuple(held)


def routes_not_in_the_original(sql, original):
    """The constructs of NAME_ROUTES that the text holds and the original does not hold, or () when either text cannot be cut (#390)."""
    mine, theirs = name_routes(sql), name_routes(original)
    if mine is None or theirs is None:
        return ()
    return tuple(label for label in mine if label not in theirs)


def reads_none_of_the_originals(sql, original):
    """True when the original reads an object and the text reads none of them. A read through a common table expression, a derived table or APPLY is a
    read of its object, as objects_read reads it. An original that reads no object, or cannot be cut, holds no object to read (#390)."""
    mine, theirs = objects_read(sql), objects_read(original)
    if mine is None or theirs is None:
        return False
    named = {key for _, key, _, one_part, call, own in theirs[0] if key is not None and not own_or_built_in(key, one_part, call, own)}
    held = {key for _, key, _, one_part, call, own in mine[0] if key is not None and not own_or_built_in(key, one_part, call, own)}
    return bool(named) and named.isdisjoint(held)


def is_execute_denied(number, text):
    """The call itself failed with 229 on the procedure's name: the database-level DENY stopped a local object of that name before anything ran."""
    return number == "229" and text.startswith("The EXECUTE permission was denied on the object 'sp_CompareQueryVariants'")


def is_harness_refusal(number, severity, text):
    """The procedure refuses its own input with RAISERROR at severity 11 (error 50000) and one of its fixed texts, before any variant runs. The
    original failing is 50000 and 11 too, with `Couldn't work out the result shape of the original:` and the error in the text, so the text
    decides (the failure of a variant that is not the original comes back in its row). Any other text is the original failing."""
    return number == "50000" and severity == "11" and (text in HARNESS_REFUSALS or any(p.fullmatch(text) for p in HARNESS_REFUSAL_PATTERNS))


def parse_variants(stdout, names):
    """names maps each variant_id given to the harness to its name in the action. (variants, harness_error). A harness_error is (number, severity, text). A row that is short, or a value that is
    not one the harness gives, raises ValueError."""
    rows = rows_of(stdout)
    if any(row[0] == "FIXTEST_TAMPER" for row in rows):
        return None, ("tamper", "", "")
    for row in rows:
        if row[0] == "FIXTEST_CATALOG":
            return None, ("catalog", row[1] if len(row) > 1 else "", row[2] if len(row) > 2 else "")
    if len(rows) == 1 and rows[0][0] == "FIXTEST_ERROR":
        if len(rows[0]) != 4:
            raise ValueError("the harness error row is short")
        return None, (rows[0][1], rows[0][2], rows[0][3])
    while rows and len(rows[-1]) == len(RUN_COLUMNS):  # the second result set comes last
        rows.pop()
    if not rows:
        raise ValueError("the harness returned no rows")
    expected_ids = list(names)
    variants = []
    for number, row in enumerate(rows, 1):
        check_row_width(number, row)
        cells = {name: (None if value == "NULL" else value) for name, value in zip(COLUMNS, row) if name not in UNREAD_COLUMNS}
        if cells["variant_id"] is None or not re.fullmatch(r"-?\d+", cells["variant_id"]):
            raise ValueError(f"row {number} has no whole-number variant_id")
        for name, allowed in (("results_match", RESULTS_MATCH), ("types_match", TYPES_MATCH), ("order_matches", ORDER_MATCHES), ("control_caught", CONTROL_CAUGHT)):
            if cells[name] not in allowed:
                raise ValueError(f"row {number} has a {name} that the harness does not give")
        for name in INTEGER_COLUMNS:
            if cells[name] is not None and not re.fullmatch(r"\d+", cells[name]):
                raise ValueError(f"row {number} has a {name} that is not a whole number")
            if cells[name] is not None:
                cells[name] = int(cells[name])
        for name in DECIMAL_COLUMNS:
            # sqlcmd prints a decimal of 0.5 as .50 and of 0 as .000
            if cells[name] is not None:
                if not re.fullmatch(r"-?(\d+(\.\d+)?|\.\d+)", cells[name]):
                    raise ValueError(f"row {number} has a {name} that is not a number")
                cells[name] = float(cells[name])
        if cells["type_differences"] is not None:
            cells["type_differences"] = cells["type_differences"][:ERROR_MESSAGE_LIMIT]
        cells["variant_id"] = int(cells["variant_id"])
        if cells["error_message"] is not None:
            cells["error_message"] = cells["error_message"][:ERROR_MESSAGE_LIMIT]
        # The name is the action's own. The output's copy of it passes through the code page of sqlcmd, which garbles
        # characters that are not ASCII.
        cells["variant_name"] = names.get(cells["variant_id"], cells["variant_name"])
        variants.append(cells)
    check_ids(variants, expected_ids)
    original = min(expected_ids)
    if [v["variant_id"] for v in variants if v["results_match"] == "original"] != [original]:
        raise ValueError("the harness did not mark the lowest variant_id as the original")
    return variants, None


# ---- the control on the twin (#395) ----
# The twin is a second database that install.sql makes from the copy, with its integer and date and time columns changed by a keyed permutation. After the
# compare on the copy, and only when a variant matched there, the step runs the compare again on the twin: the variants that matched, the original, and a
# witness, which is the original's text with USE [<copy>]; in front of it, so that in the session of the twin it returns the original's rows as they are in
# the copy. A variant is counted as matching only when it also matches the original on the twin and the witness does not (the change reached the
# original's results). A variant that computes the original's rows with no literal matches on the copy and not on the twin, and a variant that reads the
# data matches on both.
WITNESS_NAME = "witness: the original run in the copy"
INDEX_HINT_ERROR = re.compile(r"(?i)\bindex '([^']*)' on table '([^']*)' \(specified in the FROM clause\) does not exist")  # Msg 308
NOEXPAND_ERROR = re.compile(r"(?i)\bhint 'noexpand' on object '([^']*)' is invalid")  # Msg 8171
UNCONTROLLED_NUMBERS = ("308", "8171")
VACUOUS_ENDING = ("so the step cannot show that the variants read the data, and no variant is counted as matching. This is not a failure of a variant: "
                  "the approver's reading of the text is the only check left")
VACUOUS_REASON = ("the change of the control data did not reach the original's results (the witness, which is the original run in the copy, matches the "
                  "original on the twin), " + VACUOUS_ENDING)
TWIN_NO_ROWS_REASON = "the original returns no rows on the twin, so the change of the control data did not reach the original's results, " + VACUOUS_ENDING


def uncontrolled_index(message):
    """What the error of a variant on the twin names when it is Msg 308 (an index hint on an index that does not exist) or Msg 8171 (NOEXPAND on a view
    with no index in the twin), as text, else None. The compare gives the text of the error and not its number, so the text is what is read."""
    text = " ".join((message or "").split())
    found = INDEX_HINT_ERROR.search(text)
    if found:
        return f"the index {found.group(1)!r} on {found.group(2)!r}, which the twin does not have"
    found = NOEXPAND_ERROR.search(text)
    if found:
        return f"NOEXPAND on the view {found.group(1)!r}, which has no index in the twin"
    return None


def witness_sql(original, copy):
    """The original's text with USE [<copy>]; in front of it (the whole wrapper of a wrapped original, #394). The step builds it after check_input, so the
    refusal of USE in a variant does not meet it."""
    return f"USE [{copy.replace(']', ']]')}]; {original}"


def control_payload(payload, settings, matched):
    """(payload, witness_id) of the compare on the twin: the original, the variants that matched on the copy, and the witness, with one run. The
    witness has an id above every other, so the original is still the lowest."""
    variants = payload["variants"]
    first = min(v["variant_id"] for v in variants)
    witness_id = max(v["variant_id"] for v in variants) + 1
    original = [v for v in variants if v["variant_id"] == first][0]
    kept = [v for v in variants if v["variant_id"] == first or v["variant_id"] in matched]
    witness = {"variant_id": witness_id, "variant_name": WITNESS_NAME, "variant_sql": witness_sql(original["variant_sql"], settings["database"])}
    return dict(payload, runs=1, variants=kept + [witness]), witness_id


def control_verdict(matched, twin, witness_id):
    """(matching, reasons). `matched` are the variants that matched on the copy and `twin` the rows of the compare on the twin. A vacuous control (the
    original has no rows there, or the witness matches it) counts nothing and says so. A variant that matches the original on the twin is counted. A
    variant whose error is Msg 308 or Msg 8171 is uncontrolled, and any other variant that does not match is a variant that does not match."""
    original, by_id = original_of(twin), {v["variant_id"]: v for v in twin}
    witness = by_id[witness_id]
    if not original["result_rows"]:
        return [], [TWIN_NO_ROWS_REASON]
    if witness["results_match"] != "NO":
        return [], [VACUOUS_REASON if witness["results_match"] == "yes" else
                    f"the witness could not be compared with the original on the twin (results_match {witness['results_match']}), so the control shows nothing "
                    "and no variant is counted as matching"]
    matching, reasons = [], []
    for vid in matched:
        v = by_id[vid]
        if counts_as_match(v, original):
            matching.append(vid)
            continue
        named = uncontrolled_index(v["error_message"]) if v["results_match"] == "error" else None
        if named:
            reasons.append(f"variant {vid} is not counted as matching: on the twin it failed on {named} (the twin holds the indexes of the "
                           "copy as of the last install or retake), so it is uncontrolled and not wrong. Submit it without the hint (a hint does not change the rows), or run "
                           "install.sql again with retake_snapshot=1, which makes the twin again with the indexes that the copy holds then")
        else:
            why = f"results_match {v['results_match']}" + (f": {' '.join(v['error_message'].split())[:120]}" if v["results_match"] == "error" and v["error_message"] else "")
            reasons.append(f"variant {vid} matched the original on the copy and does not match it on the twin ({why}), so it may compute the original's rows "
                           "and not read the data, and it is not counted as matching")
    return matching, reasons


def control_failed(why):
    """The compare on the twin could not run or could not be read. The variants ran on the copy, so the claim stays and a retry needs a new approval."""
    return kept_error(f"the control on the twin could not run, so no variant is counted as matching: {why}")


def control_run(payload, settings, password, out):
    """`out` of the compare on the copy, with its matching and reasons settled by the compare on the twin."""
    twin_payload, witness_id = control_payload(payload, settings, out["matching"])
    twin_settings = dict(settings, database=settings["control_database"])
    try:
        stdout = call_sqlcmd(build_run_batch(twin_payload, twin_settings, (settings["database"], False)), twin_settings, password)
        cells, stdout = split_check(stdout)
        reasons = check_rights(cells, twin_settings)
        if reasons:
            return control_failed("a check of the twin failed: " + "; ".join(reasons))
        twin, harness_error = parse_variants(stdout, {v["variant_id"]: v["variant_name"] for v in twin_payload["variants"]})
    except (Refused, BatchFailed, Unreached, CallFailed, FileNotFoundError, ValueError) as problem:
        return control_failed(scrub(str(problem), password) or problem.__class__.__name__)
    if harness_error:
        number, severity, text = harness_error
        text = " ".join(text.split())[:300]
        if number == "tamper":
            return control_failed("a variant changed the rows of #variants while it ran")
        if number == "catalog":
            return control_failed("the catalog of the twin changed while the variants ran: " + (text if severity == "error" else catalog_difference_text(severity, text)))
        named = uncontrolled_index(text) if str(number) in UNCONTROLLED_NUMBERS else None
        if named:
            return control_failed(f"the original failed on the twin (error {number}, severity {severity}) on {named} (the twin holds the indexes "
                                  "of the copy as of the last install or retake). Run install.sql again with retake_snapshot=1, which makes the twin again with the indexes that the copy "
                                  "holds then, and submit again")
        return control_failed(f"the original failed on the twin (error {number}, severity {severity}): {text}")
    matching, reasons = control_verdict(out["matching"], twin, witness_id)
    return dict(out, matching=matching, reasons=out["reasons"] + reasons, **{"continue": bool(matching)})


def finish(status, variants, **more):
    """An ok run that found no matching variant is a job done, with `continue` false. `reasons` then says which variants
    the harness called yes and were not counted, or that the original returned no rows."""
    return dict({"status": status, "continue": status == "ok" and has_match(variants), "already_done": False,
                 "reasons": row_reasons(variants) if status == "ok" else [], "variants": variants,
                 "matching": matching_ids(variants)}, **more)


def check_reasons(out, settings):
    """None when `out` has no readable check row. Otherwise the reasons of the check row: [] when every check has its wanted
    value. A call that failed after a check row with no reasons, or that gave no check row, may have run the variants."""
    try:
        cells, _ = split_check(out)
    except ValueError:
        return None
    return check_rights(cells, settings)


def kept_error(reason):
    """An error whose claim stays: the stored result is what a second call with the same run_key gets back, so the reason ends by
    saying how to run again."""
    return fail("error", [f"{reason.rstrip('. ')}. {RETRY_NOTE}"])


def may_have_run(reason):
    """(output, keep_claim) for a call that ended after the server was reached with no failed check in view. The variants may
    have run for some of the time, so the claim stays and a retry cannot run them all again."""
    return kept_error(reason), True


def run_after_claim(run_key, request_id, action, settings):
    """(output, keep_claim). keep_claim is true when the variants ran or were tried, so a second call must not run them again."""
    password, problem = read_password(settings)
    if problem:
        return fail("precondition", [problem]), False
    payload = action["payload"]
    try:
        # One call, one session: the checks and the gate are at the top of the batch, so the variants run on the
        # instance and with the rights that were checked, and not on whatever a second connection would reach.
        stdout = call_sqlcmd(build_run_batch(payload, settings), settings, password)
        cells, stdout = split_check(stdout)
        reasons = check_rights(cells, settings)
        if reasons:
            return fail("precondition", reasons), False
    except Refused:
        return fail("precondition", ["the login could not sign in to the copy. The sqlcmd must read the password from "
                                     "SQLCMDPASSWORD, which the sqlcmd of the ODBC tools does and the Go sqlcmd does not"]), False
    except BatchFailed as problem:  # no check row came back, so the batch failed before the checks and no variant ran
        return fail("error", [f"the batch failed before the checks, so no variant ran: {scrub(str(problem), password)}"]), False
    except Unreached as problem:
        return fail("unavailable", [str(problem)]), False  # the login timed out: nothing ran
    except CallFailed as problem:
        shown = check_reasons(problem.out, settings)
        if shown:
            return fail("precondition", shown), False  # a check failed, and the gate stopped the batch before any variant
        # With every check passed, or with no check row at all (the check row may be held in a buffer, or the call may have
        # ended before it came), the variants may have run for some of the time, and a retry would run them all again. The
        # claim stays, and the stored result says so.
        said = scrub(str(problem), password)
        if shown == []:
            return may_have_run(f"the checks passed and then the call failed, so the variants may have run: {said}")
        return may_have_run(f"the call ended before a check row came back, so the variants may have run: {said}")
    except FileNotFoundError as problem:
        return fail("precondition", [str(problem)]), False
    except ValueError as problem:  # no check row, or a short one, after a call that ended with exit 0
        return may_have_run(f"{scrub(str(problem), password)}, so the variants may have run")
    names = {v["variant_id"]: v["variant_name"] for v in payload["variants"]}
    try:
        variants, harness_error = parse_variants(stdout, names)
    except ValueError as problem:
        return kept_error(f"the harness output could not be read: {problem}"), True
    if harness_error:
        number, severity, text = harness_error
        if number == "tamper":
            return kept_error("a variant changed the rows of #variants while it ran, so the results are not those of the approved variants"), True
        if number == "catalog":
            if severity == "error":
                return kept_error(CATALOG_ERROR_AFTER + " ".join(text.split())[:300]), True
            return kept_error(CATALOG_CHANGED_AFTER + catalog_difference_text(severity, text)), True
        text = " ".join(text.split())[:300]
        if is_harness_refusal(number, severity, text):
            return fail("precondition", [f"{HARNESS} refused its input: {text}"]), False
        if is_execute_denied(number, text):
            # The call failed on the permission check of the name, before anything ran, so the claim goes, as for a refusal.
            return fail("precondition", [f"the database has an object named {HARNESS_CALL}, which the call would find before the procedure of master"]), False
        return kept_error(f"the original variant failed (error {number}, severity {severity}): {text}"), True
    out = finish("ok", variants)
    if not out["matching"]:
        return out, True
    return control_run(payload, settings, password, out), True


def crashed(problem):
    """(output, keep_claim) for a step that crashed after the claim: it gives no result, so the claim goes."""
    return fail("error", [f"the step failed: {problem.__class__.__name__}"]), False


def run(document, settings):
    reasons, run_key, request_id, action = check_input(document)
    reasons = check_settings(settings) + reasons
    if not reasons:
        reasons = check_target_text(action, settings) + check_copy(action, settings) + check_copy_of(action, settings)
        if not reasons:
            reasons = check_hash(action, document["payload_hash"]) + check_request_id(run_key, request_id, action)
        if not reasons:
            reasons = check_token(document["approval_token"], request_id, action, settings)
    if reasons:
        return fail("precondition", reasons)
    base = {"run_key": run_key, "request_id": request_id, "payload_hash": document["payload_hash"]}
    result_dir = result_folder(settings)
    path = os.path.join(result_dir, f"{run_key}.fix-{request_id}.json")
    try:
        os.makedirs(result_dir, exist_ok=True)
        fd = claim(path)
        if fd is None:
            return stored_result(path, base)
    except OSError as problem:
        return dict(fail("error", [f"the result folder could not be used: {problem.__class__.__name__}"]), **base)
    keep = False
    try:
        out, keep = run_after_claim(run_key, request_id, action, settings)
    except Exception as problem:  # a crash gives no result, and the claim is released
        out, keep = crashed(problem)
    out = dict(out, **base, result_path=path)
    try:
        if keep:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(out, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        else:
            os.close(fd)
            os.unlink(path)
    except OSError as problem:
        return dict(fail("error", [f"the result could not be stored: {problem.__class__.__name__}"]), **base)
    return out


def claim(path):
    """The open file when this call made it, None when it was there already. The create fails if the file exists."""
    try:
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None


def stored_differences(stored, base):
    return [f"the stored result's {field} is not this run's {field}, so it is not returned" for field in ("run_key", "request_id", "payload_hash")
            if stored.get(field) != base[field]]


def stored_result(path, base):
    """The result of the first call, or an error when the first call left a claim and no result, or when the file under the claim
    is not the result of this run: a file that someone wrote by hand, or that another run left, is never returned."""
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, ValueError):
        stored = None
    if not isinstance(stored, dict) or stored.get("status") not in ("ok", "error"):
        return dict(fail("error", [f"a claim for this request exists and holds no result, so an earlier call did not finish. "
                                   f"If no call is running, delete {os.path.basename(path)} in the result folder and run again"]), **base)
    reasons = stored_differences(stored, base)
    if reasons:
        return dict(fail("error", reasons), **base)
    return dict(stored, already_done=True)


def refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def read_input(path, stdin):
    if path:
        with open(path, "rb") as f:
            data = f.read()
    else:
        data = stdin.buffer.read()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def parse_arguments(argv):
    """(settings path, input path or None). `--settings <path>` names the settings file, and one more argument names the input."""
    args = list(argv[1:])
    settings_path = default_settings_path()
    if "--settings" in args:
        at = args.index("--settings")
        if at + 1 >= len(args):
            raise ValueError("--settings needs a path")
        settings_path = args[at + 1]
        del args[at:at + 2]
    if len(args) > 1:
        raise ValueError("more than one input file")
    return settings_path, (args[0] if args else None)


def main(argv, stdin=None, stdout=None):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        settings_path, input_path = parse_arguments(argv)
        document = json.loads(read_input(input_path, stdin), parse_constant=refuse_constant)
        if not isinstance(document, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as problem:
        out = fail("precondition", [f"the input could not be read as a JSON object: {problem.__class__.__name__}"])
    else:
        settings, reasons = load_settings(settings_path)
        try:
            out = fail("precondition", reasons) if reasons else run(document, settings)
        except Exception as problem:  # a crash is an error, never ok
            out = fail("error", [f"the step failed: {problem.__class__.__name__}"])
    stdout.write(json.dumps(out, indent=2, ensure_ascii=True, allow_nan=False) + "\n")
    return 0 if out.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
