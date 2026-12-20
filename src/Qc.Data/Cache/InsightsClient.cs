using Qc.Core.Cache;
using Qc.Core.Insights;
using Qc.Core.Matrix;
using static Qc.Data.Cache.CacheClient;

namespace Qc.Data.Cache;

/// <summary>What a filter's sessions are like, before any chart: see <see cref="InsightSql.SessionCounts"/>.</summary>
public sealed record SessionCounts(int Total, int Undated, int NoRig, int NoSubject, DateOnly? FirstDay, DateOnly? LastDay)
{
    public static SessionCounts None { get; } = new(0, 0, 0, 0, null, null);
}

/// <summary>
/// Reads the cross-session views (<see cref="InsightSql"/>) through a <see cref="CacheClient"/>. Every method answers
/// null when there is no cache.
/// </summary>
public sealed class InsightsClient(CacheClient cache)
{
    public async Task<SessionCounts?> CountsAsync(SessionFilter filter, int offsetSeconds, CancellationToken ct = default)
    {
        if (await cache.QueryAsync(InsightSql.SessionCounts(filter, offsetSeconds), ct) is not { } rows) return null;
        var r = rows.FirstOrDefault();
        return r is null
            ? SessionCounts.None
            : new SessionCounts(Int(r, "total"), Int(r, "undated"), Int(r, "no_rig"), Int(r, "no_subject"), Day(r, "first_day"), Day(r, "last_day"));
    }

    public async Task<IReadOnlyList<RigBucket>?> RigHealthAsync(SessionFilter filter, bool byDay, int offsetSeconds, CancellationToken ct = default)
    {
        if (await cache.QueryAsync(InsightSql.RigHealth(filter, byDay, offsetSeconds), ct) is not { } rows) return null;
        return rows
            .Where(r => Text(r, "rig") is not null && Day(r, "bucket") is not null)
            .Select(r => new RigBucket(Text(r, "rig")!, Day(r, "bucket")!.Value, Int(r, "n"), Int(r, "k")))
            .ToList();
    }

    /// <summary>The ids of the newest <paramref name="limit"/> sessions of the filter, newest first.</summary>
    public async Task<IReadOnlyList<string>?> SessionIdsAsync(SessionFilter filter, int limit, CancellationToken ct = default) =>
        await cache.QueryAsync(InsightSql.SessionIds(filter, limit), ct) is { } rows
            ? rows.Select(r => Text(r, "session_id")).OfType<string>().ToList()
            : null;

