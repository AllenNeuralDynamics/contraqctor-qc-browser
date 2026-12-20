using Qc.Core.Agent;

namespace Qc.Core.Tests;

public class ReadOnlySqlTests
{
    private static string Accepted(string sql)
    {
        var check = ReadOnlySql.Check(sql);
        Assert.True(check.Ok, $"rejected `{sql}`: {check.Problem}");
        return check.Statement!;
    }

    private static string Rejected(string sql)
    {
        var check = ReadOnlySql.Check(sql);
        Assert.False(check.Ok, $"accepted `{sql}`");
        Assert.Null(check.Statement);
        return check.Problem!;
    }

    [Theory]
    [InlineData("SELECT 1")]
    [InlineData("select * from sessions")]
    [InlineData("WITH f AS (SELECT * FROM results WHERE status = 'failed') SELECT count(*) FROM f")]
    [InlineData("  \n SELECT \"key\", status FROM results")]
    public void AcceptsASingleSelectOrWith(string sql) => Accepted(sql);

    [Fact]
    public void StripsCommentsAndATrailingSemicolon()
    {
        Assert.Equal("SELECT   1", Accepted("-- the count\nSELECT /* one */ 1 ;  \n"));
        Assert.Equal("SELECT 1", Accepted("/* a /* nested */ comment */ SELECT 1;"));
    }

    [Fact]
    public void KeepsCommentMarkersInsideStrings()
    {
        Assert.Equal("SELECT '--x', '/*y*/' AS \"a--b\"", Accepted("SELECT '--x', '/*y*/' AS \"a--b\""));
    }

    [Theory]
    [InlineData("DROP TABLE x")]
    [InlineData("SELECT 1; SELECT 2")]
    [InlineData("SELECT 1; DROP TABLE sessions")]
    [InlineData("SELECT 1;\n-- c\n;x")]
    [InlineData("")]
    [InlineData("   -- only a comment")]
    [InlineData("SHOW TABLES")]
    [InlineData("(SELECT 1)")]
    public void RejectsAnythingButOneSelectOrWith(string sql) => Rejected(sql);

    [Fact]
    public void ExplainsWhy()
    {
        Assert.Contains("one statement", Rejected("SELECT 1; SELECT 2"));
        Assert.Contains("SELECT or WITH", Rejected("DROP TABLE x"));
    }

    [Theory]
    [InlineData("WITH x AS (SELECT 1) COPY x TO 'out.csv'", "COPY")]
    [InlineData("SELECT 1 FROM sessions WHERE 1 = 1 AND ATTACH", "ATTACH")]
    [InlineData("WITH a AS (SELECT 1) INSERT INTO t SELECT * FROM a", "INSERT")]
    [InlineData("SELECT * FROM sessions /* x */ ; -- y", null)]
    [InlineData("WITH a AS (DELETE FROM t RETURNING *) SELECT * FROM a", "DELETE")]
    [InlineData("select 1 where exists (select 1) and pragma", "PRAGMA")]
    [InlineData("select install", "INSTALL")]
    [InlineData("select load", "LOAD")]
    [InlineData("select set", "SET")]
    [InlineData("select create", "CREATE")]
    [InlineData("select update", "UPDATE")]
    [InlineData("select drop", "DROP")]
    [InlineData("select alter", "ALTER")]
    [InlineData("select export", "EXPORT")]
    public void RejectsStatementKeywordsAnywhere(string sql, string? keyword)
    {
        if (keyword is null)
        {
            Accepted(sql);
            return;
        }
        Assert.Contains(keyword, Rejected(sql));
    }

    [Fact]
    public void KeywordsInsideStringsAndQuotedNamesAreData()
    {
        Accepted("SELECT * FROM results WHERE message ILIKE '%drop%; copy it'");
        Accepted("SELECT \"set\" FROM (SELECT 1 AS \"set\")");
    }

    [Theory]
    [InlineData("SELECT * FROM read_parquet('https://x/y.parquet')")]
    [InlineData("SELECT * FROM READ_CSV('a.csv')")]
    [InlineData("SELECT * FROM read_json ('a.json')")]
    [InlineData("SELECT * FROM read_text('a')")]
    [InlineData("SELECT * FROM \"read_parquet\"('a')")]
    [InlineData("SELECT * FROM read_csv_auto('a.csv')")]
    [InlineData("SELECT * FROM 'https://x/y.parquet'")]
    [InlineData("SELECT * FROM sessions JOIN 'a.csv' USING (session_id)")]
    [InlineData("SELECT * FROM query('SELECT 1')")]
    public void RejectsReadingFilesOutsideTheViews(string sql) => Rejected(sql);

