using System.Globalization;
using System.Text;

namespace Qc.Core.Cache;

/// <summary>
/// SQL text (DuckDB dialect) for reading the QC results cache. Every value is written as an
/// escaped literal (single quotes doubled), never spliced in raw.
/// </summary>
/// <remarks>
/// <see cref="LatestViews"/> defines three views over the Parquet parts the manifest lists:
/// <c>sessions</c> holds the latest run of each <c>session_id</c> (greatest <c>created</c>), and
/// <c>results</c> and <c>metrics</c> hold only rows of those runs. The other queries read the views.
/// </remarks>
public static class CacheSql
{
    // Columns and types of the cache tables (contraqctor's src/contraqctor/qc/results/_cache.py),
    // used to define an empty view for a table without parts.
    private static readonly IReadOnlyDictionary<string, (string Name, string Type)[]> Columns =
        new Dictionary<string, (string Name, string Type)[]>(StringComparer.Ordinal)
        {
            ["sessions"] =
            [
                ("run_id", "VARCHAR"), ("session_id", "VARCHAR"), ("asset_name", "VARCHAR"), ("location", "VARCHAR"),
                ("created", "TIMESTAMPTZ"), ("contract_name", "VARCHAR"), ("contract_version", "VARCHAR"),
                ("contraqctor_version", "VARCHAR"), ("passed", "INTEGER"), ("failed", "INTEGER"), ("warning", "INTEGER"),
                ("skipped", "INTEGER"), ("error", "INTEGER"), ("subject_id", "VARCHAR"), ("session_name", "VARCHAR"),
                ("session_date", "TIMESTAMPTZ"), ("rig_name", "VARCHAR"), ("computer_name", "VARCHAR"),
                ("experimenter", "VARCHAR[]"),
            ],
            ["results"] =
            [
                ("run_id", "VARCHAR"), ("session_id", "VARCHAR"), ("key", "VARCHAR"), ("group", "VARCHAR"),
                ("suite", "VARCHAR"), ("test", "VARCHAR"), ("stream_path", "VARCHAR"), ("instance", "VARCHAR"),
                ("status", "VARCHAR"), ("message", "VARCHAR"), ("artifact_count", "INTEGER"),
            ],
            ["metrics"] =
            [
                ("run_id", "VARCHAR"), ("session_id", "VARCHAR"), ("key", "VARCHAR"), ("instance", "VARCHAR"),
                ("name", "VARCHAR"), ("value", "DOUBLE"), ("unit", "VARCHAR"), ("min", "DOUBLE"), ("max", "DOUBLE"),
            ],
        };

    // The session's own date. A session whose metadata QC could not read has none: the time its results
    // were written (created) is not its date, so it stays null and sorts after every dated session.
    private const string SessionDate = "session_date";

    private const string SessionColumns = $"session_id, run_id, asset_name, {SessionDate} AS \"date\", rig_name, subject_id, experimenter, location";

    /// <summary>
    /// Statements (separated by <c>;</c>) that (re)define the <c>sessions</c>, <c>results</c> and
    /// <c>metrics</c> views over the parts of <paramref name="manifest"/>.
    /// </summary>
    /// <remarks>
    /// <c>sessions</c> keeps, per <c>session_id</c>, the row with the greatest <c>created</c> (ties go to
    /// the greatest <c>run_id</c>, so the choice is the same every time). Its parts are read by column name and
    /// joined by name to an empty row of every column, so parts written before a column was added (such as
    /// <c>experimenter</c>) read it as null, even when no part has it.
    /// <c>results</c> and <c>metrics</c> keep the rows whose <c>run_id</c> is in <c>sessions</c>, and
    /// of a run listed in several parts (the same folder appended twice) only the rows of the first
    /// part by name, so nothing is counted twice. A table without parts is an empty view with the
    /// table's columns. Retired parts are not in <see cref="Manifest.Tables"/> and are never read.
    /// The window is partitioned by <c>session_id</c> as well as <c>run_id</c> (a run id starts with its
    /// session id, so the partitions are the same): DuckDB pushes a filter on a partition column below the
    /// window, so a query for a few sessions reads only the row groups that can hold them instead of the
    /// whole table.
    /// </remarks>
    /// <param name="cacheRoot">Address of the cache folder (holding <c>manifest.json</c>), ending in <c>/</c>.</param>
    /// <param name="local">
    /// The name to read a part by instead of its address (a file the engine holds), keyed by the part's absolute
    /// address; a part without one is read by its address. Names must sort like the addresses within a table, since
    /// the views prefer the first part by name.
    /// </param>
    /// <exception cref="InvalidDataException">A part path is not a relative path inside the cache.</exception>
    public static string LatestViews(Manifest manifest, Uri cacheRoot, IReadOnlyDictionary<string, string>? local = null)
    {
        string Read(string part)
        {
            var address = RelativePath.Resolve(cacheRoot, part).AbsoluteUri;
            return Literal(local is not null && local.TryGetValue(address, out var name) ? name : address);
        }

        string Parts(string table) => string.Join(", ", manifest.Tables.GetValueOrDefault(table, []).Select(Read));

        bool Empty(string table) => manifest.Tables.GetValueOrDefault(table, []).Count == 0;

        var sql = new StringBuilder();
        sql.Append("CREATE OR REPLACE VIEW sessions AS ");
        sql.Append(LatestSessions(Parts("sessions")));
        sql.Append(";\n");
        foreach (var table in new[] { "results", "metrics" })
        {
            sql.Append($"CREATE OR REPLACE VIEW {table} AS ");
            sql.Append(Empty(table)
                ? EmptyTable(table)
                : $"SELECT * EXCLUDE (filename) FROM read_parquet([{Parts(table)}], filename = true)"
                  + " WHERE run_id IN (SELECT run_id FROM sessions)"
                  + " QUALIFY dense_rank() OVER (PARTITION BY session_id, run_id ORDER BY filename) = 1");
            sql.Append(table == "metrics" ? ";" : ";\n");
        }

        return sql.ToString();
    }