    public async Task<IReadOnlyList<CoFailPair>?> CoFailAsync(IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (sessionIds.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.CoFail(sessionIds), ct) is not { } rows) return null;
        return rows
            .Where(r => Text(r, "a") is not null && Text(r, "b") is not null)
            .Select(r => new CoFailPair(Text(r, "a")!, Text(r, "b")!, Int(r, "n")))
            .ToList();
    }

    /// <summary>The sessions among <paramref name="sessionIds"/> where every key failed, in <paramref name="sessionIds"/>' order.</summary>
    public async Task<IReadOnlyList<string>?> FailingAllAsync(IReadOnlyList<string> sessionIds, IReadOnlyList<string> keys, CancellationToken ct = default)
    {
        if (sessionIds.Count == 0 || keys.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.FailingAll(sessionIds, keys), ct) is not { } rows) return null;
        var found = rows.Select(r => Text(r, "session_id")).OfType<string>().ToHashSet(StringComparer.Ordinal);
        return sessionIds.Where(found.Contains).ToList();
    }

    public async Task<SubjectTimeline?> SubjectsAsync(SessionFilter filter, int page, CancellationToken ct = default)
    {
        if (await cache.QueryAsync(InsightSql.Subjects(filter, page), ct) is not { } rows) return null;
        var subjects = rows.Count == 0 ? 0 : Int(rows[0], "subjects");
        var list = rows
            .GroupBy(r => Int(r, "rank"))
            .OrderBy(g => g.Key)
            .Select(g => new SubjectRow(
                Text(g.First(), "subject_id"),
                g.Select(r => new SubjectDot(Text(r, "session_id") ?? "", Time(r, "date"), SubjectTimeline.ParseStatus(Text(r, "worst")))).ToList()))
            .ToList();
        return new SubjectTimeline(list, subjects, page);
    }

    public async Task<IReadOnlyList<VersionSummary>?> VersionsAsync(SessionFilter filter, VersionField field, int offsetSeconds, CancellationToken ct = default)
    {
        if (await cache.QueryAsync(InsightSql.Versions(filter, field, offsetSeconds), ct) is not { } rows) return null;
        return rows
            .Select(r => new VersionSummary(Text(r, "version") ?? "unknown", Int(r, "n"), Int(r, "k"), Day(r, "first_day"), Day(r, "last_day")))
            .ToList();
    }

    public async Task<IReadOnlyList<VersionWeek>?> VersionWeeksAsync(SessionFilter filter, VersionField field, int offsetSeconds, CancellationToken ct = default)
    {
        if (await cache.QueryAsync(InsightSql.VersionWeeks(filter, field, offsetSeconds), ct) is not { } rows) return null;
        return rows
            .Where(r => Day(r, "week") is not null)
            .Select(r => new VersionWeek(Text(r, "version") ?? "unknown", Day(r, "week")!.Value, Int(r, "n"), Int(r, "k")))
            .ToList();
    }

    /// <summary>Per version and key, where the key ran and failed, over the newest sessions of each of <paramref name="versions"/>.</summary>
    public async Task<IReadOnlyList<KeyShare>?> KeySharesAsync(SessionFilter filter, VersionField field, IReadOnlyList<string> versions, CancellationToken ct = default)
    {
        if (versions.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.VersionSessions(filter, field, versions), ct) is not { } sessions) return null;
        var ids = sessions.Select(r => Text(r, "session_id")).OfType<string>().ToList();
        if (ids.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.KeyShares(ids, field), ct) is not { } rows) return null;
        return rows
            .Where(r => Text(r, "key") is not null)
            .Select(r => new KeyShare(Text(r, "version") ?? "unknown", Text(r, "key")!, Int(r, "ran"), Int(r, "failing")))
            .ToList();
    }

    /// <summary>Per metric of <paramref name="key"/>, the spread of its values per rig over the sessions.</summary>
    public async Task<IReadOnlyList<(string Name, SpreadBox? Overall, IReadOnlyList<SpreadBox> Rigs)>?> RigSpreadAsync(
        string key, IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (sessionIds.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.RigSpread(key, sessionIds), ct) is not { } rows) return null;
        return rows
            .Where(r => Text(r, "name") is not null)
            .GroupBy(r => Text(r, "name")!, StringComparer.Ordinal)
            .Select(g =>
            {
                SpreadBox Box(Dictionary<string, object?> r) => new(
                    Text(r, "rig") ?? "", Int(r, "n"), Number(r, "lo") ?? 0, Number(r, "q1") ?? 0, Number(r, "median") ?? 0, Number(r, "q3") ?? 0, Number(r, "hi") ?? 0);
                var overall = g.FirstOrDefault(r => r.GetValueOrDefault("overall") is true);
                IReadOnlyList<SpreadBox> rigs = g.Where(r => r.GetValueOrDefault("overall") is not true).Select(Box).ToList();
                return (g.Key, overall is null ? null : Box(overall), rigs);
            })
            .ToList();
    }

    public async Task<IReadOnlyList<CompareSession>?> CompareSessionsAsync(IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (sessionIds.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.CompareSessions(sessionIds), ct) is not { } rows) return null;
        return rows
            .Select(r => new CompareSession(Column(r), Text(r, "contract_name"), Text(r, "contract_version"), Text(r, "contraqctor_version")))
            .ToList();
    }

    /// <summary>The results of the sessions with their groups, read in one query; results with no key or an unknown status are left out.</summary>
    public async Task<IReadOnlyList<CompareResult>?> CompareResultsAsync(IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (sessionIds.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.CompareResults(sessionIds), ct) is not { } rows) return null;
        return rows
            .Select(r => (Row: r, Key: Text(r, "key"), Status: CacheClient.ParseStatus(Text(r, "status"))))
            .Where(x => x.Key is not null && x.Status is not null)
            .Select(x => new CompareResult(Text(x.Row, "session_id") ?? "", x.Key!, Text(x.Row, "group"), Text(x.Row, "instance") ?? "", x.Status!.Value))
            .ToList();
    }

    public async Task<IReadOnlyList<MetricRow>?> MetricsOfAsync(IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (sessionIds.Count == 0) return [];
        if (await cache.QueryAsync(InsightSql.MetricsOf(sessionIds), ct) is not { } rows) return null;
        return rows
            .Select(r => new MetricRow(
                Text(r, "session_id") ?? "", Text(r, "key") ?? "", Text(r, "instance") ?? "", Text(r, "name") ?? "",
                Number(r, "value"), Text(r, "unit"), Number(r, "min"), Number(r, "max")))
            .ToList();
    }

    private static int Int(Dictionary<string, object?> row, string column) => (int)(Number(row, column) ?? 0);

    private static DateOnly? Day(Dictionary<string, object?> row, string column) =>
        Number(row, column) is { } d ? InsightSql.Day((long)d) : null;
}
