namespace Qc.Core.Cache;

/// <summary>Which sessions to show, newest first.</summary>
/// <param name="From">Earliest session date (inclusive); null for no bound.</param>
/// <param name="To">Latest session date (inclusive); null for no bound.</param>
/// <param name="Rigs">Rig names to keep; empty keeps every rig.</param>
/// <param name="Subjects">Subject ids to keep; empty keeps every subject.</param>
/// <param name="Experimenters">Experimenters to keep: a session matches when its <c>experimenter</c> list holds any of them; empty keeps every session.</param>
/// <param name="Sessions">Sessions to keep, each matched exactly against <c>session_id</c>, <c>asset_name</c> or <c>session_name</c>; empty keeps every session.</param>
/// <param name="ContractVersion">Contract version to keep; null keeps every version.</param>
/// <param name="Limit">Number of sessions in the page (at least 1).</param>
/// <param name="Offset">Number of sessions skipped before the page.</param>
/// <remarks>
/// The session date is the session's own date from its metadata. Sessions without one (QC could not
/// read the metadata) never match a date bound.
/// </remarks>
public sealed record SessionFilter(
    DateTimeOffset? From,
    DateTimeOffset? To,
    IReadOnlyList<string> Rigs,
    IReadOnlyList<string> Subjects,
    IReadOnlyList<string> Experimenters,
    IReadOnlyList<string> Sessions,
    string? ContractVersion,
    int Limit,
    int Offset);

/// <summary>A metric value of one result in one session, from the cache's <c>metrics</c> table.</summary>
/// <param name="Instance">Dynamic collection instance, <c>/</c>-joined; empty when there is none.</param>
/// <param name="Value">The value (booleans are 0 or 1); null when the test reported none.</param>
public sealed record MetricPoint(
    string SessionId,
    string Instance,
    string Name,
    double? Value,
    string? Unit,
    double? Min,
    double? Max);

/// <summary>A value a session filter can take, with the number of (latest) sessions that have it.</summary>
/// <param name="SessionId">For a session value held by exactly one session, that session's id; else null.</param>
public sealed record FacetValue(string Value, int Count, string? SessionId = null);

/// <summary>
/// The values the session filters can take, read once per cache load from the <c>sessions</c> view, each sorted
/// (ordinal). <see cref="Sessions"/> holds every distinct session id, asset name and session name.
/// </summary>
public sealed record SessionFacets(
    IReadOnlyList<FacetValue> Rigs,
    IReadOnlyList<FacetValue> Subjects,
    IReadOnlyList<FacetValue> Experimenters,
    IReadOnlyList<FacetValue> Sessions,
    IReadOnlyList<string> ContractVersions)
{
    /// <summary>No values (no cache).</summary>
    public static SessionFacets Empty { get; } = new([], [], [], [], []);
}
