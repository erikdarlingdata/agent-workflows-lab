/*
Copyright 2026 Darling Data, LLC

quoted-identifier-check test. Run it after install.sql, in the test database:

    sqlcmd -S <server> -d AgentWorkflowsLab -E -b -i components/quoted-identifier-check/install.sql -i components/quoted-identifier-check/test.sql

It refuses any database not named AgentWorkflowsLab. It makes the schema
qi_check_test, one database DDL trigger, qi_check_test_ddl, and one user without
a login, qi_check_reader, and drops them all at the start and at the end; the
later cases make and drop their own schemas, and case 12 two views and a
synonym in dbo and a second database DDL trigger, qi_check_test_syn_ddl, and
case 14 a second database, qi_check_test_far_db, a third database DDL trigger,
qi_check_test_far_trg, and the type qi_check_test_far.ty, which it drops after
a pass and after a failure. The account that runs it needs db_owner in the test
database, and CREATE DATABASE for case 14; where the server refuses CREATE
DATABASE, case 14 prints a line starting SKIP that says it did not run and why,
and the last line starts NOT ALL CASES RAN.

Each case raises an error from 51001 to 51099 when it fails, and the last line
says ALL CASES PASSED. As a caller with the setting ON, the test runs every
module but four, a view through a module that reads it: it never runs
p_encrypted in cases 5 and 9, p_reads_other in case 10 or p_reads_srv in case
12 (the only reader of the synonym s_srv). So the test shows, for each module
it runs, whether it really fails with 1934 (4429 for p_cycle, whose views read
each other, and another error for p_syn_syn in case 14, whose far synonym is
for a synonym, a chain the server refuses) or really runs. In case 14 it also
fires the database trigger that writes a far view name, with CREATE TYPE. Case
15 runs the extended procedure master.dbo.xp_msver, which public may run, from
two modules saved OFF, and case 16 a module saved OFF that reads a view named
xp_msver in this database, and one that runs master..xp_msver through a
synonym.
*/

SET NOCOUNT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

IF DB_NAME() <> N'AgentWorkflowsLab'
BEGIN
    RAISERROR(N'test.sql: run this only in the database AgentWorkflowsLab.', 16, 1);
    SET NOEXEC ON;
END;
GO

/* Remove what an earlier run left */
IF EXISTS
(
    SELECT
        1/0
    FROM sys.triggers AS t
    WHERE t.name = N'qi_check_test_ddl'
    AND   t.parent_class = 0
)
BEGIN
    DROP TRIGGER qi_check_test_ddl ON DATABASE;
END;

IF EXISTS
(
    SELECT
        1/0
    FROM sys.triggers AS t
    WHERE t.name = N'qi_check_test_syn_ddl'
    AND   t.parent_class = 0
)
BEGIN
    DROP TRIGGER qi_check_test_syn_ddl ON DATABASE;
END;

IF TYPE_ID(N'qi_check_test_syn.t_fire') IS NOT NULL
BEGIN
    DROP TYPE qi_check_test_syn.t_fire;
END;

IF EXISTS
(
    SELECT
        1/0
    FROM sys.triggers AS t
    WHERE t.name = N'qi_check_test_far_trg'
    AND   t.parent_class = 0
)
BEGIN
    DROP TRIGGER qi_check_test_far_trg ON DATABASE;
END;

IF TYPE_ID(N'qi_check_test_far.ty') IS NOT NULL
BEGIN
    DROP TYPE qi_check_test_far.ty;
END;

DECLARE
    @sql nvarchar(max) = N'';

SELECT
    @sql +=
        N'DROP ' +
        CASE o.type
            WHEN 'P' THEN N'PROCEDURE '
            WHEN 'V' THEN N'VIEW '
            WHEN 'SN' THEN N'SYNONYM '
            WHEN 'U' THEN N'TABLE '
            ELSE N'FUNCTION '
        END +
        QUOTENAME(s.name) + N'.' + QUOTENAME(o.name) + N'; '
FROM sys.objects AS o
JOIN sys.schemas AS s
  ON s.schema_id = o.schema_id
WHERE s.name IN (N'qi_check_test', N'qi_check_test_enc', N'qi_check_test_via', N'qi_check_test_hid', N'qi_check_test_syn', N'qi_check_test_walk', N'qi_check_test_far', N'qi_check_test_far_ok', N'qi_check_test_xp', N'qi_check_test_xp_v')
AND   o.type IN ('P', 'V', 'SN', 'FN', 'TF', 'IF', 'U');

EXECUTE sys.sp_executesql
    @sql;

IF SCHEMA_ID(N'qi_check_test_xp') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_xp;
END;

IF SCHEMA_ID(N'qi_check_test_xp_v') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_xp_v;
END;

IF SCHEMA_ID(N'qi_check_test_far') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_far;
END;

IF SCHEMA_ID(N'qi_check_test_far_ok') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_far_ok;
END;

IF DB_ID(N'qi_check_test_far_db') IS NOT NULL
BEGIN
    DROP DATABASE qi_check_test_far_db;
END;

IF OBJECT_ID(N'dbo.qi_check_test_syn_v', N'V') IS NOT NULL
BEGIN
    DROP VIEW dbo.qi_check_test_syn_v;
END;

IF OBJECT_ID(N'dbo.qi_check_test_syn_d', N'V') IS NOT NULL
BEGIN
    DROP VIEW dbo.qi_check_test_syn_d;
END;

IF OBJECT_ID(N'dbo.qi_check_test_syn_s', N'SN') IS NOT NULL
BEGIN
    DROP SYNONYM dbo.qi_check_test_syn_s;
END;

IF SCHEMA_ID(N'qi_check_test') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test;
END;

IF SCHEMA_ID(N'qi_check_test_enc') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_enc;
END;

IF SCHEMA_ID(N'qi_check_test_via') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_via;
END;

IF SCHEMA_ID(N'qi_check_test_hid') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_hid;
END;

IF SCHEMA_ID(N'qi_check_test_syn') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_syn;
END;

IF SCHEMA_ID(N'qi_check_test_walk') IS NOT NULL
BEGIN
    DROP SCHEMA qi_check_test_walk;
END;

IF USER_ID(N'qi_check_reader') IS NOT NULL
BEGIN
    DROP USER qi_check_reader;
END;

EXECUTE (N'CREATE SCHEMA qi_check_test AUTHORIZATION dbo;');
GO

/*
A view saved ON that calls a method in the bracketed form .[value]( ;
p_reads_on, saved OFF, reads it, so the walk's match must read that form
*/
CREATE VIEW qi_check_test.v_on AS
SELECT v = CONVERT(xml, N'<a>1</a>').[value]('(/a)[1]', 'integer');
GO

/* The test modules saved with QUOTED_IDENTIFIER OFF, as sqlcmd without -I saves them */
SET QUOTED_IDENTIFIER OFF;
GO
CREATE PROCEDURE qi_check_test.p_value AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.value('(/a)[1]', 'integer');
END;
GO
CREATE PROCEDURE qi_check_test.p_query AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @q xml;
    SELECT @q = @x.query('/a');
END;
GO
CREATE PROCEDURE qi_check_test.p_exist AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @b bit;
    SELECT @b = @x.exist('/a');
END;
GO
CREATE PROCEDURE qi_check_test.p_nodes AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @n bigint;
    SELECT @n = COUNT_BIG(*) FROM @x.nodes('/a') AS n (c);
END;
GO
CREATE PROCEDURE qi_check_test.p_modify AS
BEGIN
    DECLARE @x xml = N'<a>1</a>';
    SET @x.modify('delete /a');
END;
GO
CREATE PROCEDURE qi_check_test.p_bracket AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.[value]('(/a)[1]', 'integer');
END;
GO
CREATE PROCEDURE qi_check_test.p_spaced AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x
        . value ('(/a)[1]', 'integer');
END;
GO
CREATE PROCEDURE qi_check_test.p_dynamic AS
BEGIN
    EXECUTE sys.sp_executesql N'DECLARE @x xml = N''<a>1</a>'', @v integer; SELECT @v = @x.value(''(/a)[1]'', ''integer'');';
END;
GO
CREATE PROCEDURE qi_check_test.p_two AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = n.c.value('.', 'integer') FROM @x.nodes('/a') AS n (c);
END;
GO
CREATE PROCEDURE qi_check_test.p_comment AS
BEGIN
    /* an earlier version called @x.value( here */
    DECLARE @v integer = 1;
END;
GO
CREATE PROCEDURE qi_check_test.p_plain AS
BEGIN
    DECLARE @v integer = 1;
END;
GO
CREATE FUNCTION qi_check_test.f_scalar () RETURNS integer AS
BEGIN
    DECLARE @x xml = N'<a>1</a>';
    RETURN @x.value('(/a)[1]', 'integer');
END;
GO
CREATE FUNCTION qi_check_test.f_table () RETURNS @t table (v integer NULL) AS
BEGIN
    DECLARE @x xml = N'<a>1</a>';
    INSERT @t (v) SELECT @x.value('(/a)[1]', 'integer');
    RETURN;
END;
GO
CREATE VIEW qi_check_test.v_view AS
SELECT v = CONVERT(xml, N'<a>1</a>').value('(/a)[1]', 'integer');
GO
/* Before the database trigger, which makes CREATE SYNONYM fail */
CREATE SYNONYM qi_check_test.s_view FOR qi_check_test.v_view;
GO
CREATE FUNCTION qi_check_test.f_inline () RETURNS table AS
RETURN SELECT v = CONVERT(xml, N'<a>1</a>').value('(/a)[1]', 'integer');
GO
/* Saved OFF with no method of their own: each reads one through a view, an inline function or a synonym */
CREATE PROCEDURE qi_check_test.p_reads_view AS
BEGIN
    DECLARE @v integer;
    SELECT @v = v.v FROM qi_check_test.v_view AS v;
END;
GO
CREATE PROCEDURE qi_check_test.p_reads_inline AS
BEGIN
    DECLARE @v integer;
    SELECT @v = f.v FROM qi_check_test.f_inline() AS f;
END;
GO
CREATE PROCEDURE qi_check_test.p_reads_syn AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test.s_view AS s;
END;
GO
CREATE VIEW qi_check_test.v_outer AS
SELECT v = vv.v FROM qi_check_test.v_view AS vv;
GO
CREATE PROCEDURE qi_check_test.p_reads_outer AS
BEGIN
    DECLARE @v integer;
    SELECT @v = o.v FROM qi_check_test.v_outer AS o;
END;
GO
CREATE VIEW qi_check_test.v_outer2 AS
SELECT v = vo.v FROM qi_check_test.v_outer AS vo;
GO
CREATE PROCEDURE qi_check_test.p_reads_outer2 AS
BEGIN
    DECLARE @v integer;
    SELECT @v = o.v FROM qi_check_test.v_outer2 AS o;
END;
GO
CREATE PROCEDURE qi_check_test.p_reads_on AS
BEGIN
    DECLARE @v integer;
    SELECT @v = o.v FROM qi_check_test.v_on AS o;
END;
GO
CREATE FUNCTION qi_check_test.f_reads_view () RETURNS @t table (v integer NULL) AS
BEGIN
    INSERT @t (v) SELECT v.v FROM qi_check_test.v_view AS v;
    RETURN;
END;
GO
/* A DML trigger saved OFF */
CREATE TABLE
    qi_check_test.t_rows
