namespace Qc.Core.Cache;

/// <summary>Which sessions to show, newest first.</summary>
/// <param name="From">Earliest session date (inclusive); null for no bound.</param>
/// <param name="To">Latest session date (inclusive); null for no bound.</param>
/// <param name="Rigs">Rig names to keep; empty keeps every rig.</param>
/// <param name="Subjects">Subject ids to keep; empty keeps every subject.</param>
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

/// <summary>The values the session filters can take, each sorted (ordinal).</summary>
public sealed record SessionFacets(
    IReadOnlyList<string> Rigs,
    IReadOnlyList<string> Subjects,
    IReadOnlyList<string> ContractVersions)
{
    /// <summary>No values (no cache).</summary>
    public static SessionFacets Empty { get; } = new([], [], []);
}
