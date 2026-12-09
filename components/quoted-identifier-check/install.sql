/*
Copyright 2026 Darling Data, LLC

quoted-identifier-check: lists the modules of a database that were saved with
QUOTED_IDENTIFIER OFF and call an xml data type method, so they fail at run time.

A module keeps the QUOTED_IDENTIFIER setting of the session that created it, and
that saved setting is the one in force while the module runs, whatever the caller
sets. The xml methods value, query, exist, nodes and modify need it ON, so such a
module fails with error 1934 on every call. sqlcmd without -I and some other
clients create modules with the setting OFF.

Run this script in the database to check. It is safe to run again: the procedure
uses CREATE OR ALTER and no data is touched. The README is the contract.

Objects:
    dbo.quoted_identifier_check    returns one JSON column: the modules that fail
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

CREATE OR ALTER PROCEDURE
    dbo.quoted_identifier_check
(
    @schema_name sysname = NULL /*one schema, or NULL for every schema and the database triggers*/
)
AS
BEGIN
    SET NOCOUNT, XACT_ABORT ON;

    DECLARE
        @status varchar(20) = 'ok',
        @reason nvarchar(400) = NULL,
        @reason_walk nvarchar(400) = NULL,
        @reason_far nvarchar(800) = NULL,
        @result nvarchar(max) = NULL,
        @added bigint = 0,
        @depth integer = 0;

    CREATE TABLE
        #saved_off
    (
        object_id integer NOT NULL PRIMARY KEY,
        schema_name sysname NULL,
        object_name sysname NOT NULL,
        object_type nvarchar(60) NOT NULL,
        definition_read bit NOT NULL,
        squeezed nvarchar(max) COLLATE Latin1_General_100_BIN2 NULL
    );

    CREATE TABLE
        #found
    (
        object_id integer NOT NULL,
        method nvarchar(10) COLLATE Latin1_General_100_BIN2 NOT NULL,
        PRIMARY KEY (object_id, method)
    );

    /* Each reference from a module to a view or an inline function, with synonyms resolved */
    CREATE TABLE
        #edge
    (
        from_id integer NOT NULL,
        to_id integer NOT NULL,
        PRIMARY KEY (from_id, to_id)
    );

    /*
    Each name with a database or server part, through a synonym (synonym_id
    set) or written in the module (synonym_id NULL), read by a module saved
    OFF or by a view or inline function on its walk, whose object may take
    the caller's setting
    */
    CREATE TABLE
        #far
    (
        from_id integer NOT NULL,
        synonym_id integer NULL,
        far_name nvarchar(1035) NOT NULL,
        server_name sysname NULL,
        database_name sysname NULL
    );

    /* Each view or inline function that the walk reaches from a module saved OFF */
    CREATE TABLE
        #reached
    (
        root_id integer NOT NULL,
        object_id integer NOT NULL,
        depth integer NOT NULL,
        PRIMARY KEY (root_id, object_id)
    );

    /* The text of each view or inline function reached, read once */
    CREATE TABLE
        #via_module
    (
        object_id integer NOT NULL PRIMARY KEY,
        definition_read bit NOT NULL,
        squeezed nvarchar(max) COLLATE Latin1_General_100_BIN2 NULL
    );

    /* The methods that each view or inline function reached calls itself */
    CREATE TABLE
        #via_method
    (
        object_id integer NOT NULL,
        method nvarchar(10) COLLATE Latin1_General_100_BIN2 NOT NULL,
        PRIMARY KEY (object_id, method)
    );

    /* A method that a module saved OFF reaches through a view or an inline function */
    CREATE TABLE
        #found_via
    (
        object_id integer NOT NULL,
        via_id integer NOT NULL,
        method nvarchar(10) COLLATE Latin1_General_100_BIN2 NOT NULL,
        PRIMARY KEY (object_id, via_id, method)
    );

    /*
    Validation: a check that cannot see every module must not say ok.
    The name of the database is quoted: HAS_PERMS_BY_NAME reads it as a name with parts, so a database
    with a dot in its name, passed bare, gives 0 (a ] in the name gives NULL), and either one is a precondition
    with the wrong reason.
    */
    IF ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(DB_NAME()), N'DATABASE', N'VIEW DEFINITION'), 0) = 0
    BEGIN
        SELECT
            @status = 'precondition',
            @reason = N'the caller needs VIEW DEFINITION on the database to read every module';
    END;
    ELSE IF @schema_name IS NOT NULL
    AND     SCHEMA_ID(@schema_name) IS NULL
    BEGIN
        SELECT
            @status = 'precondition',
            @reason = N'no schema of that name is in this database';
    END;
    /*
    A DENY of VIEW DEFINITION on a schema hides its modules from the catalog,
    even from a caller who has the permission on the database.
    */
    ELSE IF EXISTS
    (
        SELECT
            1/0
        FROM sys.schemas AS s
        WHERE (s.name = @schema_name OR @schema_name IS NULL)
        AND   ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(s.name), N'SCHEMA', N'VIEW DEFINITION'), 0) = 0
    )
    BEGIN
        SELECT
            @status = 'precondition',
            @reason = N'the caller lacks VIEW DEFINITION on a schema in scope, so the catalog hides its modules';
    END;
    /*
    The walk through views reads sys.sql_expression_dependencies, which needs
    SELECT on it besides VIEW DEFINITION; db_owner has it.
    */
    ELSE IF ISNULL(HAS_PERMS_BY_NAME(N'sys.sql_expression_dependencies', N'OBJECT', N'SELECT'), 0) = 0
    BEGIN
        SELECT
            @status = 'precondition',
            @reason = N'the caller needs SELECT on sys.sql_expression_dependencies to follow views and inline functions';
    END;

    IF @status = 'ok'
    BEGIN
        /*
        Views and inline table-valued functions are left out: their text is
        expanded into the caller's query, so the caller's setting is the one
        that counts; the walk below follows them from each module saved OFF.
        Database triggers are not in sys.objects, so their names come from
        sys.triggers. Spaces, tabs, line breaks, vertical tabs, form feeds and
        no-break spaces are taken out of the text, so that "@x . value ("
        reads as ".value(".
        */
        INSERT
            #saved_off
        WITH
            (TABLOCK)
        (
            object_id,
            schema_name,
            object_name,
            object_type,
            definition_read,
            squeezed
        )
        SELECT
            object_id = m.object_id,
            schema_name = s.name,
            object_name = ISNULL(o.name, t.name),
            object_type = ISNULL(o.type_desc, t.type_desc),
            definition_read =
                CASE
                    WHEN m.definition IS NULL
                    THEN 0
                    ELSE 1
                END,
            squeezed = REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(m.definition, N' ', N''), NCHAR(9), N''), NCHAR(13), N''), NCHAR(10), N''), NCHAR(11), N''), NCHAR(12), N''), NCHAR(160), N'')
        FROM sys.sql_modules AS m
        LEFT JOIN sys.objects AS o
          ON o.object_id = m.object_id
        LEFT JOIN sys.schemas AS s
          ON s.schema_id = o.schema_id
        LEFT JOIN sys.triggers AS t
          ON  t.object_id = m.object_id
          AND t.parent_class = 0
        WHERE m.uses_quoted_identifier = 0
        AND   (o.object_id IS NOT NULL OR t.object_id IS NOT NULL)
        AND   ISNULL(o.is_ms_shipped, t.is_ms_shipped) = 0
        AND   ISNULL(o.type, 'TR') NOT IN ('V', 'IF')
        AND   (s.name = @schema_name OR @schema_name IS NULL);

        /*
        The method names are case sensitive in T-SQL, so the match is binary.
        A name in brackets, as in .[value](, calls the method too. In a LIKE
        pattern [[] is a literal bracket.
        */
        INSERT
            #found
        WITH
            (TABLOCK)
        (
            object_id,
            method
        )
        SELECT
            object_id = so.object_id,
            method = p.method
        FROM #saved_off AS so
        CROSS JOIN
        (
            VALUES
                (N'exist'),
                (N'modify'),
                (N'nodes'),
                (N'query'),
                (N'value')
        ) AS p (method)
        WHERE so.squeezed LIKE N'%.' + p.method + N'(%'
        OR    so.squeezed LIKE N'%.[[]' + p.method + N'](%';

        /*
        A view or an inline function runs with the setting of its caller, so a
        module saved OFF that reads one whose text calls a method fails too,
        whatever setting the view was saved with. The walk follows
        sys.sql_expression_dependencies from each module saved OFF through
        views, inline functions and synonyms for them in this database, at any
        depth. A synonym whose base name has no schema part binds to the
        object of that name in the synonym's own schema, or in dbo when the
        synonym's schema has none, whoever runs the module; the default schema
        of the caller is not tried. The walk resolves it the same way, and not
        in the default schema of the caller of this check. PARSENAME reads the
        parts the way the server does, so a bracketed name with dots inside
        has one part. A synonym whose base name has a database or server part
        is not followed, even when the database part names this database; it
        goes to #far below. OBJECT_ID runs only on a base name with no
        database or server part, because on a database the caller cannot open
        it raises error 916, so the first WHEN of the CASE takes a base with
        either part (db..v too, which has no schema part) before any branch
        that calls OBJECT_ID.
        */
        INSERT
            #edge
        WITH
            (TABLOCK)
        (
            from_id,
            to_id
        )
        SELECT DISTINCT
            from_id = d.referencing_id,
            to_id = t.object_id
        FROM sys.sql_expression_dependencies AS d
        JOIN sys.objects AS r
          ON r.object_id = d.referenced_id
        LEFT JOIN sys.synonyms AS sn
          ON sn.object_id = r.object_id
        JOIN sys.objects AS t
          ON t.object_id =
             CASE
                 WHEN r.type = 'SN'
                 AND  NOT
                      (
                            PARSENAME(sn.base_object_name, 4) IS NULL
                        AND PARSENAME(sn.base_object_name, 3) IS NULL
                      )
                 THEN NULL
                 WHEN r.type = 'SN'
                 AND  PARSENAME(sn.base_object_name, 2) IS NULL
                 THEN
                     ISNULL
                     (
                         OBJECT_ID(QUOTENAME(SCHEMA_NAME(sn.schema_id)) + N'.' + sn.base_object_name),
                         OBJECT_ID(N'dbo.' + sn.base_object_name)
                     )
                 WHEN r.type = 'SN'
                 THEN OBJECT_ID(sn.base_object_name)
                 ELSE r.object_id
             END
        WHERE d.referencing_class IN (1, 12)
        AND   d.referenced_class = 1
        AND   d.referenced_server_name IS NULL
        AND   d.referenced_database_name IS NULL
        AND   t.type IN ('V', 'IF');

        /*
        The walk is a loop over pairs of a root (a module saved OFF) and an
        object it reaches. Each step follows the edges only from the pairs the
        step before added, and adds only pairs not already in #reached, so an
        object that two paths reach is walked once for each root, and a cycle
        ends when a step adds nothing new. The loop needs no depth limit: it
        stops after at most one step for each object reached. A module saved
        OFF that reads a chain of 33 views to one that calls a method saved
        and failed with 1934 in the test.
        */
        INSERT
            #reached
        WITH
            (TABLOCK)
        (
            root_id,
            object_id,
            depth
        )
        SELECT DISTINCT
            root_id = so.object_id,
            object_id = e.to_id,
            depth = 1
        FROM #saved_off AS so
        JOIN #edge AS e
          ON e.from_id = so.object_id;

        SELECT
            @added = ROWCOUNT_BIG(),
            @depth = 1;

        WHILE @added > 0
        BEGIN
            INSERT
                #reached
            WITH
                (TABLOCK)
            (
                root_id,
                object_id,
                depth
            )
            SELECT DISTINCT
                root_id = r.root_id,
                object_id = e.to_id,
                depth = @depth + 1
            FROM #reached AS r
            JOIN #edge AS e
              ON e.from_id = r.object_id
            WHERE r.depth = @depth
            AND   NOT EXISTS
            (
                SELECT
                    1/0
                FROM #reached AS r2
                WHERE r2.root_id = r.root_id
                AND   r2.object_id = e.to_id
            );

            SELECT
                @added = ROWCOUNT_BIG(),
                @depth += 1;
        END;

        /* Each object reached is read once, however many paths reach it */
        INSERT
            #via_module
        WITH
            (TABLOCK)
        (
            object_id,
            definition_read,
            squeezed
        )
        SELECT
            object_id = ro.object_id,
            definition_read =
                CASE
                    WHEN m.definition IS NULL
                    THEN 0
                    ELSE 1
                END,
            squeezed = CONVERT(nvarchar(max), REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(m.definition, N' ', N''), NCHAR(9), N''), NCHAR(13), N''), NCHAR(10), N''), NCHAR(11), N''), NCHAR(12), N''), NCHAR(160), N'')) COLLATE Latin1_General_100_BIN2
        FROM
        (
            SELECT DISTINCT
                r.object_id
            FROM #reached AS r
        ) AS ro
        LEFT JOIN sys.sql_modules AS m
          ON m.object_id = ro.object_id;

        INSERT
            #via_method
        WITH
            (TABLOCK)
        (
            object_id,
            method
        )
        SELECT
            object_id = vm.object_id,
            method = p.method
        FROM #via_module AS vm
        CROSS JOIN
        (
            VALUES
                (N'exist'),
                (N'modify'),
                (N'nodes'),
                (N'query'),
                (N'value')
        ) AS p (method)
        WHERE vm.squeezed LIKE N'%.' + p.method + N'(%'
        OR    vm.squeezed LIKE N'%.[[]' + p.method + N'](%';

        INSERT
            #found_via
        WITH
            (TABLOCK)
        (
            object_id,
            via_id,
            method
        )
        SELECT
            object_id = r.root_id,
            via_id = r.object_id,
            method = vmt.method
        FROM #reached AS r
        JOIN #via_method AS vmt
          ON vmt.object_id = r.object_id;

        /*
        A name with a database or server part, through a synonym or written in
        the module, is not followed, and a module saved OFF that reaches a view
        or an inline function through one fails like any other. So each such
        name that a module saved OFF, or a view or inline function on its walk,
        reads goes to #far, and the step after this one keeps only the names
        whose object may take the caller's setting. A name that only modules
        saved ON read changes nothing. First the synonyms.
        */
        INSERT
            #far
        WITH
            (TABLOCK)
        (
            from_id,
            synonym_id,
            far_name,
            server_name,
            database_name
        )
        SELECT DISTINCT
            from_id = d.referencing_id,
            synonym_id = sn.object_id,
            far_name = sn.base_object_name,
            server_name = PARSENAME(sn.base_object_name, 4),
            database_name = PARSENAME(sn.base_object_name, 3)
        FROM sys.sql_expression_dependencies AS d
        JOIN sys.synonyms AS sn
          ON sn.object_id = d.referenced_id
        WHERE d.referencing_class IN (1, 12)
        AND   d.referenced_class = 1
        AND   d.referenced_server_name IS NULL
        AND   d.referenced_database_name IS NULL
        AND
        (
              PARSENAME(sn.base_object_name, 4) IS NOT NULL
           OR PARSENAME(sn.base_object_name, 3) IS NOT NULL
        )
        AND
        (
              EXISTS
              (
                  SELECT
                      1/0
                  FROM #saved_off AS so
                  WHERE so.object_id = d.referencing_id
              )
           OR EXISTS
              (
                  SELECT
                      1/0
                  FROM #reached AS r
                  WHERE r.object_id = d.referencing_id
              )
        );

        /*
        Then the names written in the module, rebuilt from the dependency
        columns. A name written with an empty schema part (db..v) has an empty
        string there, not NULL, and is rebuilt with the empty part, so the
        step below sees that the name has no schema part and keeps it.
        */
        INSERT
            #far
        WITH
            (TABLOCK)
        (
            from_id,
            synonym_id,
            far_name,
            server_name,
            database_name
        )
        SELECT DISTINCT
            from_id = wd.referencing_id,
            synonym_id = NULL,
            far_name =
                ISNULL(QUOTENAME(wd.referenced_server_name) + N'.', N'') +
                ISNULL(QUOTENAME(wd.referenced_database_name), N'') +
                N'.' +
                ISNULL(QUOTENAME(NULLIF(wd.referenced_schema_name, N'')), N'') +
                N'.' +
                QUOTENAME(wd.referenced_entity_name),
            server_name = wd.referenced_server_name,
            database_name = wd.referenced_database_name
        FROM sys.sql_expression_dependencies AS wd
        WHERE wd.referencing_class IN (1, 12)
        AND   wd.referenced_class = 1
        AND
        (
              wd.referenced_server_name IS NOT NULL
           OR wd.referenced_database_name IS NOT NULL
        )
        /*
        An xml method called on a column, alias.column.value(...), is stored
        as a three-part name whose database part is the alias. A three-part
        name that ends in a method name, in a database that is not on this
        instance (HAS_DBACCESS gives NULL, for every caller), is that call.
        */
        AND   NOT
              (
                    wd.referenced_entity_name IN (N'value', N'query', N'exist', N'nodes', N'modify')
                AND wd.referenced_server_name IS NULL
                AND HAS_DBACCESS(wd.referenced_database_name) IS NULL
              )
        AND
        (
              EXISTS
              (
                  SELECT
                      1/0
                  FROM #saved_off AS so
                  WHERE so.object_id = wd.referencing_id
              )
           OR EXISTS
              (
                  SELECT
                      1/0
                  FROM #reached AS r
                  WHERE r.object_id = wd.referencing_id
              )
        );

        /*
        A table runs no code, a procedure, a scalar function and a
        multi-statement function run with the setting they were saved with,
        and an extended procedure (type X, such as master.dbo.xp_regread) is
        compiled code, not T-SQL, so a far name for one of them cannot fail
        because its caller is OFF. OBJECT_ID finds an extended procedure by
        its dbo or sys name, though sys.objects in master does not list it. A
        view, an inline function and a synonym (a synonym for a synonym fails
        too) take the caller's setting, and a name the check cannot find may
        be any of them. So a name is dropped from #far only when it has no
        server part, the caller can open its database, it has a schema part,
        and OBJECT_ID finds it as a table, a procedure, a scalar function, a
        multi-statement function or an extended procedure. The CASE tests them
        in that order, so
        OBJECT_ID never runs on a database the caller cannot open (it raises
        error 916 there), and a name with a server part, a database that is
        not there or one the caller cannot open stays. A name with an empty
        schema part (db..t) stays too: the server finds it in the default
        schema of each caller in that database, so the object this check finds
        is not always the one the module's caller reaches.
        */
        DELETE
            f
        FROM #far AS f
        WHERE
            CASE
                WHEN f.server_name IS NOT NULL
                THEN 0
                WHEN ISNULL(HAS_DBACCESS(f.database_name), 0) <> 1
                THEN 0
                WHEN PARSENAME(f.far_name, 2) IS NULL
                THEN 0
                WHEN OBJECT_ID(f.far_name, N'U') IS NOT NULL
                THEN 1
                WHEN OBJECT_ID(f.far_name, N'P') IS NOT NULL
                THEN 1
                WHEN OBJECT_ID(f.far_name, N'FN') IS NOT NULL
                THEN 1
                WHEN OBJECT_ID(f.far_name, N'TF') IS NOT NULL
                THEN 1
                WHEN OBJECT_ID(f.far_name, N'X') IS NOT NULL
                THEN 1
                ELSE 0
            END = 1;

        IF EXISTS
        (
            SELECT
                1/0
            FROM #far AS f
        )
        BEGIN
            SELECT
                @status = 'unavailable',
                @reason_far = N'a module saved with QUOTED_IDENTIFIER OFF, or a view or inline function it reads, reads a name with a database or server part, through a synonym or written in it, that the walk does not follow and that may take the caller''s setting (not a table, procedure, scalar function, multi-statement function or extended procedure, named with a schema part and found in a database on this instance that the caller can open), so the check cannot say whether it reaches an xml method';
        END;

        /*
        A view or an inline function on the walk with no readable text
        (WITH ENCRYPTION, or the caller cannot read its text) may call a
        method, so the check cannot say ok.
        */
        IF EXISTS
        (
            SELECT
                1/0
            FROM #via_module AS vm
            WHERE vm.definition_read = 0
        )
        BEGIN
            SELECT
                @status = 'unavailable',
                @reason_walk = N'a view or inline function that a module saved with QUOTED_IDENTIFIER OFF reads has no readable text (WITH ENCRYPTION, or the caller cannot read its text), so the walk through views cannot say whether it calls an xml method';
        END;

        IF EXISTS
        (
            SELECT
                1/0
            FROM #saved_off AS so
            WHERE so.definition_read = 0
        )
        BEGIN
            SELECT
                @status = 'unavailable',
                @reason = N'a module saved with QUOTED_IDENTIFIER OFF has no readable text (WITH ENCRYPTION, or the caller cannot read its text), so the check cannot say whether it calls an xml method';
        END;
    END;

    SELECT
        @result =
        (
            SELECT
                status = @status,
                [continue] =
                    CONVERT
                    (
                        bit,
                        CASE
                            WHEN @status = 'ok'
                            AND  NOT EXISTS
                                 (
                                     SELECT
                                         1/0
                                     FROM #found AS f
                                 )
                            AND  NOT EXISTS
                                 (
                                     SELECT
                                         1/0
                                     FROM #found_via AS fv
                                 )
                            THEN 1
                            ELSE 0
                        END
                    ),
                saved_off =
                (
                    SELECT
                        COUNT_BIG(*)
                    FROM #saved_off AS so
                ),
                modules =
                    JSON_QUERY
                    (
                        ISNULL
                        (
                            (
                                SELECT
                                    [schema] = so.schema_name,
                                    name = so.object_name,
                                    type = so.object_type,
                                    methods =
                                        JSON_QUERY
                                        (
                                            (
                                                SELECT
                                                    N'[' +
                                                    STRING_AGG(N'"' + am.method + N'"', N',')
                                                        WITHIN GROUP (ORDER BY am.method) +
                                                    N']'
                                                FROM
                                                (
                                                    SELECT
                                                        f.method
                                                    FROM #found AS f
                                                    WHERE f.object_id = so.object_id

                                                    UNION

                                                    SELECT
                                                        fv.method
                                                    FROM #found_via AS fv
                                                    WHERE fv.object_id = so.object_id
                                                ) AS am
                                            )
                                        ),
                                    via =
                                        JSON_QUERY
                                        (
                                            ISNULL
                                            (
                                                (
                                                    SELECT
                                                        [schema] = vs.name,
                                                        name = vo.name
                                                    FROM sys.objects AS vo
                                                    JOIN sys.schemas AS vs
                                                      ON vs.schema_id = vo.schema_id
                                                    WHERE EXISTS
                                                    (
                                                        SELECT
                                                            1/0
                                                        FROM #found_via AS fv
                                                        WHERE fv.object_id = so.object_id
                                                        AND   fv.via_id = vo.object_id
                                                    )
                                                    ORDER BY
                                                        vs.name,
                                                        vo.name
                                                    FOR
                                                        JSON
                                                        PATH
                                                ),
                                                N'[]'
                                            )
                                        )
                                FROM #saved_off AS so
                                WHERE EXISTS
                                (
                                    SELECT
                                        1/0
                                    FROM #found AS f
                                    WHERE f.object_id = so.object_id
                                )
                                OR    EXISTS
                                (
                                    SELECT
                                        1/0
                                    FROM #found_via AS fv
                                    WHERE fv.object_id = so.object_id
                                )
                                ORDER BY
                                    so.schema_name,
                                    so.object_name
                                FOR
                                    JSON
                                    PATH,
                                    INCLUDE_NULL_VALUES
                            ),
                            N'[]'
                        )
                    ),
                unread =
                    JSON_QUERY
                    (
                        ISNULL
                        (
                            (
                                SELECT
                                    [schema] = u.schema_name,
                                    name = u.object_name,
                                    type = u.object_type
                                FROM
                                (
                                    SELECT
                                        schema_name = so.schema_name,
                                        object_name = so.object_name,
                                        object_type = so.object_type
                                    FROM #saved_off AS so
                                    WHERE so.definition_read = 0

                                    UNION ALL

                                    SELECT
                                        schema_name = vs.name,
                                        object_name = vo.name,
                                        object_type = vo.type_desc
                                    FROM #via_module AS vm
                                    JOIN sys.objects AS vo
                                      ON vo.object_id = vm.object_id
                                    JOIN sys.schemas AS vs
                                      ON vs.schema_id = vo.schema_id
                                    WHERE vm.definition_read = 0

                                    UNION ALL

                                    SELECT
                                        schema_name = fs.name,
                                        object_name = fo.name,
                                        object_type = fo.type_desc
                                    FROM
                                    (
                                        SELECT DISTINCT
                                            f.synonym_id
                                        FROM #far AS f
                                    ) AS fd
                                    JOIN sys.objects AS fo
                                      ON fo.object_id = fd.synonym_id
                                    JOIN sys.schemas AS fs
                                      ON fs.schema_id = fo.schema_id

                                    UNION ALL

                                    SELECT DISTINCT
                                        schema_name = NULL,
                                        object_name = fw.far_name,
                                        object_type = N'NAME WITH A DATABASE OR SERVER PART'
                                    FROM #far AS fw
                                    WHERE fw.synonym_id IS NULL
                                ) AS u
                                ORDER BY
                                    u.schema_name,
                                    u.object_name
                                FOR
                                    JSON
                                    PATH,
                                    INCLUDE_NULL_VALUES
                            ),
                            N'[]'
                        )
                    ),
                reasons =
                    JSON_QUERY
                    (
                        (
                            SELECT
                                N'[' +
                                ISNULL
                                (
                                    STRING_AGG(N'"' + STRING_ESCAPE(rs.reason, 'json') + N'"', N',')
                                        WITHIN GROUP (ORDER BY rs.n),
                                    N''
                                ) +
                                N']'
                            FROM
                            (
                                VALUES
                                    (1, @reason),
                                    (2, @reason_walk),
                                    (3, @reason_far)
                            ) AS rs (n, reason)
                            WHERE rs.reason IS NOT NULL
                        )
                    )
            FOR
                JSON
                PATH,
                WITHOUT_ARRAY_WRAPPER,
                INCLUDE_NULL_VALUES
        );

    SELECT
        result = @result;
END;
GO