(
    id integer NOT NULL
);
GO
CREATE TRIGGER qi_check_test.tr_rows ON qi_check_test.t_rows AFTER INSERT AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.value('(/a)[1]', 'integer');
END;
GO
/*
Built with EXECUTE so that the file has no tab or other control character:
p_spaced_after has a line break, a tab, a vertical tab, a form feed and a
no-break space after the dot, and a line break before the parenthesis;
p_long calls the method after 9000 characters, past any cut at 4000 or 8000.
*/
DECLARE
    @create nvarchar(max) =
        N'CREATE PROCEDURE qi_check_test.p_spaced_after AS BEGIN DECLARE @x xml = N''<a>1</a>'', @v integer; SELECT @v = @x.' +
        NCHAR(13) + NCHAR(10) + NCHAR(9) + NCHAR(11) + NCHAR(12) + NCHAR(160) +
        N'value' + NCHAR(10) + N'(''(/a)[1]'', ''integer''); END;';

EXECUTE (@create);

SET @create =
    N'CREATE PROCEDURE qi_check_test.p_long AS BEGIN /*' +
    REPLICATE(CONVERT(nvarchar(max), N'x'), 9000) +
    N'*/ DECLARE @x xml = N''<a>1</a>'', @v integer; SELECT @v = @x.value(''(/a)[1]'', ''integer''); END;';

EXECUTE (@create);
GO
CREATE TRIGGER qi_check_test_ddl ON DATABASE FOR CREATE_SYNONYM AS
BEGIN
    DECLARE @n sysname = EVENTDATA().value('(/EVENT_INSTANCE/ObjectName)[1]', 'sysname');
    DECLARE @v integer;
    SELECT @v = v.v FROM qi_check_test.v_view AS v;
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
CREATE PROCEDURE qi_check_test.p_on_value AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.value('(/a)[1]', 'integer');
END;
GO

/* The modules that the check must name in the schema, with their methods */
CREATE TABLE
    #expect
(
    name sysname NOT NULL PRIMARY KEY,
    type nvarchar(60) NOT NULL,
    methods nvarchar(200) NOT NULL,
    via nvarchar(400) NOT NULL DEFAULT N'[]'
);

INSERT
    #expect
(
    name,
    type,
    methods,
    via
)
VALUES
    (N'p_reads_view', N'SQL_STORED_PROCEDURE', N'["value"]', N'[{"schema":"qi_check_test","name":"v_view"}]'),
    (N'p_reads_inline', N'SQL_STORED_PROCEDURE', N'["value"]', N'[{"schema":"qi_check_test","name":"f_inline"}]'),
    (N'p_reads_syn', N'SQL_STORED_PROCEDURE', N'["value"]', N'[{"schema":"qi_check_test","name":"v_view"}]'),
    (N'p_reads_outer', N'SQL_STORED_PROCEDURE', N'["value"]', N'[{"schema":"qi_check_test","name":"v_view"}]'),
    (N'p_reads_outer2', N'SQL_STORED_PROCEDURE', N'["value"]', N'[{"schema":"qi_check_test","name":"v_view"}]'),
    (N'p_reads_on', N'SQL_STORED_PROCEDURE', N'["value"]', N'[{"schema":"qi_check_test","name":"v_on"}]'),
    (N'f_reads_view', N'SQL_TABLE_VALUED_FUNCTION', N'["value"]', N'[{"schema":"qi_check_test","name":"v_view"}]'),
    (N'tr_rows', N'SQL_TRIGGER', N'["value"]', N'[]'),
    (N'p_spaced_after', N'SQL_STORED_PROCEDURE', N'["value"]', N'[]'),
    (N'p_long', N'SQL_STORED_PROCEDURE', N'["value"]', N'[]');

INSERT
    #expect
(
    name,
    type,
    methods
)
VALUES
    (N'p_value', N'SQL_STORED_PROCEDURE', N'["value"]'),
    (N'p_query', N'SQL_STORED_PROCEDURE', N'["query"]'),
    (N'p_exist', N'SQL_STORED_PROCEDURE', N'["exist"]'),
    (N'p_nodes', N'SQL_STORED_PROCEDURE', N'["nodes"]'),
    (N'p_modify', N'SQL_STORED_PROCEDURE', N'["modify"]'),
    (N'p_bracket', N'SQL_STORED_PROCEDURE', N'["value"]'),
    (N'p_spaced', N'SQL_STORED_PROCEDURE', N'["value"]'),
    (N'p_dynamic', N'SQL_STORED_PROCEDURE', N'["value"]'),
    (N'p_two', N'SQL_STORED_PROCEDURE', N'["nodes","value"]'),
    (N'p_comment', N'SQL_STORED_PROCEDURE', N'["value"]'),
    (N'f_scalar', N'SQL_SCALAR_FUNCTION', N'["value"]'),
    (N'f_table', N'SQL_TABLE_VALUED_FUNCTION', N'["value"]');
GO

/* Case 1: the check names each module saved OFF that calls a method, and no other */
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISJSON(@j) = 0
OR ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'23'
OR ISNULL(JSON_QUERY(@j, N'$.unread'), N'') <> N'[]'
OR ISNULL(JSON_QUERY(@j, N'$.reasons'), N'') <> N'[]'
BEGIN
    THROW 51001, N'case 1: the status, continue, saved_off, unread or reasons is wrong for the test schema.', 1;
END;

IF EXISTS
(
    SELECT
        m.[schema],
        m.name,
        m.type,
        m.methods,
        m.via
    FROM OPENJSON(@j, N'$.modules')
    WITH
    (
        [schema] sysname N'$.schema',
        name sysname N'$.name',
        type nvarchar(60) N'$.type',
        methods nvarchar(max) N'$.methods' AS JSON,
        via nvarchar(max) N'$.via' AS JSON
    ) AS m
    EXCEPT
    SELECT
        N'qi_check_test',
        e.name,
        e.type,
        e.methods,
        e.via
    FROM #expect AS e
)
OR EXISTS
(
    SELECT
        e.name
    FROM #expect AS e
    EXCEPT
    SELECT
        m.name
    FROM OPENJSON(@j, N'$.modules')
    WITH
    (
        name sysname N'$.name'
    ) AS m
)
BEGIN
    THROW 51002, N'case 1: the modules named are not exactly the expected ones, with their types and methods.', 1;
END;

PRINT N'PASS case 1: the check names the 22 modules saved OFF that call a method, seven of them through a view saved OFF or ON, an inline function, a synonym, a view in a view, a view in a view in a view or from a multi-statement function (named in via), a DML trigger, a call with control characters around it and a call after 9000 characters, and leaves out the view, the inline function, the plain module and the module saved ON.';
GO

/*
Case 2: the ground truth. Each module named in case 1 fails with error 1934 when
a caller with QUOTED_IDENTIFIER ON runs it, apart from two: p_comment, whose
method name is only in a comment, and p_nodes, which only counts the rows of
nodes() and runs. The others run.
*/
DECLARE
    @calls table
(
    name sysname NOT NULL,
    call nvarchar(400) NOT NULL,
    expect integer NOT NULL
);

INSERT
    @calls
(
    name,
    call,
    expect
)
VALUES
    (N'p_value', N'EXECUTE qi_check_test.p_value;', 1934),
    (N'p_query', N'EXECUTE qi_check_test.p_query;', 1934),
    (N'p_exist', N'EXECUTE qi_check_test.p_exist;', 1934),
    (N'p_nodes', N'EXECUTE qi_check_test.p_nodes;', 0),
    (N'p_modify', N'EXECUTE qi_check_test.p_modify;', 1934),
    (N'p_bracket', N'EXECUTE qi_check_test.p_bracket;', 1934),
    (N'p_spaced', N'EXECUTE qi_check_test.p_spaced;', 1934),
    (N'p_dynamic', N'EXECUTE qi_check_test.p_dynamic;', 1934),
    (N'p_two', N'EXECUTE qi_check_test.p_two;', 1934),
    (N'f_scalar', N'DECLARE @v integer = qi_check_test.f_scalar();', 1934),
    (N'f_table', N'DECLARE @v integer; SELECT @v = t.v FROM qi_check_test.f_table() AS t;', 1934),
    (N'qi_check_test_ddl', N'CREATE SYNONYM qi_check_test.s_probe FOR qi_check_test.p_plain;', 1934),
    (N'p_reads_view', N'EXECUTE qi_check_test.p_reads_view;', 1934),
    (N'p_reads_inline', N'EXECUTE qi_check_test.p_reads_inline;', 1934),
    (N'p_reads_syn', N'EXECUTE qi_check_test.p_reads_syn;', 1934),
    (N'p_reads_outer', N'EXECUTE qi_check_test.p_reads_outer;', 1934),
    (N'p_reads_outer2', N'EXECUTE qi_check_test.p_reads_outer2;', 1934),
    (N'p_reads_on', N'EXECUTE qi_check_test.p_reads_on;', 1934),
    (N'f_reads_view', N'DECLARE @v integer; SELECT @v = t.v FROM qi_check_test.f_reads_view() AS t;', 1934),
    (N'tr_rows', N'INSERT qi_check_test.t_rows (id) VALUES (1);', 1934),
    (N'p_spaced_after', N'EXECUTE qi_check_test.p_spaced_after;', 1934),
    (N'p_long', N'EXECUTE qi_check_test.p_long;', 1934),
    (N'v_view, caller OFF', N'SET QUOTED_IDENTIFIER OFF; DECLARE @v integer; SELECT @v = v.v FROM qi_check_test.v_view AS v;', 1934),
    (N'p_comment', N'EXECUTE qi_check_test.p_comment;', 0),
    (N'p_plain', N'EXECUTE qi_check_test.p_plain;', 0),
    (N'p_on_value', N'EXECUTE qi_check_test.p_on_value;', 0),
    (N'v_view', N'DECLARE @v integer; SELECT @v = v.v FROM qi_check_test.v_view AS v;', 0),
    (N'f_inline', N'DECLARE @v integer; SELECT @v = f.v FROM qi_check_test.f_inline() AS f;', 0),
    (N'p_on_value, caller OFF', N'SET QUOTED_IDENTIFIER OFF; EXECUTE qi_check_test.p_on_value;', 0);

DECLARE
    @name sysname,
    @call nvarchar(400),
    @expect integer,
    @got integer,
    @message nvarchar(2048);

DECLARE
    @calls_cursor CURSOR;

SET @calls_cursor =
    CURSOR
    LOCAL
    FAST_FORWARD
FOR
SELECT
    c.name,
    c.call,
    c.expect
FROM @calls AS c;

OPEN @calls_cursor;

FETCH NEXT
FROM @calls_cursor
INTO
    @name,
    @call,
    @expect;

WHILE @@FETCH_STATUS = 0
BEGIN
    SET @got = 0;

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @call;
    END TRY
    BEGIN CATCH
        SET @got = ERROR_NUMBER();
    END CATCH;

    IF @got <> @expect
    BEGIN
        SET @message = CONCAT(N'case 2: ', @name, N' gave error ', @got, N', expected ', @expect, N'.');
        THROW 51003, @message, 1;
    END;

    FETCH NEXT
    FROM @calls_cursor
    INTO
        @name,
        @call,
        @expect;
END;

