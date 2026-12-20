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