    /// <summary>The absolute addresses of the parts <paramref name="manifest"/> lists (every table), each once.</summary>
    /// <exception cref="InvalidDataException">A part path is not a relative path inside the cache.</exception>
    public static IReadOnlyList<Uri> PartAddresses(Manifest manifest, Uri cacheRoot) =>
        manifest.Tables.Values.SelectMany(parts => parts).Select(p => RelativePath.Resolve(cacheRoot, p)).Distinct().ToList();

    /// <summary>Latest sessions from one cache, without creating or replacing the matrix views.</summary>
    public static string CoverageSessions(IReadOnlyList<Uri> parts, IReadOnlyDictionary<string, string> local)
    {
        var paths = string.Join(", ", parts.Select(part => Literal(local.GetValueOrDefault(part.AbsoluteUri) ?? part.AbsoluteUri)));
        return $"SELECT {SessionColumns} FROM ({LatestSessions(paths)})";
    }

    private static string LatestSessions(string paths) => paths.Length == 0
        ? EmptyTable("sessions")
        : $"SELECT * FROM (SELECT * FROM read_parquet([{paths}], union_by_name = true)"
          + $" UNION ALL BY NAME ({EmptyTable("sessions")})) QUALIFY row_number() OVER (PARTITION BY session_id ORDER BY created DESC, run_id DESC) = 1";

    /// <summary>
    /// A page of sessions matching <paramref name="filter"/>, newest first, with the columns
    /// <c>session_id</c>, <c>run_id</c>, <c>asset_name</c>, <c>date</c>, <c>rig_name</c>, <c>subject_id</c>,
    /// <c>experimenter</c> and <c>location</c>. Experimenters match when the session's list holds any of them; sessions match their
    /// <c>session_id</c>, <c>asset_name</c> or <c>session_name</c> exactly.
    /// <c>date</c> is the session date, null when the results have none; such sessions come last and a
    /// date bound leaves them out.
    /// </summary>
    /// <exception cref="ArgumentOutOfRangeException">The limit is below 1 or the offset below 0.</exception>
    public static string Sessions(SessionFilter filter)
    {
        ArgumentOutOfRangeException.ThrowIfLessThan(filter.Limit, 1, nameof(filter));
        ArgumentOutOfRangeException.ThrowIfNegative(filter.Offset, nameof(filter));

        return $"SELECT {SessionColumns} FROM sessions"
            + $" WHERE {Where(filter)} ORDER BY \"date\" DESC NULLS LAST, session_id"
            + string.Create(CultureInfo.InvariantCulture, $" LIMIT {filter.Limit} OFFSET {filter.Offset}");
    }

    /// <summary>
    /// The condition on the <c>sessions</c> view that keeps the sessions of <paramref name="filter"/> (its limit and
    /// offset aside); <c>true</c> when nothing is filtered.
    /// </summary>
    public static string Where(SessionFilter filter)
    {
        var conditions = new List<string>();
        if (filter.From is { } from) conditions.Add($"{SessionDate} >= {Timestamp(from)}");
        if (filter.To is { } to) conditions.Add($"{SessionDate} <= {Timestamp(to)}");
        if (filter.Rigs.Count > 0) conditions.Add($"rig_name IN ({List(filter.Rigs)})");
        if (filter.Subjects.Count > 0) conditions.Add($"subject_id IN ({List(filter.Subjects)})");
        if (filter.Experimenters.Count > 0) conditions.Add($"list_has_any(experimenter, [{List(filter.Experimenters)}])");
        if (filter.Sessions.Count > 0)
        {
            var sessions = List(filter.Sessions);
            conditions.Add($"(session_id IN ({sessions}) OR asset_name IN ({sessions}) OR session_name IN ({sessions}))");
        }
        if (filter.ContractVersion is { } version) conditions.Add($"contract_version = {Literal(version)}");

        return conditions.Count > 0 ? string.Join(" AND ", conditions) : "true";
    }