IF SESSIONPROPERTY('QUOTED_IDENTIFIER') <> 1
BEGIN
    THROW 51004, N'case 2: the caller setting is not ON, so the case did not test what it says.', 1;
END;

PRINT N'PASS case 2: 20 of the 22 modules named, and the database trigger, fail with 1934 for a caller with the setting ON; p_comment, p_nodes and the others run, a module saved ON runs for a caller with it OFF, and the view fails for a caller with it OFF.';
GO

/* Case 3: with no schema, the check reads every schema and the database triggers */
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check;

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISJSON(@j) = 0
OR ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM OPENJSON(@j, N'$.modules')
    WITH
    (
        [schema] nvarchar(128) N'$.schema', /*not sysname: sysname is NOT NULL, so IS NULL on it is folded to false*/
        name sysname N'$.name',
        type nvarchar(60) N'$.type',
        methods nvarchar(max) N'$.methods' AS JSON,
        via nvarchar(max) N'$.via' AS JSON
    ) AS m
    WHERE m.[schema] IS NULL
    AND   m.name = N'qi_check_test_ddl'
    AND   m.type = N'SQL_TRIGGER'
    AND   m.methods = N'["value"]'
    AND   m.via = N'[{"schema":"qi_check_test","name":"v_view"}]'
)
OR
(
    SELECT
        COUNT_BIG(*)
    FROM OPENJSON(@j, N'$.modules')
    WITH
    (
        [schema] sysname N'$.schema',
        name sysname N'$.name'
    ) AS m
    JOIN #expect AS e
      ON e.name = m.name
    WHERE m.[schema] = N'qi_check_test'
) <> 22
BEGIN
    THROW 51005, N'case 3: a run over every schema misses the database trigger or a test module.', 1;
END;

/* The last case that needs the database trigger, so a later failure cannot leave it */
DROP TRIGGER qi_check_test_ddl ON DATABASE;

PRINT N'PASS case 3: a run over every schema names the database trigger, with the view it reads in via, and the 22 test modules.';
GO

/* Case 4: the fix. p_value saved again with the setting ON is no longer named, and it runs */
SET QUOTED_IDENTIFIER ON;
GO
CREATE OR ALTER PROCEDURE qi_check_test.p_value AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.value('(/a)[1]', 'integer');
END;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'22'
OR EXISTS
(
    SELECT
        1/0
    FROM OPENJSON(@j, N'$.modules')
    WITH
    (
        name sysname N'$.name'
    ) AS m
    WHERE m.name = N'p_value'
)
BEGIN
    THROW 51006, N'case 4: p_value saved with the setting ON is still named.', 1;
END;

EXECUTE qi_check_test.p_value;

PRINT N'PASS case 4: a module saved again with the setting ON is not named, and it runs.';
GO

/* Case 5: a module saved OFF WITH ENCRYPTION has no text to read, so the check is unavailable */
SET QUOTED_IDENTIFIER OFF;
GO
CREATE PROCEDURE qi_check_test.p_encrypted WITH ENCRYPTION AS
BEGIN
    DECLARE @v integer = 1;
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.unread[0].name'), N'') <> N'p_encrypted'
OR JSON_VALUE(@j, N'$.unread[1].name') IS NOT NULL
OR JSON_VALUE(@j, N'$.reasons[0]') IS NULL
BEGIN
    THROW 51007, N'case 5: a module whose text cannot be read does not make the check unavailable.', 1;
END;

DROP PROCEDURE qi_check_test.p_encrypted;

PRINT N'PASS case 5: a module saved OFF with no readable text makes the check unavailable and is named in unread.';
GO

/* Case 6: a schema that is not there is a precondition, not a clean result */
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_no_such_schema';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'precondition'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR JSON_VALUE(@j, N'$.reasons[0]') IS NULL
BEGIN
    THROW 51008, N'case 6: a missing schema is not a precondition.', 1;
END;

PRINT N'PASS case 6: a schema that is not there gives precondition.';
GO

/*
Case 6b: the name of the database goes into HAS_PERMS_BY_NAME quoted. HAS_PERMS_BY_NAME reads the
name as an object name that can have parts, so the name of a database with a dot in it, passed bare,
is read as two parts and the call gives 0 (a ] in the name gives NULL): the check would say
precondition either way, with the reason that
the caller lacks VIEW DEFINITION, for a caller who has it. This reads the text of the procedure,
because a database with a dot in its name is not created by this test, so no case here runs the
check in one. That one is not run live.
*/
DECLARE
    @definition nvarchar(max) =
    (
        SELECT
            m.definition
        FROM sys.sql_modules AS m
        WHERE m.object_id = OBJECT_ID(N'dbo.quoted_identifier_check')
    ),
    @bare integer = 0,
    @quoted integer = 0;

SELECT
    @bare = (LEN(@definition) - LEN(REPLACE(@definition, N'HAS_PERMS_BY_NAME(DB_NAME()', N''))) / LEN(N'HAS_PERMS_BY_NAME(DB_NAME()'),
    @quoted = (LEN(@definition) - LEN(REPLACE(@definition, N'HAS_PERMS_BY_NAME(QUOTENAME(DB_NAME())', N''))) / LEN(N'HAS_PERMS_BY_NAME(QUOTENAME(DB_NAME())');

IF @definition IS NULL
OR @bare <> 0
OR @quoted <> 1
BEGIN
    THROW 51042, N'case 6b: the name of the database is not quoted exactly once in HAS_PERMS_BY_NAME, or the procedure has no readable text.', 1;
END;

PRINT N'PASS case 6b: the name of the database is quoted in the permission check.';
GO

/*
Case 7: a caller without VIEW DEFINITION sees no module text, so the check says
precondition and never ok. With VIEW DEFINITION on the database the same caller
gets ok. An error between EXECUTE AS and REVERT is caught, so the REVERT runs.
*/
CREATE USER qi_check_reader WITHOUT LOGIN;
GRANT EXECUTE ON dbo.quoted_identifier_check TO qi_check_reader;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

DECLARE
    @status nvarchar(20),
    @message nvarchar(2048);

BEGIN TRY
    EXECUTE AS USER = N'qi_check_reader';

    INSERT
        @r
    EXECUTE dbo.quoted_identifier_check
        @schema_name = N'qi_check_test';

    REVERT;
END TRY
BEGIN CATCH
    IF USER_NAME() = N'qi_check_reader'
    BEGIN
        REVERT;
    END;

    SET @message = CONCAT(N'case 7: the call without VIEW DEFINITION raised error ', ERROR_NUMBER(), N'.');
    THROW 51009, @message, 1;
END CATCH;

/*
The schema check would say precondition for this caller too, so the reason
pins the database check.
*/
SELECT
    @status = JSON_VALUE(r.result, N'$.status')
FROM @r AS r
WHERE JSON_VALUE(r.result, N'$.reasons[0]') = N'the caller needs VIEW DEFINITION on the database to read every module';

IF @status IS NULL
OR @status <> N'precondition'
BEGIN
    THROW 51010, N'case 7: a caller without VIEW DEFINITION did not get precondition with the database reason.', 1;
END;

GRANT VIEW DEFINITION TO qi_check_reader;

/* With VIEW DEFINITION and no SELECT on sys.sql_expression_dependencies, the walk cannot run */
DELETE @r;

SET @status = NULL;

BEGIN TRY
    EXECUTE AS USER = N'qi_check_reader';

    INSERT
        @r
    EXECUTE dbo.quoted_identifier_check
        @schema_name = N'qi_check_test';

    REVERT;
END TRY
BEGIN CATCH
    IF USER_NAME() = N'qi_check_reader'
    BEGIN
        REVERT;
    END;

    SET @message = CONCAT(N'case 7: the call without SELECT on the dependencies raised error ', ERROR_NUMBER(), N'.');
    THROW 51017, @message, 1;
END CATCH;

SELECT
    @status = JSON_VALUE(r.result, N'$.status')
FROM @r AS r
WHERE JSON_VALUE(r.result, N'$.reasons[0]') = N'the caller needs SELECT on sys.sql_expression_dependencies to follow views and inline functions'
AND   JSON_VALUE(r.result, N'$.continue') = N'false';

IF @status IS NULL
OR @status <> N'precondition'
BEGIN
    THROW 51018, N'case 7: a caller without SELECT on sys.sql_expression_dependencies did not get precondition with that reason.', 1;
END;

GRANT SELECT ON sys.sql_expression_dependencies TO qi_check_reader;

DELETE @r;

BEGIN TRY
    EXECUTE AS USER = N'qi_check_reader';

    INSERT
        @r
    EXECUTE dbo.quoted_identifier_check
        @schema_name = N'qi_check_test';

    REVERT;
END TRY
BEGIN CATCH
    IF USER_NAME() = N'qi_check_reader'
    BEGIN
        REVERT;
    END;

    SET @message = CONCAT(N'case 7: the call with VIEW DEFINITION raised error ', ERROR_NUMBER(), N'.');
    THROW 51011, @message, 1;
END CATCH;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM @r AS r
    WHERE JSON_VALUE(r.result, N'$.status') = N'ok'
    AND   JSON_VALUE(r.result, N'$.saved_off') = N'22'
)
BEGIN
    THROW 51012, N'case 7: a caller with VIEW DEFINITION on the database did not get ok and the 22 modules.', 1;
END;

PRINT N'PASS case 7: without VIEW DEFINITION the check gives precondition, with it and no SELECT on sys.sql_expression_dependencies precondition, with both ok.';
GO

/*
Case 8: a DENY of VIEW DEFINITION on the schema hides its modules from a caller
who has the permission on the database, so the check says precondition, for
the schema and for a run over every schema.
*/
DENY VIEW DEFINITION ON SCHEMA::qi_check_test TO qi_check_reader;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

DECLARE
    @status nvarchar(20),
    @message nvarchar(2048);

BEGIN TRY
    EXECUTE AS USER = N'qi_check_reader';

    INSERT
        @r
    EXECUTE dbo.quoted_identifier_check
        @schema_name = N'qi_check_test';

    REVERT;
END TRY
BEGIN CATCH
    IF USER_NAME() = N'qi_check_reader'
    BEGIN
        REVERT;
    END;

    SET @message = CONCAT(N'case 8: the call for the denied schema raised error ', ERROR_NUMBER(), N'.');
    THROW 51013, @message, 1;
END CATCH;

/* The reason pins the schema check */
SELECT
    @status = JSON_VALUE(r.result, N'$.status')
FROM @r AS r
WHERE JSON_VALUE(r.result, N'$.reasons[0]') = N'the caller lacks VIEW DEFINITION on a schema in scope, so the catalog hides its modules';

IF @status IS NULL
OR @status <> N'precondition'
BEGIN
    THROW 51014, N'case 8: a caller with a DENY on the schema did not get precondition for that schema.', 1;
END;

DELETE @r;

SET @status = NULL;

BEGIN TRY
    EXECUTE AS USER = N'qi_check_reader';

    INSERT
        @r
    EXECUTE dbo.quoted_identifier_check;

    REVERT;
END TRY
BEGIN CATCH
    IF USER_NAME() = N'qi_check_reader'
    BEGIN
        REVERT;
    END;

    SET @message = CONCAT(N'case 8: the call over every schema raised error ', ERROR_NUMBER(), N'.');
    THROW 51015, @message, 1;
END CATCH;

SELECT
    @status = JSON_VALUE(r.result, N'$.status')
