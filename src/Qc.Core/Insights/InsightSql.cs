using System.Globalization;
using Qc.Core.Cache;

namespace Qc.Core.Insights;

/// <summary>How much each insight reads; the views say so next to the chart.</summary>
public static class InsightCaps
{
    /// <summary>Rig health: the newest weeks shown.</summary>
    public const int RigWeeks = 26;

    /// <summary>Rig health by day (a range of at most this many days): the days shown.</summary>
    public const int RigDays = 31;

    /// <summary>Checks that fail together: the newest sessions in the filter whose results are read.</summary>
    public const int CoFailSessions = 2000;

    /// <summary>Checks that fail together: the keys with the most failing sessions shown.</summary>
    public const int CoFailKeys = 25;

    /// <summary>The most sessions a link to the matrix names (one matrix page).</summary>
    public const int LinkSessions = 60;

    /// <summary>Subject timeline: subjects per page.</summary>
    public const int SubjectsPerPage = 50;

    /// <summary>Releases: the newest weeks drawn.</summary>
    public const int VersionWeeks = 52;

    /// <summary>Releases: the versions drawn and compared (the newest by first seen).</summary>
    public const int Versions = 8;

    /// <summary>Releases: the newest sessions of each version whose results are read for the regressions.</summary>
    public const int VersionSessions = 300;

    /// <summary>Releases: the keys listed per version.</summary>
    public const int RegressionKeys = 5;

    /// <summary>The single-check page: the newest sessions in the filter whose metrics are read.</summary>
    public const int MetricSessions = 500;

    /// <summary>Rig comparison: with more rigs than this, only some are shown.</summary>
    public const int RigsBeforeCut = 30;

    /// <summary>Rig comparison: with too many rigs, the rigs furthest from the overall median shown.</summary>
    public const int RigsShownWhenCut = 15;
}

/// <summary>Which version column the releases view groups sessions by.</summary>
public enum VersionField
{
    /// <summary><c>contract_version</c>.</summary>
    Contract,

    /// <summary><c>contraqctor_version</c>.</summary>
    Contraqctor,
}

/// <summary>
/// SQL (DuckDB) of the cross-session views. Whatever the <c>sessions</c> table holds per session (its status counts,
/// rig, subject, date and versions) is read from it; <c>results</c> and <c>metrics</c> are read only for sessions
/// named by id (<c>session_id IN (…)</c>, so the filter is pushed below their dedupe window, see
/// <see cref="CacheSql.LatestViews"/>). Every value is an escaped literal.
/// </summary>
/// <remarks>
/// Days are counted in the browser's zone from the session date's epoch seconds plus <c>offsetSeconds</c> (the zone's
/// offset from UTC now), with core functions only. A range across a daylight-saving change can move a session close
/// to midnight by an hour. Day numbers are days since 1970-01-01 (see <see cref="Day"/>); weeks start on Monday.
/// </remarks>
public static class InsightSql
{
    /// <summary>A session is failing when any of its results failed or errored.</summary>
    public const string Failing = "(coalesce(failed, 0) + coalesce(\"error\", 0)) > 0";

    /// <summary>The worst status of a session from its counts, in the matrix's roll-up order; null when it has no results.</summary>
    public const string Worst =
        "CASE WHEN coalesce(\"error\", 0) > 0 THEN 'error' WHEN coalesce(failed, 0) > 0 THEN 'failed'"
        + " WHEN coalesce(warning, 0) > 0 THEN 'warning' WHEN coalesce(passed, 0) > 0 THEN 'passed'"
        + " WHEN coalesce(skipped, 0) > 0 THEN 'skipped' END";

    /// <summary>The day number of 1970-01-01, to turn the queries' day numbers into dates.</summary>
    public static readonly int Epoch = new DateOnly(1970, 1, 1).DayNumber;

    /// <summary>The date of a day number of these queries.</summary>
    public static DateOnly Day(long dayNumber) => DateOnly.FromDayNumber(Epoch + (int)dayNumber);

    /// <summary>The day number of a date, as these queries count.</summary>
    public static long DayNumber(DateOnly day) => day.DayNumber - Epoch;

    /// <summary>The Monday of the week holding <paramref name="day"/>.</summary>
    public static DateOnly WeekOf(DateOnly day) => day.AddDays(-(((int)day.DayOfWeek + 6) % 7));

    /// <summary>The session's day number in the zone (null without a date).</summary>
    public static string LocalDay(int offsetSeconds) =>
        string.Create(CultureInfo.InvariantCulture, $"CAST(floor((epoch(session_date) + {offsetSeconds}) / 86400) AS BIGINT)");