    [Theory]
    [InlineData("SELECT * FROM \"https://x/y.parquet\"")]
    [InlineData("SELECT * FROM \"data.csv\"")]
    [InlineData("SELECT * FROM sessions, 'x.parquet'")]
    [InlineData("SELECT * FROM sessions s, results r, \"x.csv\"")]
    [InlineData("SELECT * FROM sessions UNION ALL TABLE 'x'")]
    [InlineData("WITH t AS (SELECT 1) TABLE 'x'")]
    [InlineData("SELECT * FROM main.'x'")]
    [InlineData("SELECT * FROM main.sessions")]
    [InlineData("SELECT * FROM other_table")]
    [InlineData("SELECT * FROM sessions JOIN results ON true, 'x.parquet'")]
    [InlineData("SELECT * FROM (SELECT 1) t, 'x.parquet'")]
    [InlineData("SELECT * FROM (SELECT * FROM 'x.parquet')")]
    [InlineData("SELECT (SELECT count(*) FROM \"x.csv\")")]
    [InlineData("SELECT * FROM ('x.parquet')")]
    [InlineData("SELECT * FROM (TABLE 'x')")]
    [InlineData("SELECT * FROM (FROM 'x')")]
    [InlineData("SELECT * FROM sessions WHERE session_id IN (FROM 'x')")]
    [InlineData("SELECT * FROM some_function('x')")]
    [InlineData("SELECT * FROM sessions, LATERAL 'x'")]
    [InlineData("WITH \"a.b\" AS (SELECT 1) SELECT * FROM \"a.b\"")]
    [InlineData("SELECT 1 AS a, y AS (SELECT 1) FROM y")]
    [InlineData("WITH t AS (SELECT 1) SELECT * FROM t, u")]
    public void AllowsOnlyTheCacheViewsAsTables(string sql) => Assert.Contains("table", Rejected(sql));

    [Theory]
    [InlineData("SELECT 1FROM 'x.csv'")]
    [InlineData("SELECT * FROM sessions CROSS 1JOIN 'x.csv'")]
    [InlineData("SELECT 1.5FROM 'x.csv'")]
    [InlineData("SELECT 1e5FROM 'x.csv'")]
    [InlineData("SELECT 1_000FROM 'x.csv'")]
    [InlineData("SELECT * FROM sessions WHERE 1=1UNION ALL SELECT * FROM 'x.csv'")]
    public void KeywordsRightAfterANumberStillCount(string sql) => Assert.Contains("table", Rejected(sql));

    [Theory]
    [InlineData("SELECT 1e5, 2.5E-3, 1_000 FROM results")]
    [InlineData("SELECT 1E+2, .5, 3. FROM results")]
    [InlineData("SELECT 1AS one FROM sessions")]
    public void NumbersStillRead(string sql) => Accepted(sql);

    [Theory]
    [InlineData("SELECT current_setting('x')")]
    [InlineData("SELECT * FROM duckdb_settings()")]
    [InlineData("SELECT * FROM sessions WHERE 1 IN (SELECT 1 FROM duckdb_secrets())")]
    [InlineData("SELECT duckdb_settings()")]
    [InlineData("SELECT * FROM pragma_version()")]
    [InlineData("SELECT pragma_version()")]
    [InlineData("SELECT which_secret('s3://x', 's3')")]
    public void RejectsFunctionsThatExposeTheEngine(string sql) => Rejected(sql);

    [Theory]
    [InlineData("WITH t AS (SELECT * FROM results) SELECT * FROM t")]
    [InlineData("WITH RECURSIVE t (n) AS (SELECT 1) SELECT * FROM t")]
    [InlineData("WITH a AS (SELECT 1), b AS MATERIALIZED (SELECT * FROM a) SELECT * FROM a, b")]
    [InlineData("SELECT * FROM (SELECT session_id FROM sessions) s")]
    [InlineData("SELECT * FROM results WHERE status = 'failed'")]
    [InlineData("SELECT * FROM \"SESSIONS\" JOIN Results USING (session_id) LEFT JOIN metrics m ON m.key = results.key AND m.instance = results.instance")]
    [InlineData("SELECT s.rig_name, count(*) FROM sessions s, results r WHERE s.session_id = r.session_id GROUP BY s.rig_name, 'x' ORDER BY 1, 2")]
    [InlineData("SELECT * FROM sessions, LATERAL (SELECT 1)")]
    [InlineData("SELECT * FROM range(10)")]
    [InlineData("SELECT * FROM generate_series(1, 3), unnest([1, 2])")]
    [InlineData("SELECT unnest(['a', 'b']), list_value('x', 'y')")]
    [InlineData("SELECT * FROM sessions UNION ALL TABLE sessions")]
    public void AllowsTheViewsCtesAndSubqueries(string sql) => Accepted(sql);

    [Theory]
    [InlineData("SELECT 'a")]
    [InlineData("SELECT \"a")]
    [InlineData("SELECT 1 /* open")]
    [InlineData("SELECT $1")]
    [InlineData("SELECT $$drop$$")]
    public void RejectsWhatItCannotReadSafely(string sql) => Rejected(sql);

    [Fact]
    public void WrapsTheStatementToCapTheRows()
    {
        Assert.Equal(200, ReadOnlySql.MaxRows);
        Assert.Equal("SELECT * FROM (\nSELECT 1\n) LIMIT 201", ReadOnlySql.Wrap("SELECT 1"));
    }
}