FROM @r AS r
WHERE JSON_VALUE(r.result, N'$.reasons[0]') = N'the caller lacks VIEW DEFINITION on a schema in scope, so the catalog hides its modules';

IF @status IS NULL
OR @status <> N'precondition'
BEGIN
    THROW 51016, N'case 8: a caller with a DENY on one schema did not get precondition for a run over every schema.', 1;
END;

PRINT N'PASS case 8: a DENY of VIEW DEFINITION on the schema gives precondition, for the schema and for every schema.';
GO

/*
Case 9: a schema whose only module saved OFF has no readable text gives
unavailable with continue false; with nothing found, continue must not
follow from the status being other than precondition.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_enc AUTHORIZATION dbo;');
GO
SET QUOTED_IDENTIFIER OFF;
GO
CREATE PROCEDURE qi_check_test_enc.p_encrypted WITH ENCRYPTION AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.value('(/a)[1]', 'integer');
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_enc';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'1'
OR ISNULL(JSON_VALUE(@j, N'$.unread[0].name'), N'') <> N'p_encrypted'
OR ISNULL(JSON_QUERY(@j, N'$.modules'), N'') <> N'[]'
BEGIN
    THROW 51019, N'case 9: a schema whose only module saved OFF has no readable text did not give unavailable with continue false.', 1;
END;

DROP PROCEDURE qi_check_test_enc.p_encrypted;
DROP SCHEMA qi_check_test_enc;

PRINT N'PASS case 9: a schema whose only module saved OFF has no readable text gives unavailable with continue false.';
GO

/*
Case 10: a schema whose only module saved OFF calls no method itself and reads
a view in another schema that does gives ok with continue false.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_via AUTHORIZATION dbo;');
GO
SET QUOTED_IDENTIFIER OFF;
GO
CREATE PROCEDURE qi_check_test_via.p_reads_other AS
BEGIN
    DECLARE @v integer;
    SELECT @v = v.v FROM qi_check_test.v_view AS v;
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_via';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    );

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'1'
OR ISNULL(JSON_VALUE(@j, N'$.modules[0].name'), N'') <> N'p_reads_other'
OR ISNULL(JSON_VALUE(@j, N'$.modules[0].via[0].schema'), N'') <> N'qi_check_test'
OR ISNULL(JSON_VALUE(@j, N'$.modules[0].via[0].name'), N'') <> N'v_view'
OR JSON_VALUE(@j, N'$.modules[1].name') IS NOT NULL
BEGIN
    THROW 51020, N'case 10: a module found only through a view in another schema did not give ok with continue false and the view in via.', 1;
END;

DROP PROCEDURE qi_check_test_via.p_reads_other;
DROP SCHEMA qi_check_test_via;

PRINT N'PASS case 10: a schema whose only module saved OFF reads a method through a view in another schema gives ok with continue false.';
GO

/*
Case 11: a module saved OFF that reads a view with no readable text, and a
module saved OFF WITH ENCRYPTION, give unavailable with continue false; the
view and the module are named in unread, and both reasons are given, the
module reason first. Both modules fail with 1934 for a caller with the
setting ON, so ok would be wrong. The objects live in their own schema made
here, not with the case 2 modules, because case 3's run over every schema
must give ok.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_hid AUTHORIZATION dbo;');
GO
SET QUOTED_IDENTIFIER OFF;
GO
CREATE VIEW qi_check_test_hid.v_hidden WITH ENCRYPTION AS
SELECT v = CONVERT(xml, N'<a>1</a>').value('(/a)[1]', 'integer');
GO
CREATE PROCEDURE qi_check_test_hid.p_reads_hidden AS
BEGIN
    DECLARE @v integer;
    SELECT @v = h.v FROM qi_check_test_hid.v_hidden AS h;
END;
GO
CREATE PROCEDURE qi_check_test_hid.p_encrypted WITH ENCRYPTION AS
BEGIN
    DECLARE @x xml = N'<a>1</a>', @v integer;
    SELECT @v = @x.value('(/a)[1]', 'integer');
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_hid';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    ),
    @got integer = 0,
    @message nvarchar(2048);

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'2'
OR ISNULL(JSON_QUERY(@j, N'$.modules'), N'') <> N'[]'
OR ISNULL(JSON_QUERY(@j, N'$.unread'), N'') <> N'[{"schema":"qi_check_test_hid","name":"p_encrypted","type":"SQL_STORED_PROCEDURE"},{"schema":"qi_check_test_hid","name":"v_hidden","type":"VIEW"}]'
OR ISNULL(JSON_VALUE(@j, N'$.reasons[0]'), N'') <> N'a module saved with QUOTED_IDENTIFIER OFF has no readable text (WITH ENCRYPTION, or the caller cannot read its text), so the check cannot say whether it calls an xml method'
OR ISNULL(JSON_VALUE(@j, N'$.reasons[1]'), N'') <> N'a view or inline function that a module saved with QUOTED_IDENTIFIER OFF reads has no readable text (WITH ENCRYPTION, or the caller cannot read its text), so the walk through views cannot say whether it calls an xml method'
OR JSON_VALUE(@j, N'$.reasons[2]') IS NOT NULL
BEGIN
    THROW 51021, N'case 11: a module saved OFF that reads a view with no readable text, and a module saved OFF WITH ENCRYPTION, did not give unavailable with continue false, both in unread and the module and walk reasons.', 1;
END;

BEGIN TRY
    EXECUTE qi_check_test_hid.p_reads_hidden;
END TRY
BEGIN CATCH
    SET @got = ERROR_NUMBER();
END CATCH;

IF @got <> 1934
OR SESSIONPROPERTY('QUOTED_IDENTIFIER') <> 1
BEGIN
    SET @message = CONCAT(N'case 11: p_reads_hidden gave error ', @got, N' for a caller with the setting ON, expected 1934.');
    THROW 51022, @message, 1;
END;

SET @got = 0;

BEGIN TRY
    EXECUTE qi_check_test_hid.p_encrypted;
END TRY
BEGIN CATCH
    SET @got = ERROR_NUMBER();
END CATCH;

IF @got <> 1934
BEGIN
    SET @message = CONCAT(N'case 11: p_encrypted gave error ', @got, N' for a caller with the setting ON, expected 1934.');
    THROW 51022, @message, 1;
END;

DROP PROCEDURE qi_check_test_hid.p_reads_hidden;
DROP PROCEDURE qi_check_test_hid.p_encrypted;
DROP VIEW qi_check_test_hid.v_hidden;
DROP SCHEMA qi_check_test_hid;

PRINT N'PASS case 11: a module saved OFF that reads a view with no readable text, and a module saved OFF WITH ENCRYPTION, give unavailable with continue false, name both in unread and give both reasons; both modules fail with 1934 for a caller with the setting ON.';
GO

/*
Case 12: synonyms. A synonym whose base name has one part binds to the object
of that name in the synonym's own schema, not in dbo, so p_reads_one is named
with the view in qi_check_test_syn in via, although dbo holds a view of the
same name that calls no method. When the synonym's schema has no object of
that name, it binds to the one in dbo, so p_reads_dbo is named with the dbo
view in via. A synonym in dbo binds in dbo, not in the schema of the module
that reads it, so p_reads_dbo_syn runs and is not named. A synonym whose base
name has a database part, or a server part with an empty database part, is not
followed, so a module saved OFF that reads one, directly or through a view,
gives unavailable with the synonym in unread, once however many modules read
it; a synonym that only a module saved ON reads is not named. The database
trigger saved OFF is read only on a run over every schema, where its synonym
is in unread. Each module saved OFF here that runs fails with 1934 for a caller
with the setting ON, and so does the trigger when it fires; p_reads_dbo_syn
and the one saved ON run. Its own schema, because case 3's run over every
schema must give ok.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_syn AUTHORIZATION dbo;');
GO
CREATE VIEW dbo.qi_check_test_syn_v AS
SELECT v = 1;
GO
CREATE SYNONYM qi_check_test_syn.s_one FOR qi_check_test_syn_v;
GO
CREATE VIEW dbo.qi_check_test_syn_d AS
SELECT v = CONVERT(xml, N'<a>1</a>').value('(/a)[1]', 'integer');
GO
CREATE SYNONYM qi_check_test_syn.s_dbo FOR qi_check_test_syn_d;
GO
CREATE SYNONYM qi_check_test_syn.s_far FOR AgentWorkflowsLab.qi_check_test_syn.qi_check_test_syn_v;
GO
CREATE SYNONYM qi_check_test_syn.s_far_view FOR AgentWorkflowsLab.qi_check_test_syn.qi_check_test_syn_v;
GO
CREATE SYNONYM qi_check_test_syn.s_far_on FOR AgentWorkflowsLab.qi_check_test_syn.qi_check_test_syn_v;
GO
CREATE SYNONYM qi_check_test_syn.s_far_trg FOR AgentWorkflowsLab.qi_check_test_syn.qi_check_test_syn_v;
GO
CREATE SYNONYM dbo.qi_check_test_syn_s FOR qi_check_test_syn_v;
GO
CREATE PROCEDURE qi_check_test_syn.p_on_reads_far AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test_syn.s_far_on AS s;
END;
GO
SET QUOTED_IDENTIFIER OFF;
GO
CREATE VIEW qi_check_test_syn.qi_check_test_syn_v AS
SELECT v = CONVERT(xml, N'<a>1</a>').value('(/a)[1]', 'integer');
GO
CREATE VIEW qi_check_test_syn.v_reads_far AS
SELECT v = s.v FROM qi_check_test_syn.s_far_view AS s;
GO
CREATE PROCEDURE qi_check_test_syn.p_reads_one AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test_syn.s_one AS s;
END;
GO
CREATE PROCEDURE qi_check_test_syn.p_reads_dbo AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test_syn.s_dbo AS s;
END;
GO
CREATE PROCEDURE qi_check_test_syn.p_reads_far AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test_syn.s_far AS s;
END;
GO
CREATE PROCEDURE qi_check_test_syn.p_reads_far_view AS
BEGIN
    DECLARE @v integer;
    SELECT @v = f.v FROM qi_check_test_syn.v_reads_far AS f;
    SELECT @v = s.v FROM qi_check_test_syn.s_far AS s;
END;
GO
CREATE PROCEDURE qi_check_test_syn.p_reads_dbo_syn AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM dbo.qi_check_test_syn_s AS s;
END;
GO
CREATE PROCEDURE qi_check_test_syn.p_reads_srv AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test_syn.s_srv AS s;
END;
GO
CREATE TRIGGER qi_check_test_syn_ddl ON DATABASE FOR CREATE_TYPE AS
BEGIN
    DECLARE @v integer;
    SELECT @v = s.v FROM qi_check_test_syn.s_far_trg AS s;
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
/*
After its reader: a module that reads a synonym whose base has a server part
does not save while the synonym exists (7202 for a server not in sys.servers,
7313 for this instance with an empty database part), but it saves with the
synonym not there yet, and the reference binds once the synonym is made.
*/
CREATE SYNONYM qi_check_test_syn.s_srv FOR qi_check_no_server..qi_check_test_syn.qi_check_test_syn_v;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_syn';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    ),
    @got integer,
    @message nvarchar(2048) = N'',
    @name sysname,
    @run nvarchar(200),
    @want integer,
    @c cursor;

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'6'
OR ISNULL(JSON_VALUE(@j, N'$.modules[0].name'), N'') <> N'p_reads_dbo'
OR ISNULL(JSON_QUERY(@j, N'$.modules[0].methods'), N'') <> N'["value"]'
OR ISNULL(JSON_QUERY(@j, N'$.modules[0].via'), N'') <> N'[{"schema":"dbo","name":"qi_check_test_syn_d"}]'
OR ISNULL(JSON_VALUE(@j, N'$.modules[1].name'), N'') <> N'p_reads_one'
OR ISNULL(JSON_QUERY(@j, N'$.modules[1].methods'), N'') <> N'["value"]'
OR ISNULL(JSON_QUERY(@j, N'$.modules[1].via'), N'') <> N'[{"schema":"qi_check_test_syn","name":"qi_check_test_syn_v"}]'
OR JSON_VALUE(@j, N'$.modules[2].name') IS NOT NULL
OR ISNULL(JSON_QUERY(@j, N'$.unread'), N'') <> N'[{"schema":"qi_check_test_syn","name":"s_far","type":"SYNONYM"},{"schema":"qi_check_test_syn","name":"s_far_view","type":"SYNONYM"},{"schema":"qi_check_test_syn","name":"s_srv","type":"SYNONYM"}]'
OR ISNULL(JSON_VALUE(@j, N'$.reasons[0]'), N'') <> N'a module saved with QUOTED_IDENTIFIER OFF, or a view or inline function it reads, reads a name with a database or server part, through a synonym or written in it, that the walk does not follow and that may take the caller''s setting (not a table, procedure, scalar function, multi-statement function or extended procedure, named with a schema part and found in a database on this instance that the caller can open), so the check cannot say whether it reaches an xml method'
OR JSON_VALUE(@j, N'$.reasons[1]') IS NOT NULL
BEGIN
    SET @message = CONCAT(N'case 12: the synonym case is wrong: ', LEFT(@j, 1500));
    THROW 51023, @message, 1;
