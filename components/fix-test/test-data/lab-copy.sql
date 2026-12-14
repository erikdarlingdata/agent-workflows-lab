/*
The copy that the live tests of fix-test run on.

Run it once, as a login that can create a database, on a test instance:

    sqlcmd -S <your test instance> -E -b -i components/fix-test/test-data/lab-copy.sql -v copy_db=AgentWorkflowsLabCopy

It creates the database if it does not exist, sets the extended property
agent_workflows_copy on it, and fills a table shaped like the StackOverflow2013
dbo.Posts with 5000 generated rows. It touches no other database, and it is safe to run
again: the table is filled only when it is empty.

It does not install sp_CompareQueryVariants. Install it in master, with sqlcmd -I, from
the public DarlingData repository (sp_CompareQueryVariants/sp_CompareQueryVariants.sql):

    sqlcmd -S <your test instance> -E -b -I -d master -i sp_CompareQueryVariants.sql

The step is tested against DarlingData commit b48695547c1514f5f66b0058939e3254692a1ab5 of dev (version 1.12). install.sql prints
the SHA-256 8DC606EB9EA09359F45CD2BC05CD80639F0855E995D4A6C5F53CA56FD38FB0C0 for it.

Then run components/fix-test/install.sql. The copy holds no object of that name: the step
calls dbo.sp_CompareQueryVariants from the copy, and the procedure of master runs there.
*/
:on error exit
GO

IF DB_ID(N'$(copy_db)') IS NULL
BEGIN
    CREATE DATABASE [$(copy_db)];
END;
GO

USE [$(copy_db)];
GO

/*
The marker that fix-test checks before it runs anything
*/
DECLARE
    @marker nvarchar(300) = CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + DB_NAME();

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.extended_properties AS ep
    WHERE ep.class = 0
    AND   ep.name = N'agent_workflows_copy'
)
BEGIN
    EXECUTE sys.sp_addextendedproperty
        @name = N'agent_workflows_copy',
        @value = @marker;
END;
GO

/*
dbo.Posts as StackOverflow2013 has it, with test rows only
*/
IF OBJECT_ID(N'dbo.Posts', N'U') IS NULL
BEGIN
    CREATE TABLE
        dbo.Posts
    (
        Id integer NOT NULL,
        AcceptedAnswerId integer NULL,
        AnswerCount integer NULL,
        Body nvarchar(max) NOT NULL,
        ClosedDate datetime NULL,
        CommentCount integer NULL,
        CommunityOwnedDate datetime NULL,
        CreationDate datetime NOT NULL,
        FavoriteCount integer NULL,
        LastActivityDate datetime NOT NULL,
        LastEditDate datetime NULL,
        LastEditorDisplayName nvarchar(40) NULL,
        LastEditorUserId integer NULL,
        OwnerUserId integer NULL,
        ParentId integer NULL,
        PostTypeId integer NOT NULL,
        Score integer NOT NULL,
        Tags nvarchar(150) NULL,
        Title nvarchar(250) NULL,
        ViewCount integer NOT NULL,
        CONSTRAINT
            PK_Posts_Id
        PRIMARY KEY CLUSTERED
            (Id)
    );
END;
GO

IF NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.Posts AS p
)
BEGIN
    WITH
        numbers AS
    (
        SELECT TOP (5000)
            n =
                ROW_NUMBER() OVER
                (
                    ORDER BY
                        (SELECT NULL)
                )
        FROM sys.all_objects AS a
        CROSS JOIN sys.all_objects AS b
    )
    INSERT
        dbo.Posts
    (
        Id,
        Body,
        CommentCount,
        CreationDate,
        LastActivityDate,
        OwnerUserId,
        PostTypeId,
        Score,
        Tags,
        Title,
        ViewCount
    )
    SELECT
        n.n,
        N'Body of post ' + CONVERT(nvarchar(10), n.n),
        n.n % 7,
        DATEADD(MINUTE, n.n, CONVERT(datetime, '20130101', 112)),
        DATEADD(MINUTE, n.n + 5, CONVERT(datetime, '20130101', 112)),
        CASE
            WHEN n.n % 97 = 0
            THEN NULL
            ELSE n.n % 50 + 1
        END,
        n.n % 2 + 1,
        (n.n * 7) % 100 - 10,
        N'<sql-server><test' + CONVERT(nvarchar(10), n.n % 5) + N'>',
        N'Post ' + CONVERT(nvarchar(10), n.n),
        (n.n * 13) % 1000
    FROM numbers AS n;
END;
GO
