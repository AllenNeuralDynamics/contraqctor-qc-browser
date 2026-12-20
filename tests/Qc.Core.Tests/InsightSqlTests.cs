using Qc.Core.Cache;
using Qc.Core.Insights;

namespace Qc.Core.Tests;

public class InsightSqlTests
{
    // a fixed filter: two rigs, one experimenter with a quote, and a contract version
    private static readonly SessionFilter Filter = new(null, null, ["rig-01", "rig-02"], [], ["O'Hara"], [], "2.0.0", 60, 0);

    private const string Where =
        "rig_name IN ('rig-01', 'rig-02') AND list_has_any(experimenter, ['O''Hara']) AND contract_version = '2.0.0'";

    [Fact]
    public void TheSessionsQueryUsesTheSharedCondition()
    {
        Assert.Equal(Where, CacheSql.Where(Filter));
        Assert.Equal("true", CacheSql.Where(new SessionFilter(null, null, [], [], [], [], null, 1, 0)));
        Assert.Contains($" WHERE {Where} ORDER BY", CacheSql.Sessions(Filter));
    }

    [Fact]
    public void RigHealthReadsOnlyTheSessionsTableByWeek()
    {
        var sql = InsightSql.RigHealth(Filter, byDay: false, offsetSeconds: -28800);
        Assert.Equal(
            "WITH s AS (SELECT rig_name AS rig, CAST(floor((epoch(session_date) + -28800) / 86400) AS BIGINT) AS d,"
            + " (coalesce(failed, 0) + coalesce(\"error\", 0)) > 0 AS failing FROM sessions"
            + $" WHERE {Where} AND session_date IS NOT NULL AND rig_name IS NOT NULL AND rig_name <> ''),"
            + " b AS (SELECT rig, (d - ((d % 7 + 7 + 3) % 7)) AS bucket, failing FROM s),"
            + " m AS (SELECT max(bucket) AS last FROM b)"
            + " SELECT rig, bucket, count(*) AS n, count(*) FILTER (WHERE failing) AS k FROM b, m"
            + " WHERE bucket > m.last - 182 GROUP BY rig, bucket ORDER BY rig, bucket",
            sql);
        Assert.DoesNotContain("results", sql);
        Assert.DoesNotContain("metrics", sql);
    }

    [Fact]
    public void RigHealthByDayKeepsTheNewest31Days()
    {
        var sql = InsightSql.RigHealth(Filter, byDay: true, offsetSeconds: 0);
        Assert.Contains("b AS (SELECT rig, d AS bucket, failing FROM s)", sql);
        Assert.Contains("WHERE bucket > m.last - 31 GROUP BY", sql);
    }

    [Fact]
    public void WeeksStartOnMonday()
    {
        // 1970-01-01 (day 0) was a Thursday: its week starts on Monday 1969-12-29 (day -3)
        Assert.Equal(new DateOnly(1969, 12, 29), InsightSql.WeekOf(new DateOnly(1970, 1, 1)));
        Assert.Equal(new DateOnly(2026, 9, 7), InsightSql.WeekOf(new DateOnly(2026, 9, 13)));
        Assert.Equal(new DateOnly(2026, 9, 7), InsightSql.Day(20703));
        Assert.Equal(20703, InsightSql.DayNumber(new DateOnly(2026, 9, 7)));
    }

    [Fact]
    public void SessionIdsAreTheNewestOfTheFilter()
    {
        Assert.Equal(
            $"SELECT session_id FROM sessions WHERE {Where} ORDER BY session_date DESC NULLS LAST, session_id LIMIT 2000",
            InsightSql.SessionIds(Filter, InsightCaps.CoFailSessions));
    }

    [Fact]
    public void CoFailReadsResultsOnlyOfTheNamedSessions()
    {
        Assert.Equal(
            "WITH f AS (SELECT DISTINCT session_id, \"key\" FROM results WHERE session_id IN ('a', 'b''c') AND lower(status) IN ('failed', 'error')),"
            + " t AS (SELECT \"key\" FROM f GROUP BY \"key\" ORDER BY count(*) DESC, \"key\" LIMIT 25),"
            + " ft AS (SELECT f.session_id, f.\"key\" FROM f JOIN t ON f.\"key\" = t.\"key\")"
            + " SELECT x.\"key\" AS a, y.\"key\" AS b, count(*) AS n FROM ft AS x JOIN ft AS y ON x.session_id = y.session_id"
            + " GROUP BY x.\"key\", y.\"key\" ORDER BY a, b",
            InsightSql.CoFail(["a", "b'c"]));
        Assert.Contains("WHERE false AND", InsightSql.CoFail([]));
    }

    [Fact]
    public void FailingAllNeedsEveryKey()
    {
        Assert.Equal(
            "SELECT session_id FROM results WHERE session_id IN ('a', 'b') AND lower(status) IN ('failed', 'error')"
            + " AND \"key\" IN ('K1', 'K2') GROUP BY session_id HAVING count(DISTINCT \"key\") = 2 ORDER BY session_id",
            InsightSql.FailingAll(["a", "b"], ["K1", "K2"]));
        Assert.Contains("HAVING count(DISTINCT \"key\") = 1", InsightSql.FailingAll(["a"], ["K1", "K1"]));
    }