END;

/* A run over every schema reads the database trigger, so its synonym is in unread, once */
DELETE
    r
FROM @r AS r;

INSERT
    @r
EXECUTE dbo.quoted_identifier_check;

SET @j =
(
    SELECT
        r.result
    FROM @r AS r
);

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
OR
(
    SELECT
        COUNT_BIG(*)
    FROM OPENJSON(@j, N'$.unread')
    WITH
    (
        [schema] sysname N'$.schema',
        name sysname N'$.name',
        type nvarchar(60) N'$.type'
    ) AS u
    WHERE u.[schema] = N'qi_check_test_syn'
    AND   u.name = N's_far_trg'
    AND   u.type = N'SYNONYM'
) <> 1
BEGIN
    SET @message = CONCAT(N'case 12: a run over every schema does not name the synonym that the database trigger reads, once: ', LEFT(@j, 1500));
    THROW 51025, @message, 1;
END;

SET @c = CURSOR LOCAL FAST_FORWARD FOR
    SELECT
        g.name,
        g.run,
        g.want
    FROM
    (
        VALUES
            (N'p_reads_one', N'EXECUTE qi_check_test_syn.p_reads_one;', 1934),
            (N'p_reads_dbo', N'EXECUTE qi_check_test_syn.p_reads_dbo;', 1934),
            (N'p_reads_far', N'EXECUTE qi_check_test_syn.p_reads_far;', 1934),
            (N'p_reads_far_view', N'EXECUTE qi_check_test_syn.p_reads_far_view;', 1934),
            (N'p_reads_dbo_syn', N'EXECUTE qi_check_test_syn.p_reads_dbo_syn;', 0),
            (N'qi_check_test_syn_ddl', N'CREATE TYPE qi_check_test_syn.t_fire FROM integer;', 1934),
            (N'p_on_reads_far', N'EXECUTE qi_check_test_syn.p_on_reads_far;', 0)
    ) AS g (name, run, want);

OPEN @c;

FETCH NEXT
FROM @c
INTO
    @name,
    @run,
    @want;

WHILE @@FETCH_STATUS = 0
BEGIN
    SET @got = 0;

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @run;
    END TRY
    BEGIN CATCH
        SET @got = ERROR_NUMBER();
    END CATCH;

    IF @got <> @want
    OR SESSIONPROPERTY('QUOTED_IDENTIFIER') <> 1
    BEGIN
        SET @message = CONCAT(N'case 12: ', @name, N' gave error ', @got, N' for a caller with the setting ON, expected ', @want, N'.');
        THROW 51024, @message, 1;
    END;

    FETCH NEXT
    FROM @c
    INTO
        @name,
        @run,
        @want;
END;

IF TYPE_ID(N'qi_check_test_syn.t_fire') IS NOT NULL
BEGIN
    THROW 51026, N'case 12: the database trigger did not stop CREATE TYPE.', 1;
END;

DROP TRIGGER qi_check_test_syn_ddl ON DATABASE;
DROP PROCEDURE qi_check_test_syn.p_reads_one;
DROP PROCEDURE qi_check_test_syn.p_reads_dbo;
DROP PROCEDURE qi_check_test_syn.p_reads_far;
DROP PROCEDURE qi_check_test_syn.p_reads_far_view;
DROP PROCEDURE qi_check_test_syn.p_reads_dbo_syn;
DROP PROCEDURE qi_check_test_syn.p_reads_srv;
DROP PROCEDURE qi_check_test_syn.p_on_reads_far;
DROP VIEW qi_check_test_syn.v_reads_far;
DROP SYNONYM qi_check_test_syn.s_one;
DROP SYNONYM qi_check_test_syn.s_dbo;
DROP SYNONYM qi_check_test_syn.s_far;
DROP SYNONYM qi_check_test_syn.s_far_view;
DROP SYNONYM qi_check_test_syn.s_far_on;
DROP SYNONYM qi_check_test_syn.s_far_trg;
DROP SYNONYM qi_check_test_syn.s_srv;
DROP SYNONYM dbo.qi_check_test_syn_s;
DROP VIEW qi_check_test_syn.qi_check_test_syn_v;
DROP VIEW dbo.qi_check_test_syn_v;
DROP VIEW dbo.qi_check_test_syn_d;
DROP SCHEMA qi_check_test_syn;

PRINT N'PASS case 12: a synonym with a one-part base name is followed in its own schema, not in dbo, and in dbo when its own schema has no object of that name; a synonym in dbo is followed in dbo, not in the schema of the module that reads it; a synonym with a database part, or a server part with an empty database part, read by a module saved OFF, directly or through a view, gives unavailable and is named in unread once, also when two modules read it, and one read only by a module saved ON is not; a database trigger saved OFF that reads one is read on a run over every schema and its synonym named; the modules saved OFF fail with 1934, the trigger stops CREATE TYPE with 1934, and p_reads_dbo_syn and the one saved ON run.';
GO