    /// <summary>The session <paramref name="sessionId"/>, with the columns of <see cref="Sessions"/>; no row when it is not in the cache.</summary>
    public static string Session(string sessionId) =>
        $"SELECT {SessionColumns} FROM sessions WHERE session_id = {Literal(sessionId)}";

    /// <summary>
    /// The <c>location</c> (results folder relative to the data root) of the latest session whose <c>asset_name</c> is
    /// <paramref name="assetName"/>; no row when it is not in the cache.
    /// </summary>
    public static string LocationOf(string assetName) =>
        $"SELECT location FROM sessions WHERE asset_name = {Literal(assetName)} ORDER BY created DESC, run_id DESC LIMIT 1";

    /// <summary>
    /// The results of the sessions, with the columns <c>session_id</c>, <c>key</c>, <c>stream_path</c>,
    /// <c>instance</c>, <c>status</c>, <c>message</c>, <c>group</c> and <c>artifact_count</c>; only those of the result <paramref name="key"/>
    /// when it is given.
    /// </summary>
    public static string ResultsFor(IReadOnlyList<string> sessionIds, string? key = null) =>
        "SELECT session_id, \"key\", stream_path, instance, status, message, \"group\", artifact_count FROM results"
        + $" WHERE {(key is null ? "" : $"\"key\" = {Literal(key)} AND ")}{InSessions(sessionIds)} ORDER BY session_id, \"key\", instance";

    /// <summary>
    /// The metrics of the result <paramref name="key"/> in the sessions, with the columns
    /// <c>session_id</c>, <c>instance</c>, <c>name</c>, <c>value</c>, <c>unit</c>, <c>min</c> and <c>max</c>.
    /// </summary>
    public static string MetricsFor(string key, IReadOnlyList<string> sessionIds) =>
        "SELECT session_id, instance, name, \"value\", unit, \"min\", \"max\" FROM metrics"
        + $" WHERE \"key\" = {Literal(key)} AND {InSessions(sessionIds)} ORDER BY session_id, instance, name";

    /// <summary>
    /// The distinct values of the latest sessions that the filters use, one per row, with the columns <c>facet</c>
    /// (<c>rig</c>, <c>subject</c>, <c>experimenter</c>, <c>session</c> or <c>contract</c>), <c>value</c>, <c>n</c>
    /// (the number of sessions with the value) and <c>session_id</c> (the least session id among them).
    /// A session's values are its <c>session_id</c>, <c>asset_name</c> and <c>session_name</c>; each experimenter of a
    /// session's list is a value.
    /// </summary>
    public static string Facets() =>
        "SELECT 'rig' AS facet, rig_name AS \"value\", count(*) AS n, min(session_id) AS session_id FROM sessions WHERE rig_name IS NOT NULL GROUP BY rig_name"
        + " UNION ALL SELECT 'subject', subject_id, count(*), min(session_id) FROM sessions WHERE subject_id IS NOT NULL GROUP BY subject_id"
        + " UNION ALL SELECT 'experimenter', e, count(DISTINCT session_id), min(session_id)"
        + " FROM (SELECT session_id, unnest(experimenter) AS e FROM sessions) WHERE e IS NOT NULL AND e <> '' GROUP BY e"
        + " UNION ALL SELECT 'session', v, count(DISTINCT session_id), min(session_id)"
        + " FROM (SELECT session_id, unnest([session_id, asset_name, session_name]) AS v FROM sessions) WHERE v IS NOT NULL AND v <> '' GROUP BY v"
        + " UNION ALL SELECT 'contract', contract_version, count(*), min(session_id) FROM sessions WHERE contract_version IS NOT NULL GROUP BY contract_version";

    /// <summary>A SQL string literal: the text in single quotes, with single quotes doubled.</summary>
    public static string Literal(string value) => "'" + value.Replace("'", "''", StringComparison.Ordinal) + "'";

    private static string List(IEnumerable<string> values) => string.Join(", ", values.Select(Literal));

    private static string InSessions(IReadOnlyList<string> sessionIds) =>
        sessionIds.Count == 0 ? "false" : $"session_id IN ({List(sessionIds)})";

    private static string Timestamp(DateTimeOffset value) =>
        "TIMESTAMPTZ " + Literal(value.UtcDateTime.ToString("yyyy-MM-dd HH:mm:ss.ffffff", CultureInfo.InvariantCulture) + "+00");

    private static string EmptyTable(string table) =>
        "SELECT " + string.Join(", ", Columns[table].Select(c => $"CAST(NULL AS {c.Type}) AS \"{c.Name}\"")) + " LIMIT 0";
}
