using Qc.Core.View;

namespace Qc.Core.Insights;

/// <summary>Where a mark of an insight leads: the matrix, with the view's filters narrowed to what the mark stands for.</summary>
public static class InsightLinks
{
    /// <summary>The views, by their route under <c>insights/</c>, in tab order.</summary>
    public static IReadOnlyList<string> Views { get; } = ["rigs", "cofail", "subjects", "versions"];

    /// <summary>A rig health cell: the rig, the days <paramref name="from"/> to <paramref name="to"/>, only failing rows.</summary>
    public static MatrixQuery RigCell(MatrixQuery query, string rig, DateOnly from, DateOnly to) =>
        Days(query, from, to) with { Rigs = [rig], OnlyFailing = true };

    /// <summary>
    /// A cell of the checks that fail together: the sessions where both failed (the newest <see cref="InsightCaps.LinkSessions"/>,
    /// as session chips), only failing rows.
    /// </summary>
    public static MatrixQuery CoFail(MatrixQuery query, IReadOnlyList<string> sessionIds) =>
        query with { Sessions = sessionIds.Take(InsightCaps.LinkSessions).ToList(), OnlyFailing = true, Page = 0 };

    /// <summary>A releases point: the week, and the contract version when the view is by contract (the matrix cannot filter by contraqctor version), only failing rows.</summary>
    public static MatrixQuery VersionWeek(MatrixQuery query, VersionField field, string version, DateOnly week) =>
        Days(query, week, week.AddDays(6)) with
        {
            Contract = field == VersionField.Contract && version != "unknown" ? version : query.Contract,
            OnlyFailing = true,
        };

    /// <summary>A rig of the rig comparison: the rig only.</summary>
    public static MatrixQuery Rig(MatrixQuery query, string rig) => query with { Rigs = [rig], Page = 0 };

    private static MatrixQuery Days(MatrixQuery query, DateOnly from, DateOnly to) =>
        query with { Range = DateRange.All, From = from, To = to, Page = 0 };
}