/*
Case 13: the walk. p_deep reads d33, the top of a chain of 33 views down to
d1, which calls a method; p_twice reads d1, d3 and e3, and d3 and e3 both read
d2, so d2 is reached twice in one step and d1 at two depths; p_cycle reads
y_a, which calls a method and reads y_b, and y_b is then
altered to read y_a, a cycle that the server keeps in the catalog although no
module can be saved on it afterwards (4429). The walk names each module with
its one method view in via, and ends at once on the cycle. p_deep and p_twice
fail with 1934, p_cycle with 4429.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_walk AUTHORIZATION dbo;');
GO
DECLARE
    @i integer = 2,
    @sql nvarchar(max) = N'';

EXECUTE (N'CREATE VIEW qi_check_test_walk.d1 AS SELECT v = CONVERT(xml, N''<a>1</a>'').value(N''(/a)[1]'', N''integer'');');

WHILE @i <= 33
BEGIN
    SET @sql = N'CREATE VIEW qi_check_test_walk.d' + CONVERT(nvarchar(10), @i) + N' AS SELECT v = d.v FROM qi_check_test_walk.d' + CONVERT(nvarchar(10), @i - 1) + N' AS d;';

    EXECUTE (@sql);

    SET @i += 1;
END;
GO
CREATE VIEW qi_check_test_walk.e3 AS
SELECT v = d.v FROM qi_check_test_walk.d2 AS d;
GO
CREATE VIEW qi_check_test_walk.y_b AS
SELECT v = 1;
GO
CREATE VIEW qi_check_test_walk.y_a AS
SELECT v = CONVERT(xml, N'<a>1</a>').value(N'(/a)[1]', N'integer')
UNION ALL
SELECT v = b.v FROM qi_check_test_walk.y_b AS b;
GO
SET QUOTED_IDENTIFIER OFF;
GO
CREATE PROCEDURE qi_check_test_walk.p_deep AS
BEGIN
    DECLARE @v integer;
    SELECT @v = d.v FROM qi_check_test_walk.d33 AS d;
END;
GO
CREATE PROCEDURE qi_check_test_walk.p_twice AS
BEGIN
    DECLARE @v integer;
    SELECT @v = d.v FROM qi_check_test_walk.d1 AS d;
    SELECT @v = d.v FROM qi_check_test_walk.d3 AS d;
    SELECT @v = e.v FROM qi_check_test_walk.e3 AS e;
END;
GO
CREATE PROCEDURE qi_check_test_walk.p_cycle AS
BEGIN
    DECLARE @v integer;
    SELECT TOP (1) @v = a.v FROM qi_check_test_walk.y_a AS a;
END;
GO
SET QUOTED_IDENTIFIER ON;
GO
ALTER VIEW qi_check_test_walk.y_b AS
SELECT v = a.v FROM qi_check_test_walk.y_a AS a;
GO
DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_walk';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    ),
    @edges bigint =
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.sql_expression_dependencies AS d
        WHERE d.referencing_id IN (OBJECT_ID(N'qi_check_test_walk.y_a'), OBJECT_ID(N'qi_check_test_walk.y_b'))
        AND   d.referenced_id IN (OBJECT_ID(N'qi_check_test_walk.y_a'), OBJECT_ID(N'qi_check_test_walk.y_b'))
    );

IF @edges <> 2
OR ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'3'
OR ISNULL(JSON_VALUE(@j, N'$.modules[0].name'), N'') <> N'p_cycle'
OR ISNULL(JSON_QUERY(@j, N'$.modules[0].via'), N'') <> N'[{"schema":"qi_check_test_walk","name":"y_a"}]'
OR ISNULL(JSON_VALUE(@j, N'$.modules[1].name'), N'') <> N'p_deep'
OR ISNULL(JSON_QUERY(@j, N'$.modules[1].via'), N'') <> N'[{"schema":"qi_check_test_walk","name":"d1"}]'
OR ISNULL(JSON_VALUE(@j, N'$.modules[2].name'), N'') <> N'p_twice'
OR ISNULL(JSON_QUERY(@j, N'$.modules[2].via'), N'') <> N'[{"schema":"qi_check_test_walk","name":"d1"}]'
OR JSON_VALUE(@j, N'$.modules[3].name') IS NOT NULL
BEGIN
    THROW 51027, N'case 13: the walk did not name p_cycle, p_deep and p_twice each with its one method view in via, with the cycle in the catalog.', 1;
END;

DECLARE
    @run table (name sysname NOT NULL, error_number integer NOT NULL, expected integer NOT NULL);

DECLARE
    @e integer = 0;

BEGIN TRY
    EXECUTE qi_check_test_walk.p_deep;
END TRY
BEGIN CATCH
    SET @e = ERROR_NUMBER();
END CATCH;

INSERT @run (name, error_number, expected) VALUES (N'p_deep', @e, 1934);
SET @e = 0;

BEGIN TRY
    EXECUTE qi_check_test_walk.p_twice;
END TRY
BEGIN CATCH
    SET @e = ERROR_NUMBER();
END CATCH;

INSERT @run (name, error_number, expected) VALUES (N'p_twice', @e, 1934);
SET @e = 0;

BEGIN TRY
    EXECUTE qi_check_test_walk.p_cycle;
END TRY
BEGIN CATCH
    SET @e = ERROR_NUMBER();
END CATCH;

INSERT @run (name, error_number, expected) VALUES (N'p_cycle', @e, 4429);

IF EXISTS
(
    SELECT
        1/0
    FROM @run AS r
    WHERE r.error_number <> r.expected
)
BEGIN
    DECLARE
        @message nvarchar(2048) =
        (
            SELECT
                N'case 13: a module did not fail as expected: ' +
                STRING_AGG(r.name + N' gave ' + CONVERT(nvarchar(10), r.error_number), N', ')
            FROM @run AS r
            WHERE r.error_number <> r.expected
        );

    THROW 51028, @message, 1;
END;

DECLARE
    @sql nvarchar(max) = N'';

SELECT
    @sql +=
        N'DROP ' +
        CASE o.type
            WHEN 'P' THEN N'PROCEDURE '
            ELSE N'VIEW '
        END +
        QUOTENAME(s.name) + N'.' + QUOTENAME(o.name) + N'; '
FROM sys.objects AS o
JOIN sys.schemas AS s
  ON s.schema_id = o.schema_id
WHERE s.name = N'qi_check_test_walk'
AND   o.type IN ('P', 'V');

EXECUTE sys.sp_executesql
    @sql;

DROP SCHEMA qi_check_test_walk;

PRINT N'PASS case 13: the walk follows a chain of 33 views, names a view that two paths reach once, and ends at once on a cycle; p_deep and p_twice fail with 1934, p_cycle with 4429.';
GO

/*
Case 14: names in another database, through a synonym or written in the
module. The case makes a second database, qi_check_test_far_db, saved ON, with
a table t, four views that call an xml method (v, v2, v3 and one named value),
a procedure p, a scalar function f_fn, a multi-statement function f_tf, an
inline function f_if and a synonym s for v, and the third database DDL
trigger, qi_check_test_far_trg, which writes the far view v3 and fires on
CREATE TYPE (the type qi_check_test_far.ty); it drops them all after a pass
and after a failure. A module saved OFF that reads a far table, procedure,
scalar function or multi-statement function named with a schema part, through
a synonym or written in it, runs for a caller with the setting ON, so it does
not hold the check: qi_check_test_far_ok gives ok with 5 saved OFF (51031). A
far view (through a synonym, written in the module, in a view on the walk, or
named value), a far inline function, a far synonym for a far synonym (the
server refuses synonym chaining) and a far name with an empty schema part
(db..v, and db..t written or through the synonym s_dd) hold it:
qi_check_test_far gives unavailable with 12 saved OFF and exactly those nine
names in unread (51032), and the modules that reach a method fail with 1934 or
the refused chain (51033). A caller that cannot open the far database gets
unavailable for qi_check_test_far_ok with its five far names in unread, and no
error 916 (51029, 51030); a test user who can open it stops the case (51034).
A run over every schema names v3, which the trigger writes, once (51035).
Where the server refuses CREATE DATABASE, the case prints one line that says
it did not run and why, and the last line of the test says so too.
*/
CREATE PROCEDURE
    #qi_check_far_clean
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @sql nvarchar(max) = N'';

    SELECT
        @sql +=
            N'DROP ' +
            CASE o.type
                WHEN 'P' THEN N'PROCEDURE '
                WHEN 'V' THEN N'VIEW '
                ELSE N'SYNONYM '
            END +
            QUOTENAME(s.name) + N'.' + QUOTENAME(o.name) + N'; '
    FROM sys.objects AS o
    JOIN sys.schemas AS s
      ON s.schema_id = o.schema_id
    WHERE s.name IN (N'qi_check_test_far', N'qi_check_test_far_ok')
    AND   o.type IN ('P', 'V', 'SN');

    EXECUTE sys.sp_executesql
        @sql;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.triggers AS t
        WHERE t.parent_class = 0
        AND   t.name = N'qi_check_test_far_trg'
    )
    BEGIN
        DROP TRIGGER qi_check_test_far_trg ON DATABASE;
    END;

    IF TYPE_ID(N'qi_check_test_far.ty') IS NOT NULL
    BEGIN
        DROP TYPE qi_check_test_far.ty;
    END;

    IF SCHEMA_ID(N'qi_check_test_far') IS NOT NULL
    BEGIN
        DROP SCHEMA qi_check_test_far;
    END;

    IF SCHEMA_ID(N'qi_check_test_far_ok') IS NOT NULL
    BEGIN
        DROP SCHEMA qi_check_test_far_ok;
    END;

    IF DB_ID(N'qi_check_test_far_db') IS NOT NULL
    BEGIN
        DROP DATABASE qi_check_test_far_db;
    END;
END;
GO

DECLARE
    @skip nvarchar(400) = NULL;

EXECUTE sys.sp_set_session_context
    @key = N'qi_check_test_far_skip',
    @value = @skip;

BEGIN TRY
    CREATE DATABASE qi_check_test_far_db;
END TRY
BEGIN CATCH
    SET @skip = CONCAT(N'case 14 did not run: this server refused CREATE DATABASE for its second test database (error ', ERROR_NUMBER(), N'), so the cases for names in another database are untested.');

    EXECUTE sys.sp_set_session_context
        @key = N'qi_check_test_far_skip',
        @value = @skip;

    PRINT N'SKIP ' + @skip;
END CATCH;

IF DB_ID(N'qi_check_test_far_db') IS NOT NULL
BEGIN
    BEGIN TRY
        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE TABLE dbo.t (v integer NULL);';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE VIEW dbo.v AS SELECT v = CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer'');';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE VIEW dbo.v2 AS SELECT v = CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer'');';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE VIEW dbo.v3 AS SELECT v = CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer'');';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE VIEW dbo.[value] AS SELECT v = CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer'');';

        /* Saved ON, so each runs with its own setting; the inline function takes its caller's */
        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE PROCEDURE dbo.p AS BEGIN DECLARE @v integer; SELECT @v = CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer''); END;';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE FUNCTION dbo.f_fn () RETURNS integer AS BEGIN RETURN CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer''); END;';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE FUNCTION dbo.f_tf () RETURNS @t table (v integer NULL) AS BEGIN INSERT @t (v) SELECT CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer''); RETURN; END;';

        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE FUNCTION dbo.f_if () RETURNS table AS RETURN SELECT v = CONVERT(xml, N''<a>1</a>'').value(''(/a)[1]'', ''integer'');';
    END TRY
    BEGIN CATCH
        EXECUTE #qi_check_far_clean;

        THROW;
    END CATCH;
END;
GO

SET QUOTED_IDENTIFIER OFF;
GO

/* Each module here is saved OFF: EXECUTE takes the session's setting */
IF DB_ID(N'qi_check_test_far_db') IS NOT NULL
BEGIN
    BEGIN TRY
        EXECUTE (N'CREATE SCHEMA qi_check_test_far AUTHORIZATION dbo;');
        EXECUTE (N'CREATE SCHEMA qi_check_test_far_ok AUTHORIZATION dbo;');
        EXECUTE (N'CREATE SYNONYM qi_check_test_far.s_tbl FOR qi_check_test_far_db.dbo.t;');
        EXECUTE (N'CREATE SYNONYM qi_check_test_far.s_view FOR qi_check_test_far_db.dbo.v;');
        EXECUTE (N'CREATE SYNONYM qi_check_test_far.s_syn FOR qi_check_test_far_db.dbo.s;');
        EXECUTE (N'CREATE SYNONYM qi_check_test_far_ok.s_tbl FOR qi_check_test_far_db.dbo.t;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_syn_tbl AS BEGIN DECLARE @v integer; SELECT @v = s.v FROM qi_check_test_far.s_tbl AS s; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_syn_view AS BEGIN DECLARE @v integer; SELECT @v = s.v FROM qi_check_test_far.s_view AS s; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_syn_syn AS BEGIN DECLARE @v integer; SELECT @v = s.v FROM qi_check_test_far.s_syn AS s; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_view AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.v AS f; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_tbl AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.t AS f; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_dd AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db..v AS f; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far_ok.p_syn_tbl AS BEGIN DECLARE @v integer; SELECT @v = s.v FROM qi_check_test_far_ok.s_tbl AS s; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far_ok.p_wr_tbl AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.t AS f; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far_ok.p_ex_p AS BEGIN EXECUTE qi_check_test_far_db.dbo.p; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far_ok.p_rd_fn AS BEGIN DECLARE @v integer; SELECT @v = qi_check_test_far_db.dbo.f_fn(); END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far_ok.p_rd_tf AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.f_tf() AS f; END;');
        EXECUTE (N'CREATE SYNONYM qi_check_test_far.s_dd FOR qi_check_test_far_db..t;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_dd_tbl AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db..t AS f; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_syn_dd AS BEGIN DECLARE @v integer; SELECT @v = s.v FROM qi_check_test_far.s_dd AS s; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_if AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.f_if() AS f; END;');
        EXECUTE (N'CREATE VIEW qi_check_test_far.v_wr AS SELECT f.v FROM qi_check_test_far_db.dbo.v2 AS f;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_via_wr AS BEGIN DECLARE @v integer; SELECT @v = w.v FROM qi_check_test_far.v_wr AS w; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_view2 AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.v AS f; END;');
        EXECUTE (N'CREATE PROCEDURE qi_check_test_far.p_wr_value AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.[value] AS f; END;');
        EXECUTE (N'CREATE TRIGGER qi_check_test_far_trg ON DATABASE FOR CREATE_TYPE AS BEGIN DECLARE @v integer; SELECT @v = f.v FROM qi_check_test_far_db.dbo.v3 AS f; END;');

        /* After its reader: a module on a synonym for a synonym does not save once the chain exists (chaining is refused) */
        EXECUTE qi_check_test_far_db.sys.sp_executesql
            N'CREATE SYNONYM dbo.s FOR dbo.v;';
    END TRY
    BEGIN CATCH
        EXECUTE #qi_check_far_clean;

        THROW;
    END CATCH;
END;
GO

SET QUOTED_IDENTIFIER ON;
GO