    /// <summary>The day number of the Monday starting the week of a day-number expression.</summary>
    public static string WeekStart(string day) => $"({day} - (({day} % 7 + 7 + 3) % 7))";

    /// <summary>
    /// Rig health: per rig and bucket (a day, or the Monday of a week), <c>n</c> sessions and <c>k</c> failing ones,
    /// with the columns <c>rig</c>, <c>bucket</c> (a day number), <c>n</c> and <c>k</c>. Only the newest
    /// <see cref="InsightCaps.RigWeeks"/> weeks (or <see cref="InsightCaps.RigDays"/> days) with sessions are kept.
    /// Sessions without a date or a rig are left out (see <see cref="SessionCounts"/>).
    /// </summary>
    public static string RigHealth(SessionFilter filter, bool byDay, int offsetSeconds)
    {
        var day = LocalDay(offsetSeconds);
        var bucket = byDay ? "d" : WeekStart("d");
        var span = byDay ? InsightCaps.RigDays : InsightCaps.RigWeeks * 7;
        return $"WITH s AS (SELECT rig_name AS rig, {day} AS d, {Failing} AS failing FROM sessions"
            + $" WHERE {CacheSql.Where(filter)} AND session_date IS NOT NULL AND rig_name IS NOT NULL AND rig_name <> ''),"
            + $" b AS (SELECT rig, {bucket} AS bucket, failing FROM s),"
            + " m AS (SELECT max(bucket) AS last FROM b)"
            + " SELECT rig, bucket, count(*) AS n, count(*) FILTER (WHERE failing) AS k FROM b, m"
            + string.Create(CultureInfo.InvariantCulture, $" WHERE bucket > m.last - {span}")
            + " GROUP BY rig, bucket ORDER BY rig, bucket";
    }

    /// <summary>
    /// One row about the sessions of <paramref name="filter"/>: <c>total</c>, <c>undated</c> (no session date),
    /// <c>no_rig</c>, <c>no_subject</c>, and the first and last day numbers (<c>first_day</c>, <c>last_day</c>).
    /// </summary>
    public static string SessionCounts(SessionFilter filter, int offsetSeconds) =>
        "SELECT count(*) AS total, count(*) FILTER (WHERE session_date IS NULL) AS undated,"
        + " count(*) FILTER (WHERE rig_name IS NULL OR rig_name = '') AS no_rig,"
        + " count(*) FILTER (WHERE subject_id IS NULL OR subject_id = '') AS no_subject,"
        + $" min({LocalDay(offsetSeconds)}) AS first_day, max({LocalDay(offsetSeconds)}) AS last_day"
        + $" FROM sessions WHERE {CacheSql.Where(filter)}";

    /// <summary>
    /// The ids of the newest <paramref name="limit"/> sessions of <paramref name="filter"/> (as the matrix orders them),
    /// with the column <c>session_id</c>.
    /// </summary>
    public static string SessionIds(SessionFilter filter, int limit) =>
        $"SELECT session_id FROM sessions WHERE {CacheSql.Where(filter)} ORDER BY session_date DESC NULLS LAST, session_id"
        + string.Create(CultureInfo.InvariantCulture, $" LIMIT {limit}");

    /// <summary>
    /// Checks that fail together, over the sessions <paramref name="sessionIds"/>: the <paramref name="top"/> keys with the
    /// most failing sessions (failed or error; a session counts once per key, whatever its instances), and per pair of
    /// them (both orders, and each key with itself) the sessions where both failed, with the columns <c>a</c>,
    /// <c>b</c> and <c>n</c>.
    /// </summary>
    public static string CoFail(IReadOnlyList<string> sessionIds, int top = InsightCaps.CoFailKeys) =>
        $"WITH f AS (SELECT DISTINCT session_id, \"key\" FROM results WHERE {InSessions(sessionIds)} AND lower(status) IN ('failed', 'error')),"
        + string.Create(CultureInfo.InvariantCulture, $" t AS (SELECT \"key\" FROM f GROUP BY \"key\" ORDER BY count(*) DESC, \"key\" LIMIT {top}),")
        + " ft AS (SELECT f.session_id, f.\"key\" FROM f JOIN t ON f.\"key\" = t.\"key\")"
        + " SELECT x.\"key\" AS a, y.\"key\" AS b, count(*) AS n FROM ft AS x JOIN ft AS y ON x.session_id = y.session_id"
        + " GROUP BY x.\"key\", y.\"key\" ORDER BY a, b";

