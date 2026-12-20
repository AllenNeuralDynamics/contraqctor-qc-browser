using Qc.Core.Cache;

namespace Qc.Core.Tests;

public class CacheSqlTests
{
    private static readonly Uri CacheRoot = new("https://data.example.org/qc/cache/");

    private static Manifest ManifestWith(
        IReadOnlyList<string>? sessions = null,
        IReadOnlyList<string>? results = null,
        IReadOnlyList<string>? metrics = null) =>
        new(1, new Dictionary<string, IReadOnlyList<string>>
        {
            ["sessions"] = sessions ?? [],
            ["results"] = results ?? [],
            ["metrics"] = metrics ?? [],
        }, null);

    private static SessionFilter NoFilter(int limit = 60, int offset = 0) => new(null, null, [], [], null, limit, offset);

    [Fact]
    public void LatestViewsKeepsTheLatestRunOfEachSession()
    {
        var sql = CacheSql.LatestViews(
            ManifestWith(["sessions/a.parquet", "sessions/b.parquet"], ["results/a.parquet"], ["metrics/a.parquet"]),
            CacheRoot);

        Assert.Equal(
            "CREATE OR REPLACE VIEW sessions AS SELECT * FROM read_parquet(["
            + "'https://data.example.org/qc/cache/sessions/a.parquet', 'https://data.example.org/qc/cache/sessions/b.parquet'"
            + "]) QUALIFY row_number() OVER (PARTITION BY session_id ORDER BY created DESC, run_id DESC) = 1;\n"
            + "CREATE OR REPLACE VIEW results AS SELECT * EXCLUDE (filename) FROM read_parquet(["
            + "'https://data.example.org/qc/cache/results/a.parquet'"
            + "], filename = true) WHERE run_id IN (SELECT run_id FROM sessions)"
            + " QUALIFY dense_rank() OVER (PARTITION BY session_id, run_id ORDER BY filename) = 1;\n"
            + "CREATE OR REPLACE VIEW metrics AS SELECT * EXCLUDE (filename) FROM read_parquet(["
            + "'https://data.example.org/qc/cache/metrics/a.parquet'"
            + "], filename = true) WHERE run_id IN (SELECT run_id FROM sessions)"
            + " QUALIFY dense_rank() OVER (PARTITION BY session_id, run_id ORDER BY filename) = 1;",
            sql);
    }

    [Fact]
    public void LatestViewsBreaksTiesOnCreatedByRunId()
    {
        // two runs of a session created at the same instant: the greater run_id wins, every time
        var sql = CacheSql.LatestViews(ManifestWith(["sessions/a.parquet"]), CacheRoot);

        Assert.Contains("PARTITION BY session_id ORDER BY created DESC, run_id DESC", sql);
    }

    [Fact]
    public void LatestViewsGivesEmptyTypedViewsForTablesWithoutParts()
    {
        var sql = CacheSql.LatestViews(ManifestWith(), CacheRoot);

        Assert.DoesNotContain("read_parquet", sql);
        Assert.Contains(
            "CREATE OR REPLACE VIEW sessions AS SELECT CAST(NULL AS VARCHAR) AS \"run_id\", CAST(NULL AS VARCHAR) AS \"session_id\",",
            sql);
        Assert.Contains("CAST(NULL AS TIMESTAMPTZ) AS \"created\"", sql);
        Assert.Contains("CAST(NULL AS INTEGER) AS \"passed\"", sql);
        Assert.Contains("CAST(NULL AS DOUBLE) AS \"value\"", sql);
        Assert.Contains("CAST(NULL AS INTEGER) AS \"artifact_count\" LIMIT 0;", sql);
    }

    [Fact]
    public void LatestViewsTreatsAMissingTableAsEmpty()
    {
        var manifest = new Manifest(1, new Dictionary<string, IReadOnlyList<string>>
        {
            ["sessions"] = ["sessions/a.parquet"],
        }, null);

        var sql = CacheSql.LatestViews(manifest, CacheRoot);

        Assert.Contains("CREATE OR REPLACE VIEW results AS SELECT CAST(NULL AS VARCHAR) AS \"run_id\"", sql);
        Assert.Contains("CREATE OR REPLACE VIEW metrics AS SELECT CAST(NULL AS VARCHAR) AS \"run_id\"", sql);
    }

    [Fact]
    public void LatestViewsEscapesPartPaths()
    {
        var sql = CacheSql.LatestViews(ManifestWith(["sessions/it's here.parquet"]), CacheRoot);

        Assert.Contains("'https://data.example.org/qc/cache/sessions/it%27s%20here.parquet'", sql);
    }

    [Theory]
    [InlineData("../outside.parquet")]
    [InlineData("sessions/./a.parquet")]
    [InlineData("https://elsewhere.example.org/a.parquet")]
    [InlineData("/rooted.parquet")]
    [InlineData("")]
    public void LatestViewsKeepsPartsInsideTheCache(string part)
    {
        Assert.Throws<InvalidDataException>(() => CacheSql.LatestViews(ManifestWith([part]), CacheRoot));
    }

    [Fact]
    public void SessionsWithoutFiltersPagesTheNewestFirst()
    {
        Assert.Equal(
            "SELECT session_id, run_id, asset_name, session_date AS \"date\", rig_name, subject_id"
            + " FROM sessions WHERE true ORDER BY \"date\" DESC NULLS LAST, session_id LIMIT 60 OFFSET 120",
            CacheSql.Sessions(NoFilter(60, 120)));
    }