IF DB_ID(N'qi_check_test_far_db') IS NOT NULL
BEGIN
    DECLARE
        @r table (result nvarchar(max) NULL);

    DECLARE
        @j nvarchar(max) = N'',
        @unread nvarchar(max) = N'',
        @got integer,
        @message nvarchar(2048) = N'',
        @name sysname,
        @run nvarchar(200),
        @want integer,
        @access integer,
        @c cursor;

    BEGIN TRY
        /* The reader below must not be able to open the far database, or the guard against error 916 goes untested */
        EXECUTE AS USER = N'qi_check_reader';

        SET @access = HAS_DBACCESS(N'qi_check_test_far_db');

        REVERT;

        IF ISNULL(@access, -1) <> 0
        BEGIN
            SET @message = CONCAT(N'case 14: qi_check_reader gets HAS_DBACCESS ', ISNULL(CONVERT(nvarchar(11), @access), N'NULL'), N' on the far database, not 0, so the case for error 916 would test nothing.');
            THROW 51034, @message, 1;
        END;

        /* A caller that cannot open the far database: no error 916, and every far name held */
        BEGIN TRY
            EXECUTE AS USER = N'qi_check_reader';

            INSERT
                @r
            EXECUTE dbo.quoted_identifier_check
                @schema_name = N'qi_check_test_far_ok';

            REVERT;
        END TRY
        BEGIN CATCH
            IF USER_NAME() = N'qi_check_reader'
            BEGIN
                REVERT;
            END;

            SET @message = CONCAT(N'case 14: the check raised error ', ERROR_NUMBER(), N' for a caller that cannot open the far database.');
            THROW 51029, @message, 1;
        END CATCH;

        SELECT
            @j = r.result
        FROM @r AS r;

        SELECT
            @unread =
                STRING_AGG(CONCAT(u.s, N'|', u.n, N'|', u.t), N';')
                    WITHIN GROUP (ORDER BY u.n COLLATE Latin1_General_BIN2)
        FROM OPENJSON(@j, N'$.unread')
        WITH
        (
            s sysname N'$.schema',
            n nvarchar(1035) N'$.name',
            t nvarchar(60) N'$.type'
        ) AS u;

        IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
        OR ISNULL(@unread, N'') <> N'|[qi_check_test_far_db].[dbo].[f_fn]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[f_tf]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[p]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[t]|NAME WITH A DATABASE OR SERVER PART;qi_check_test_far_ok|s_tbl|SYNONYM'
        BEGIN
            SET @message = CONCAT(N'case 14: a caller that cannot open the far database did not get unavailable with every far name in unread: ', LEFT(@j, 1200), N' unread ', @unread);
            THROW 51030, @message, 1;
        END;

        /* Far tables, through a synonym or written, and a far procedure, scalar function and multi-statement function do not hold the check */
        DELETE @r;

        INSERT
            @r
        EXECUTE dbo.quoted_identifier_check
            @schema_name = N'qi_check_test_far_ok';

        SELECT
            @j = r.result
        FROM @r AS r;

        IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
        OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'true'
        OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'5'
        OR ISNULL(JSON_QUERY(@j, N'$.unread'), N'') <> N'[]'
        BEGIN
            SET @message = CONCAT(N'case 14: a far table read through a synonym or written in the module, or a far procedure, scalar function or multi-statement function, holds the check: ', LEFT(@j, 1200));
            THROW 51031, @message, 1;
        END;

        /* Far views (also one written in a view on the walk), a far inline function, far synonyms and db..v and db..t are held, far tables with a schema part are not */
        DELETE @r;

        INSERT
            @r
        EXECUTE dbo.quoted_identifier_check
            @schema_name = N'qi_check_test_far';

        SELECT
            @j = r.result
        FROM @r AS r;

        SELECT
            @unread =
                STRING_AGG(CONCAT(u.s, N'|', u.n, N'|', u.t), N';')
                    WITHIN GROUP (ORDER BY u.n COLLATE Latin1_General_BIN2)
        FROM OPENJSON(@j, N'$.unread')
        WITH
        (
            s sysname N'$.schema',
            n nvarchar(1035) N'$.name',
            t nvarchar(60) N'$.type'
        ) AS u;

        IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
        OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
        OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'12'
        OR ISNULL(JSON_QUERY(@j, N'$.modules'), N'') <> N'[]'
        OR ISNULL(@unread, N'') <> N'|[qi_check_test_far_db]..[t]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db]..[v]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[f_if]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[v2]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[v]|NAME WITH A DATABASE OR SERVER PART;|[qi_check_test_far_db].[dbo].[value]|NAME WITH A DATABASE OR SERVER PART;qi_check_test_far|s_dd|SYNONYM;qi_check_test_far|s_syn|SYNONYM;qi_check_test_far|s_view|SYNONYM'
        BEGIN
            SET @message = CONCAT(N'case 14: the far names held are not exactly the far views (one written in a view on the walk, one named value, one with two readers), the far inline function, the far synonyms for a synonym and for db..t, and db..v and db..t written: ', LEFT(@j, 1200), N' unread ', @unread);
            THROW 51032, @message, 1;
        END;

        /* A database trigger saved OFF that writes a far view name: held in a run over every schema */
        DELETE @r;

        INSERT
            @r
        EXECUTE dbo.quoted_identifier_check
            @schema_name = NULL;

        SELECT
            @j = r.result
        FROM @r AS r;

        SELECT
            @unread =
                STRING_AGG(CONCAT(u.s, N'|', u.n, N'|', u.t), N';')
                    WITHIN GROUP (ORDER BY u.n COLLATE Latin1_General_BIN2)
        FROM OPENJSON(@j, N'$.unread')
        WITH
        (
            s sysname N'$.schema',
            n nvarchar(1035) N'$.name',
            t nvarchar(60) N'$.type'
        ) AS u;

        IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
        OR
        (
            SELECT
                COUNT_BIG(*)
            FROM OPENJSON(@j, N'$.unread')
            WITH
            (
                s nvarchar(128) N'$.schema', /*not sysname: IS NULL on a sysname column is folded to false*/
                n nvarchar(1035) N'$.name',
                t nvarchar(60) N'$.type'
            ) AS u
            WHERE u.s IS NULL
            AND   u.n = N'[qi_check_test_far_db].[dbo].[v3]'
            AND   u.t = N'NAME WITH A DATABASE OR SERVER PART'
        ) <> 1
        BEGIN
            SET @message = CONCAT(N'case 14: a run over every schema does not name the far view that the database trigger writes, once: status ', JSON_VALUE(@j, N'$.status'), N' unread ', LEFT(@unread, 1800));
            THROW 51035, @message, 1;
        END;

        /* The ground truth, for a caller with the setting ON */
        SET @c = CURSOR LOCAL FAST_FORWARD FOR
            SELECT
                g.name,
                g.run,
                g.want
            FROM
            (
                VALUES
                    (N'p_syn_tbl', N'EXECUTE qi_check_test_far.p_syn_tbl;', 0),
                    (N'p_syn_view', N'EXECUTE qi_check_test_far.p_syn_view;', 1934),
                    (N'p_syn_syn', N'EXECUTE qi_check_test_far.p_syn_syn;', -1),
                    (N'p_wr_view', N'EXECUTE qi_check_test_far.p_wr_view;', 1934),
                    (N'p_wr_tbl', N'EXECUTE qi_check_test_far.p_wr_tbl;', 0),
                    (N'p_wr_dd', N'EXECUTE qi_check_test_far.p_wr_dd;', 1934),
                    (N'p_wr_dd_tbl', N'EXECUTE qi_check_test_far.p_wr_dd_tbl;', 0),
                    (N'p_syn_dd', N'EXECUTE qi_check_test_far.p_syn_dd;', 0),
                    (N'p_wr_if', N'EXECUTE qi_check_test_far.p_wr_if;', 1934),
                    (N'p_via_wr', N'EXECUTE qi_check_test_far.p_via_wr;', 1934),
                    (N'p_wr_view2', N'EXECUTE qi_check_test_far.p_wr_view2;', 1934),
                    (N'p_wr_value', N'EXECUTE qi_check_test_far.p_wr_value;', 1934),
                    (N'trg', N'CREATE TYPE qi_check_test_far.ty FROM integer;', 1934),
                    (N'ok.p_syn_tbl', N'EXECUTE qi_check_test_far_ok.p_syn_tbl;', 0),
                    (N'ok.p_wr_tbl', N'EXECUTE qi_check_test_far_ok.p_wr_tbl;', 0),
                    (N'ok.p_ex_p', N'EXECUTE qi_check_test_far_ok.p_ex_p;', 0),
                    (N'ok.p_rd_fn', N'EXECUTE qi_check_test_far_ok.p_rd_fn;', 0),
                    (N'ok.p_rd_tf', N'EXECUTE qi_check_test_far_ok.p_rd_tf;', 0)
            ) AS g (name, run, want);

        OPEN @c;

        FETCH NEXT
        FROM @c
        INTO
            @name,
            @run,
            @want;

        WHILE @@FETCH_STATUS = 0
        BEGIN
            SET @got = 0;

            BEGIN TRY
                EXECUTE sys.sp_executesql
                    @run;
            END TRY
            BEGIN CATCH
                SET @got = ERROR_NUMBER();
            END CATCH;

            /* -1: fails with any error, for every caller */
            IF (@want = -1 AND @got = 0)
            OR (@want <> -1 AND @got <> @want)
            OR SESSIONPROPERTY('QUOTED_IDENTIFIER') <> 1
            BEGIN
                SET @message = CONCAT(N'case 14: ', @name, N' gave error ', @got, N' for a caller with the setting ON, expected ', @want, N'.');
                THROW 51033, @message, 1;
            END;

            IF @want = -1
            BEGIN
                PRINT CONCAT(N'case 14 note: ', @name, N' gave error ', @got, N'.');
            END;

            FETCH NEXT
            FROM @c
            INTO
                @name,
                @run,
                @want;
        END;
    END TRY
    BEGIN CATCH
        IF XACT_STATE() <> 0
        BEGIN
            ROLLBACK;
        END;

        EXECUTE #qi_check_far_clean;

        THROW;
    END CATCH;

    EXECUTE #qi_check_far_clean;

    PRINT N'PASS case 14: a far table, procedure, scalar function or multi-statement function with a schema part, through a synonym or written in the module, does not hold the check; a far view (also one written in a view on the walk, one named value and one written in a database trigger), a far inline function, a far synonym for a far synonym, and a far name with an empty schema part (db..v, db..t, also through a synonym) give unavailable, and those that reach a method fail (1934, or the refused synonym chain); a caller that cannot open the far database gets unavailable and no error 916.';
END;
GO

DROP PROCEDURE #qi_check_far_clean;
GO