    /// <summary>The sessions among <paramref name="sessionIds"/> where every one of <paramref name="keys"/> failed or errored, with the column <c>session_id</c>.</summary>
    public static string FailingAll(IReadOnlyList<string> sessionIds, IReadOnlyList<string> keys)
    {
        var distinct = keys.Distinct(StringComparer.Ordinal).ToList();
        return $"SELECT session_id FROM results WHERE {InSessions(sessionIds)} AND lower(status) IN ('failed', 'error')"
            + $" AND \"key\" IN ({List(distinct)}) GROUP BY session_id"
            + string.Create(CultureInfo.InvariantCulture, $" HAVING count(DISTINCT \"key\") = {distinct.Count} ORDER BY session_id");
    }

    /// <summary>
    /// Subject timeline: the sessions of the <paramref name="page"/>-th <see cref="InsightCaps.SubjectsPerPage"/> subjects of
    /// <paramref name="filter"/>, the subject with the most recent session first and sessions of an unknown subject as one
    /// subject last. Columns: <c>rank</c> (1-based over all subjects), <c>subject_id</c> (null for unknown), <c>session_id</c>,
    /// <c>date</c>, <c>worst</c> (see <see cref="Worst"/>) and <c>subjects</c> (the number of subjects).
    /// </summary>
    public static string Subjects(SessionFilter filter, int page)
    {
        var first = page * InsightCaps.SubjectsPerPage;
        return $"WITH f AS (SELECT session_id, nullif(subject_id, '') AS subject, session_date, {Worst} AS worst FROM sessions WHERE {CacheSql.Where(filter)}),"
            + " u AS (SELECT subject, max(session_date) AS last FROM f GROUP BY subject),"
            + " r AS (SELECT subject, row_number() OVER (ORDER BY subject IS NULL, last DESC NULLS LAST, subject) AS rank FROM u)"
            + " SELECT r.rank, f.subject AS subject_id, f.session_id, f.session_date AS \"date\", f.worst, (SELECT count(*) FROM u) AS subjects"
            + " FROM f JOIN r ON f.subject IS NOT DISTINCT FROM r.subject"
            + string.Create(CultureInfo.InvariantCulture, $" WHERE r.rank > {first} AND r.rank <= {first + InsightCaps.SubjectsPerPage}")
            + " ORDER BY r.rank, f.session_date NULLS LAST, f.session_id";
    }

    /// <summary>The column of a <see cref="VersionField"/>.</summary>
    public static string Column(VersionField field) => field == VersionField.Contract ? "contract_version" : "contraqctor_version";

    private static string Version(VersionField field) => $"coalesce(nullif({Column(field)}, ''), 'unknown')";

    /// <summary>
    /// Releases, per version: <c>version</c> (<c>unknown</c> when null), <c>n</c> sessions, <c>k</c> failing, and the
    /// first and last session day numbers (<c>first_day</c>, <c>last_day</c>; null when no session has a date).
    /// </summary>
    public static string Versions(SessionFilter filter, VersionField field, int offsetSeconds) =>
        $"SELECT {Version(field)} AS version, count(*) AS n, count(*) FILTER (WHERE {Failing}) AS k,"
        + $" min({LocalDay(offsetSeconds)}) AS first_day, max({LocalDay(offsetSeconds)}) AS last_day"
        + $" FROM sessions WHERE {CacheSql.Where(filter)} GROUP BY version ORDER BY first_day NULLS LAST, version";

    /// <summary>
    /// Releases, per version and week (the newest <see cref="InsightCaps.VersionWeeks"/> weeks with sessions): <c>version</c>,
    /// <c>week</c> (the day number of its Monday), <c>n</c> sessions and <c>k</c> failing. Weeks without sessions of a version have no row.
    /// </summary>
    public static string VersionWeeks(SessionFilter filter, VersionField field, int offsetSeconds) =>
        $"WITH s AS (SELECT {Version(field)} AS version, {WeekStart(LocalDay(offsetSeconds))} AS week, {Failing} AS failing"
        + $" FROM sessions WHERE {CacheSql.Where(filter)} AND session_date IS NOT NULL),"
        + " m AS (SELECT max(week) AS last FROM s)"
        + " SELECT version, week, count(*) AS n, count(*) FILTER (WHERE failing) AS k FROM s, m"
        + string.Create(CultureInfo.InvariantCulture, $" WHERE week > m.last - {InsightCaps.VersionWeeks * 7}")
        + " GROUP BY version, week ORDER BY version, week";

    /// <summary>
    /// The newest <see cref="InsightCaps.VersionSessions"/> sessions of each of <paramref name="versions"/> in the filter, with
    /// the columns <c>session_id</c> and <c>version</c>.
    /// </summary>
    public static string VersionSessions(SessionFilter filter, VersionField field, IReadOnlyList<string> versions) =>
        $"SELECT session_id, version FROM (SELECT session_id, {Version(field)} AS version,"
        + " row_number() OVER (PARTITION BY version ORDER BY session_date DESC NULLS LAST, session_id) AS r"
        + $" FROM sessions WHERE {CacheSql.Where(filter)})"
        + $" WHERE version IN ({(versions.Count == 0 ? "NULL" : List(versions))})"
        + string.Create(CultureInfo.InvariantCulture, $" AND r <= {InsightCaps.VersionSessions} ORDER BY version, session_id");