    [Fact]
    public void SessionsEscapesEveryLiteralOfTheFilter()
    {
        var filter = new SessionFilter(
            new DateTimeOffset(2026, 1, 2, 3, 4, 5, TimeSpan.FromHours(-8)),
            new DateTimeOffset(2026, 2, 1, 0, 0, 0, TimeSpan.Zero),
            ["rig-1", "O'Brien's rig"],
            ["000'1"],
            "1.0'0",
            30,
            0);

        Assert.Equal(
            "SELECT session_id, run_id, asset_name, session_date AS \"date\", rig_name, subject_id"
            + " FROM sessions"
            + " WHERE session_date >= TIMESTAMPTZ '2026-01-02 11:04:05.000000+00'"
            + " AND session_date <= TIMESTAMPTZ '2026-02-01 00:00:00.000000+00'"
            + " AND rig_name IN ('rig-1', 'O''Brien''s rig')"
            + " AND subject_id IN ('000''1')"
            + " AND contract_version = '1.0''0'"
            + " ORDER BY \"date\" DESC NULLS LAST, session_id LIMIT 30 OFFSET 0",
            CacheSql.Sessions(filter));
    }

    [Fact]
    public void SessionsDateIsTheSessionDateOnlySoUndatedSessionsSortLast()
    {
        // a session whose metadata could not be read has no session_date; the time the results were
        // written (created) is not its date, so it has none and sorts after every dated session
        var sql = CacheSql.Sessions(NoFilter(60, 0));

        Assert.DoesNotContain("created", sql);
        Assert.Contains("session_date AS \"date\"", sql);
        Assert.Contains("ORDER BY \"date\" DESC NULLS LAST", sql);
    }

    [Fact]
    public void SessionSelectsOneSessionById()
    {
        Assert.Equal(
            "SELECT session_id, run_id, asset_name, session_date AS \"date\", rig_name, subject_id"
            + " FROM sessions WHERE session_id = 'O''Brien_1'",
            CacheSql.Session("O'Brien_1"));
    }

    [Theory]
    [InlineData(0, 0)]
    [InlineData(10, -1)]
    public void SessionsRejectsABadPage(int limit, int offset)
    {
        Assert.Throws<ArgumentOutOfRangeException>(() => CacheSql.Sessions(NoFilter(limit, offset)));
    }

    [Fact]
    public void ResultsForSelectsTheCellInputsOfTheSessions()
    {
        Assert.Equal(
            "SELECT session_id, \"key\", stream_path, instance, status, message FROM results"
            + " WHERE session_id IN ('a', 'b''c') ORDER BY session_id, \"key\", instance",
            CacheSql.ResultsFor(["a", "b'c"]));
    }

    [Fact]
    public void ResultsForOneKeyFiltersOnTheKey()
    {
        Assert.Equal(
            "SELECT session_id, \"key\", stream_path, instance, status, message FROM results"
            + " WHERE \"key\" = 'RigQc.test_it''s' AND session_id IN ('a') ORDER BY session_id, \"key\", instance",
            CacheSql.ResultsFor(["a"], "RigQc.test_it's"));
    }

    [Fact]
    public void ResultsAndMetricsPartitionTheirDedupeBySessionSoSessionFiltersArePushedDown()
    {
        var sql = CacheSql.LatestViews(ManifestWith(["sessions/a.parquet"], ["results/a.parquet"], ["metrics/a.parquet"]), CacheRoot);

        Assert.Equal(2, sql.Split("OVER (PARTITION BY session_id, run_id ORDER BY filename)").Length - 1);
        Assert.DoesNotContain("PARTITION BY run_id", sql);
    }

    [Fact]
    public void ResultsForNoSessionsSelectsNothing()
    {
        Assert.Contains("WHERE false", CacheSql.ResultsFor([]));
    }

    [Fact]
    public void MetricsForSelectsTheMetricsOfAKey()
    {
        Assert.Equal(
            "SELECT session_id, instance, name, \"value\", unit, \"min\", \"max\" FROM metrics"
            + " WHERE \"key\" = 'EventsQc.test_rate @ it''s' AND session_id IN ('a')"
            + " ORDER BY session_id, instance, name",
            CacheSql.MetricsFor("EventsQc.test_rate @ it's", ["a"]));
    }

    [Fact]
    public void MetricsForNoSessionsSelectsNothing()
    {
        Assert.Contains("AND false", CacheSql.MetricsFor("k", []));
    }

    [Fact]
    public void FacetsListsTheRigsSubjectsAndContractVersionsOfTheLatestSessions()
    {
        Assert.Equal(
            "SELECT 'rig' AS facet, rig_name AS \"value\" FROM sessions WHERE rig_name IS NOT NULL"
            + " UNION SELECT 'subject', subject_id FROM sessions WHERE subject_id IS NOT NULL"
            + " UNION SELECT 'contract', contract_version FROM sessions WHERE contract_version IS NOT NULL",
            CacheSql.Facets());
    }

    [Fact]
    public void LiteralDoublesSingleQuotes()
    {
        Assert.Equal("'it''s'''", CacheSql.Literal("it's'"));
    }
}