/*
Case 15: an extended procedure in master. A module saved OFF that runs
master.dbo.xp_msver, written in it or through the synonym s_xp, gets a
dependency row with the database part master and no referenced_id, as a far
view does. An extended procedure is compiled code, not T-SQL, so the caller's
setting cannot make it fail with 1934, and OBJECT_ID finds it as type X by its
dbo name, though sys.objects in master does not list it. So
qi_check_test_xp gives ok with nothing in unread, and both modules run for a
caller with the setting ON. The case does not need a second database, so it
runs where case 14 cannot. public may run xp_msver.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_xp AUTHORIZATION dbo;');
GO

SET QUOTED_IDENTIFIER OFF;
GO

CREATE PROCEDURE
    qi_check_test_xp.p_xp
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @v table (i integer NULL, n nvarchar(128) NULL, iv integer NULL, cv nvarchar(4000) NULL);

    INSERT
        @v
    EXECUTE master.dbo.xp_msver
        N'ProductName';
END;
GO

CREATE SYNONYM qi_check_test_xp.s_xp FOR master.dbo.xp_msver;
GO

CREATE PROCEDURE
    qi_check_test_xp.p_xp_syn
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @v table (i integer NULL, n nvarchar(128) NULL, iv integer NULL, cv nvarchar(4000) NULL);

    INSERT
        @v
    EXECUTE qi_check_test_xp.s_xp
        N'ProductName';
END;
GO

SET QUOTED_IDENTIFIER ON;
GO

DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_xp';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    ),
    @rows bigint =
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.sql_expression_dependencies AS d
        WHERE d.referencing_id = OBJECT_ID(N'qi_check_test_xp.p_xp')
        AND   d.referenced_database_name = N'master'
        AND   d.referenced_schema_name = N'dbo'
        AND   d.referenced_entity_name = N'xp_msver'
        AND   d.referenced_id IS NULL
    ),
    @message nvarchar(2048);

IF @rows <> 1
OR OBJECT_ID(N'[master].[dbo].[xp_msver]', N'X') IS NULL
BEGIN
    SET @message = CONCAT(N'case 15: the server did not keep one far dependency row for master.dbo.xp_msver (', @rows, N'), or OBJECT_ID does not find it as type X, so the case would test nothing.');
    THROW 51036, @message, 1;
END;

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'true'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'2'
OR ISNULL(JSON_QUERY(@j, N'$.modules'), N'') <> N'[]'
OR ISNULL(JSON_QUERY(@j, N'$.unread'), N'') <> N'[]'
OR ISNULL(JSON_QUERY(@j, N'$.reasons'), N'') <> N'[]'
BEGIN
    SET @message = CONCAT(N'case 15: a far extended procedure, written in the module or through a synonym, holds the check: ', LEFT(@j, 1500));
    THROW 51037, @message, 1;
END;

DECLARE
    @e integer = 0,
    @f integer = 0;

BEGIN TRY
    EXECUTE qi_check_test_xp.p_xp;
END TRY
BEGIN CATCH
    SET @e = ERROR_NUMBER();
END CATCH;

BEGIN TRY
    EXECUTE qi_check_test_xp.p_xp_syn;
END TRY
BEGIN CATCH
    SET @f = ERROR_NUMBER();
END CATCH;

IF @e <> 0
OR @f <> 0
OR SESSIONPROPERTY('QUOTED_IDENTIFIER') <> 1
BEGIN
    SET @message = CONCAT(N'case 15: p_xp gave error ', @e, N' and p_xp_syn error ', @f, N' for a caller with the setting ON, expected 0 and 0.');
    THROW 51038, @message, 1;
END;

DROP PROCEDURE qi_check_test_xp.p_xp_syn;
DROP PROCEDURE qi_check_test_xp.p_xp;
DROP SYNONYM qi_check_test_xp.s_xp;
DROP SCHEMA qi_check_test_xp;

PRINT N'PASS case 15: a far extended procedure (master.dbo.xp_msver), written in the module or through a synonym, does not hold the check, and both modules run for a caller with the setting ON.';
GO

/*
Case 16: the X test looks in the database the name names. The view
qi_check_test_xp_v.xp_msver in this database has the name of the extended
procedure master.dbo.xp_msver and calls a method. p_xp_v, saved OFF, reads it
by its three-part name, so the name has a database part, a schema part, and
is a view there, not an extended procedure. So qi_check_test_xp_v gives
unavailable with the written name in unread, and p_xp_v fails with 1934 for a
caller with the setting ON. A check that looked the type up in master, or by
the last part of the name alone, would find the extended procedure and give
ok. p_xp_dd, saved OFF, runs the synonym s_dd for master..xp_msver, an
extended procedure named with no schema part, so s_dd is in unread too, and
p_xp_dd runs for a caller with the setting ON. A check that tested for an
extended procedure before the schema part would give ok. The case does not
need a second database.
*/
EXECUTE (N'CREATE SCHEMA qi_check_test_xp_v AUTHORIZATION dbo;');
GO

CREATE VIEW qi_check_test_xp_v.xp_msver AS
SELECT v = CONVERT(xml, N'<a>1</a>').value('(/a)[1]', 'integer');
GO

CREATE SYNONYM qi_check_test_xp_v.s_dd FOR master..xp_msver;
GO

SET QUOTED_IDENTIFIER OFF;
GO

CREATE PROCEDURE
    qi_check_test_xp_v.p_xp_v
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @v integer;

    SELECT
        @v = x.v
    FROM AgentWorkflowsLab.qi_check_test_xp_v.xp_msver AS x;
END;
GO

CREATE PROCEDURE
    qi_check_test_xp_v.p_xp_dd
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @v table (i integer NULL, n nvarchar(128) NULL, iv integer NULL, cv nvarchar(4000) NULL);

    INSERT
        @v
    EXECUTE qi_check_test_xp_v.s_dd
        N'ProductName';
END;
GO

SET QUOTED_IDENTIFIER ON;
GO

DECLARE
    @r table (result nvarchar(max) NULL);

INSERT
    @r
EXECUTE dbo.quoted_identifier_check
    @schema_name = N'qi_check_test_xp_v';

DECLARE
    @j nvarchar(max) =
    (
        SELECT
            r.result
        FROM @r AS r
    ),
    @rows bigint =
    (
        SELECT
            COUNT_BIG(*)
        FROM sys.sql_expression_dependencies AS d
        WHERE d.referencing_id = OBJECT_ID(N'qi_check_test_xp_v.p_xp_v')
        AND   d.referenced_server_name IS NULL
        AND   d.referenced_database_name = N'AgentWorkflowsLab'
        AND   d.referenced_schema_name = N'qi_check_test_xp_v'
        AND   d.referenced_entity_name = N'xp_msver'
    ),
    @base nvarchar(1035) =
    (
        SELECT
            sn.base_object_name
        FROM sys.synonyms AS sn
        WHERE sn.object_id = OBJECT_ID(N'qi_check_test_xp_v.s_dd')
    ),
    @unread nvarchar(max),
    @message nvarchar(2048);

IF @rows <> 1
OR OBJECT_ID(N'[AgentWorkflowsLab].[qi_check_test_xp_v].[xp_msver]', N'V') IS NULL
OR OBJECT_ID(N'[AgentWorkflowsLab].[qi_check_test_xp_v].[xp_msver]', N'X') IS NOT NULL
OR OBJECT_ID(N'[master].[dbo].[xp_msver]', N'X') IS NULL
OR OBJECT_ID(N'xp_msver', N'X') IS NULL
OR PARSENAME(@base, 3) IS NULL
OR PARSENAME(@base, 2) IS NOT NULL
OR OBJECT_ID(@base, N'X') IS NULL
BEGIN
    SET @message = CONCAT(N'case 16: the server did not keep one dependency row with the database part for the view qi_check_test_xp_v.xp_msver (', @rows, N'), or OBJECT_ID does not find it as a view and not as type X, or does not find xp_msver as type X in master and by its one-part name, or the base name of s_dd (', @base, N') is not a database part and an empty schema part that OBJECT_ID finds as type X, so the case would test nothing.');
    THROW 51039, @message, 1;
END;

SELECT
    @unread =
        STRING_AGG(CONCAT(u.s, N'|', u.n, N'|', u.t), N';')
            WITHIN GROUP (ORDER BY u.n COLLATE Latin1_General_BIN2)
FROM OPENJSON(@j, N'$.unread')
WITH
(
    s sysname N'$.schema',
    n nvarchar(1035) N'$.name',
    t nvarchar(60) N'$.type'
) AS u;

IF ISNULL(JSON_VALUE(@j, N'$.status'), N'') <> N'unavailable'
OR ISNULL(JSON_VALUE(@j, N'$.continue'), N'') <> N'false'
OR ISNULL(JSON_VALUE(@j, N'$.saved_off'), N'') <> N'2'
OR ISNULL(JSON_QUERY(@j, N'$.modules'), N'') <> N'[]'
OR ISNULL(@unread, N'') <> N'|[AgentWorkflowsLab].[qi_check_test_xp_v].[xp_msver]|NAME WITH A DATABASE OR SERVER PART;qi_check_test_xp_v|s_dd|SYNONYM'
OR JSON_VALUE(@j, N'$.reasons[0]') IS NULL
OR JSON_VALUE(@j, N'$.reasons[1]') IS NOT NULL
BEGIN
    SET @message = CONCAT(N'case 16: a view in this database with the name of an extended procedure, read by its three-part name, and a synonym for an extended procedure named with no schema part do not hold the check with the view name and the synonym in unread: ', LEFT(@j, 1200), N' unread ', @unread);
    THROW 51040, @message, 1;
END;

DECLARE
    @e integer = 0,
    @f integer = 0;

BEGIN TRY
    EXECUTE qi_check_test_xp_v.p_xp_v;
END TRY
BEGIN CATCH
    SET @e = ERROR_NUMBER();
END CATCH;

BEGIN TRY
    EXECUTE qi_check_test_xp_v.p_xp_dd;
END TRY
BEGIN CATCH
    SET @f = ERROR_NUMBER();
END CATCH;

IF @e <> 1934
OR @f <> 0
OR SESSIONPROPERTY('QUOTED_IDENTIFIER') <> 1
BEGIN
    SET @message = CONCAT(N'case 16: p_xp_v gave error ', @e, N' and p_xp_dd error ', @f, N' for a caller with the setting ON, expected 1934 and 0.');
    THROW 51041, @message, 1;
END;

DROP PROCEDURE qi_check_test_xp_v.p_xp_dd;
DROP PROCEDURE qi_check_test_xp_v.p_xp_v;
DROP SYNONYM qi_check_test_xp_v.s_dd;
DROP VIEW qi_check_test_xp_v.xp_msver;
DROP SCHEMA qi_check_test_xp_v;

PRINT N'PASS case 16: a view in this database named xp_msver, the name of an extended procedure in master, that calls a method and is read by its three-part name, and a synonym for master..xp_msver, with no schema part, hold the check, with both names in unread; the reader of the view fails with 1934 and the reader of the synonym runs for a caller with the setting ON.';
GO

/* Clean up; case 3 dropped the database trigger */

DECLARE
    @sql nvarchar(max) = N'';

SELECT
    @sql +=
        N'DROP ' +
        CASE o.type
            WHEN 'P' THEN N'PROCEDURE '
            WHEN 'V' THEN N'VIEW '
            WHEN 'SN' THEN N'SYNONYM '
            WHEN 'U' THEN N'TABLE '
            ELSE N'FUNCTION '
        END +
        QUOTENAME(s.name) + N'.' + QUOTENAME(o.name) + N'; '
FROM sys.objects AS o
JOIN sys.schemas AS s
  ON s.schema_id = o.schema_id
WHERE s.name = N'qi_check_test'
AND   o.type IN ('P', 'V', 'SN', 'FN', 'TF', 'IF', 'U');

EXECUTE sys.sp_executesql
    @sql;

DROP SCHEMA qi_check_test;
DROP USER qi_check_reader;
DROP TABLE #expect;

/* A case that did not run is said in the last line, never passed in silence */
IF SESSION_CONTEXT(N'qi_check_test_far_skip') IS NOT NULL
BEGIN
    PRINT N'NOT ALL CASES RAN: ' + CONVERT(nvarchar(400), SESSION_CONTEXT(N'qi_check_test_far_skip')) + N' Every other case passed.';
END;

IF SESSION_CONTEXT(N'qi_check_test_far_skip') IS NULL
BEGIN
    PRINT N'ALL CASES PASSED';
END;
GO