    /// <summary>
    /// Per version and key, over the sessions <paramref name="sessionIds"/>: <c>version</c>, <c>key</c>, <c>ran</c> (sessions
    /// where the key ran) and <c>failing</c> (sessions where it failed or errored).
    /// </summary>
    public static string KeyShares(IReadOnlyList<string> sessionIds, VersionField field) =>
        $"SELECT s.version, r.\"key\", count(DISTINCT r.session_id) AS ran,"
        + " count(DISTINCT r.session_id) FILTER (WHERE lower(r.status) IN ('failed', 'error')) AS failing"
        + $" FROM results AS r JOIN (SELECT session_id, {Version(field)} AS version FROM sessions WHERE {InSessions(sessionIds)}) AS s"
        + $" ON r.session_id = s.session_id WHERE {InSessions(sessionIds, "r.")} GROUP BY s.version, r.\"key\" ORDER BY s.version, r.\"key\"";

    /// <summary>
    /// Rig comparison: per metric of <paramref name="key"/> and rig (<c>unknown</c> when null) over the sessions
    /// <paramref name="sessionIds"/>, the finite values' <c>n</c>, <c>lo</c>, <c>q1</c>, <c>median</c>, <c>q3</c> and
    /// <c>hi</c>; and per metric the same over every rig, in the row whose <c>overall</c> is true.
    /// </summary>
    public static string RigSpread(string key, IReadOnlyList<string> sessionIds) =>
        "WITH v AS (SELECT m.name, coalesce(nullif(s.rig_name, ''), 'unknown') AS rig, m.\"value\" AS x FROM metrics AS m"
        + $" JOIN (SELECT session_id, rig_name FROM sessions WHERE {InSessions(sessionIds)}) AS s ON m.session_id = s.session_id"
        + $" WHERE m.\"key\" = {CacheSql.Literal(key)} AND {InSessions(sessionIds, "m.")} AND isfinite(m.\"value\"))"
        + " SELECT name, rig, grouping(rig) = 1 AS overall, count(*) AS n, min(x) AS lo, quantile_cont(x, 0.25) AS q1,"
        + " median(x) AS median, quantile_cont(x, 0.75) AS q3, max(x) AS hi"
        + " FROM v GROUP BY GROUPING SETS ((name, rig), (name)) ORDER BY name, overall DESC, rig";

    /// <summary>
    /// The sessions <paramref name="sessionIds"/> with what a comparison shows: the columns of <see cref="CacheSql.Sessions"/>
    /// and <c>contract_name</c>, <c>contract_version</c> and <c>contraqctor_version</c>.
    /// </summary>
    public static string CompareSessions(IReadOnlyList<string> sessionIds) =>
        "SELECT session_id, run_id, asset_name, session_date AS \"date\", rig_name, subject_id, experimenter, location,"
        + $" contract_name, contract_version, contraqctor_version FROM sessions WHERE {InSessions(sessionIds)} ORDER BY session_id";

    /// <summary>
    /// The results of the sessions <paramref name="sessionIds"/>, all in one query, with the columns <c>session_id</c>,
    /// <c>key</c>, <c>group</c>, <c>instance</c> and <c>status</c>.
    /// </summary>
    public static string CompareResults(IReadOnlyList<string> sessionIds) =>
        "SELECT session_id, \"key\", \"group\", instance, status FROM results"
        + $" WHERE {InSessions(sessionIds)} ORDER BY \"group\", \"key\", instance, session_id";

    /// <summary>Every metric of the sessions, with the columns <c>session_id</c>, <c>key</c>, <c>instance</c>, <c>name</c>, <c>value</c>, <c>unit</c>, <c>min</c> and <c>max</c>.</summary>
    public static string MetricsOf(IReadOnlyList<string> sessionIds) =>
        "SELECT session_id, \"key\", instance, name, \"value\", unit, \"min\", \"max\" FROM metrics"
        + $" WHERE {InSessions(sessionIds)} ORDER BY session_id, \"key\", instance, name";

    private static string List(IEnumerable<string> values) => string.Join(", ", values.Select(CacheSql.Literal));

    private static string InSessions(IReadOnlyList<string> sessionIds, string prefix = "") =>
        sessionIds.Count == 0 ? "false" : $"{prefix}session_id IN ({List(sessionIds)})";
}
