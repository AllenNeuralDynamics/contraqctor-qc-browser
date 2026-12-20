namespace Qc.Core.Insights;

/// <summary>A row of <see cref="InsightSql.RigHealth"/>: <paramref name="N"/> sessions of a rig in a bucket, <paramref name="K"/> of them failing.</summary>
/// <param name="Bucket">The day, or the Monday of the week.</param>
public sealed record RigBucket(string Rig, DateOnly Bucket, int N, int K);

/// <summary>A heatmap cell: sessions and failing sessions.</summary>
public sealed record RigCell(int N, int K)
{
    /// <summary>The share of the sessions with a failed or error result.</summary>
    public double Rate => N == 0 ? 0 : (double)K / N;
}

/// <summary>A heatmap row: one rig, one cell per column (null for no sessions).</summary>
public sealed record RigRow(string Rig, IReadOnlyList<RigCell?> Cells);

/// <summary>Rig health over time: rigs by days or weeks, the share of sessions failing.</summary>
/// <param name="ByDay">Columns are days (else weeks starting on Monday).</param>
/// <param name="Columns">The first day of each column, oldest first, without gaps.</param>
/// <param name="Rows">Rigs, the worst in the newest column first.</param>
public sealed record RigHealth(bool ByDay, IReadOnlyList<DateOnly> Columns, IReadOnlyList<RigRow> Rows)
{
    /// <summary>Whether to count by day: the filter's days are both set and span at most <see cref="InsightCaps.RigDays"/> days.</summary>
    public static bool UseDays(DateOnly? from, DateOnly? to) =>
        from is { } f && to is { } t && t.DayNumber - f.DayNumber < InsightCaps.RigDays;

    /// <summary>
    /// The heatmap of <paramref name="buckets"/>. By day with both <paramref name="from"/> and <paramref name="to"/> given,
    /// the columns are those days; else they run from the oldest to the newest bucket. Rows are sorted by the failing
    /// share in the newest column, worst first; rigs without sessions in it come after, and ties go by rig name.
    /// </summary>
    public static RigHealth Build(IReadOnlyList<RigBucket> buckets, bool byDay, DateOnly? from = null, DateOnly? to = null)
    {
        var step = byDay ? 1 : 7;
        DateOnly first, last;
        if (byDay && from is { } f && to is { } t)
        {
            (first, last) = (f, t);
        }
        else if (buckets.Count > 0)
        {
            (first, last) = (buckets.Min(b => b.Bucket), buckets.Max(b => b.Bucket));
        }
        else
        {
            return new RigHealth(byDay, [], []);
        }

        var columns = new List<DateOnly>();
        for (var day = first; day <= last; day = day.AddDays(step)) columns.Add(day);
        var index = columns.Select((c, i) => (c, i)).ToDictionary(p => p.c, p => p.i);

        var rows = buckets
            .GroupBy(b => b.Rig, StringComparer.Ordinal)
            .Select(g =>
            {
                var cells = new RigCell?[columns.Count];
                foreach (var b in g)
                {
                    if (index.TryGetValue(b.Bucket, out var i)) cells[i] = new RigCell(b.N, b.K);
                }
                return new RigRow(g.Key, cells);
            })
            .Where(r => r.Cells.Any(c => c is not null))
            .OrderBy(r => r.Cells.Count == 0 || r.Cells[^1] is null ? 1 : 0)
            .ThenByDescending(r => r.Cells.Count == 0 ? 0 : r.Cells[^1]?.Rate ?? 0)
            .ThenBy(r => r.Rig, StringComparer.Ordinal)
            .ToList();
        return new RigHealth(byDay, columns, rows);
    }

    /// <summary>The last day of the column starting on <paramref name="column"/>.</summary>
    public DateOnly End(DateOnly column) => ByDay ? column : column.AddDays(6);
}