    [Fact]
    public void SubjectsPagesFiftySubjectsWithTheUnknownSubjectLast()
    {
        var sql = InsightSql.Subjects(Filter, page: 1);
        Assert.Equal(
            "WITH f AS (SELECT session_id, nullif(subject_id, '') AS subject, session_date, " + InsightSql.Worst + $" AS worst FROM sessions WHERE {Where}),"
            + " u AS (SELECT subject, max(session_date) AS last FROM f GROUP BY subject),"
            + " r AS (SELECT subject, row_number() OVER (ORDER BY subject IS NULL, last DESC NULLS LAST, subject) AS rank FROM u)"
            + " SELECT r.rank, f.subject AS subject_id, f.session_id, f.session_date AS \"date\", f.worst, (SELECT count(*) FROM u) AS subjects"
            + " FROM f JOIN r ON f.subject IS NOT DISTINCT FROM r.subject WHERE r.rank > 50 AND r.rank <= 100"
            + " ORDER BY r.rank, f.session_date NULLS LAST, f.session_id",
            sql);
        Assert.StartsWith("CASE WHEN coalesce(\"error\", 0) > 0 THEN 'error' WHEN coalesce(failed, 0) > 0 THEN 'failed'", InsightSql.Worst);
    }

    [Fact]
    public void ReleasesGroupByTheChosenVersionColumn()
    {
        Assert.Equal(
            "SELECT coalesce(nullif(contract_version, ''), 'unknown') AS version, count(*) AS n,"
            + " count(*) FILTER (WHERE (coalesce(failed, 0) + coalesce(\"error\", 0)) > 0) AS k,"
            + " min(CAST(floor((epoch(session_date) + 0) / 86400) AS BIGINT)) AS first_day, max(CAST(floor((epoch(session_date) + 0) / 86400) AS BIGINT)) AS last_day"
            + $" FROM sessions WHERE {Where} GROUP BY version ORDER BY first_day NULLS LAST, version",
            InsightSql.Versions(Filter, VersionField.Contract, 0));
        var weeks = InsightSql.VersionWeeks(Filter, VersionField.Contraqctor, 3600);
        Assert.StartsWith("WITH s AS (SELECT coalesce(nullif(contraqctor_version, ''), 'unknown') AS version,", weeks);
        Assert.Contains("+ 3600", weeks);
        Assert.Contains("WHERE week > m.last - 364 GROUP BY version, week", weeks);
    }

    [Fact]
    public void KeySharesJoinTheNamedSessionsOnly()
    {
        var versions = InsightSql.VersionSessions(Filter, VersionField.Contract, ["1.0.0", "2.0.0"]);
        Assert.Equal(
            "SELECT session_id, version FROM (SELECT session_id, coalesce(nullif(contract_version, ''), 'unknown') AS version,"
            + " row_number() OVER (PARTITION BY version ORDER BY session_date DESC NULLS LAST, session_id) AS r"
            + $" FROM sessions WHERE {Where}) WHERE version IN ('1.0.0', '2.0.0') AND r <= 300 ORDER BY version, session_id",
            versions);
        Assert.Equal(
            "SELECT s.version, r.\"key\", count(DISTINCT r.session_id) AS ran,"
            + " count(DISTINCT r.session_id) FILTER (WHERE lower(r.status) IN ('failed', 'error')) AS failing"
            + " FROM results AS r JOIN (SELECT session_id, coalesce(nullif(contract_version, ''), 'unknown') AS version FROM sessions WHERE session_id IN ('a')) AS s"
            + " ON r.session_id = s.session_id WHERE r.session_id IN ('a') GROUP BY s.version, r.\"key\" ORDER BY s.version, r.\"key\"",
            InsightSql.KeyShares(["a"], VersionField.Contract));
    }

    [Fact]
    public void RigSpreadReadsTheKeysMetricsOfTheNamedSessions()
    {
        var sql = InsightSql.RigSpread("K'1", ["a", "b"]);
        Assert.Contains("WHERE m.\"key\" = 'K''1' AND m.session_id IN ('a', 'b') AND isfinite(m.\"value\")", sql);
        Assert.Contains("GROUP BY GROUPING SETS ((name, rig), (name))", sql);
        Assert.Contains("median(x) AS median", sql);
    }

    [Fact]
    public void ComparisonReadsEverySessionInOneEscapedQuery()
    {
        Assert.Equal(
            "SELECT session_id, \"key\", \"group\", instance, status FROM results"
            + " WHERE session_id IN ('r', 'x', 'it''s') ORDER BY \"group\", \"key\", instance, session_id",
            InsightSql.CompareResults(["r", "x", "it's"]));
        Assert.Contains("WHERE session_id IN ('r', 'x', 'it''s')", InsightSql.CompareSessions(["r", "x", "it's"]));
        Assert.Contains("WHERE session_id IN ('r', 'x', 'it''s')", InsightSql.MetricsOf(["r", "x", "it's"]));
        Assert.Contains("WHERE false", InsightSql.CompareResults([]));
    }

    [Fact]
    public void ComparisonReadsTheTwoSessions()
    {
        Assert.Equal(
            "SELECT session_id, run_id, asset_name, session_date AS \"date\", rig_name, subject_id, experimenter, location,"
            + " contract_name, contract_version, contraqctor_version FROM sessions WHERE session_id IN ('a', 'b') ORDER BY session_id",
            InsightSql.CompareSessions(["a", "b"]));
        Assert.Equal(
            "SELECT session_id, \"key\", instance, name, \"value\", unit, \"min\", \"max\" FROM metrics"
            + " WHERE session_id IN ('a', 'b') ORDER BY session_id, \"key\", instance, name",
            InsightSql.MetricsOf(["a", "b"]));
    }
}
