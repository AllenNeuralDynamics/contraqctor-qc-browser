namespace Qc.Core.Insights;

/// <summary>The spread of a metric's values on one rig (or over every rig): five numbers and the count.</summary>
public sealed record SpreadBox(string Rig, int N, double Lo, double Q1, double Median, double Q3, double Hi);

/// <summary>One metric of a check per rig (see <see cref="InsightSql.RigSpread"/>).</summary>
/// <param name="Overall">The spread over every rig; null without values.</param>
/// <param name="Rigs">The rigs shown, by median (lowest first).</param>
/// <param name="TotalRigs">Rigs with values, shown or not.</param>
public sealed record RigSpread(string Name, SpreadBox? Overall, IReadOnlyList<SpreadBox> Rigs, int TotalRigs)
{
    /// <summary>Whether only some rigs are shown.</summary>
    public bool Cut => Rigs.Count < TotalRigs;

    /// <summary>
    /// The rigs to show of <paramref name="rigs"/>, sorted by median (ties by rig). With more than
    /// <see cref="InsightCaps.RigsBeforeCut"/>, only the <see cref="InsightCaps.RigsShownWhenCut"/> whose medians are
    /// furthest from the overall median (ties by rig), plus every rig in <paramref name="picked"/>.
    /// </summary>
    public static RigSpread Build(string name, SpreadBox? overall, IReadOnlyList<SpreadBox> rigs, IReadOnlyCollection<string> picked)
    {
        IEnumerable<SpreadBox> shown = rigs;
        if (rigs.Count > InsightCaps.RigsBeforeCut)
        {
            var center = overall?.Median ?? 0;
            var far = rigs
                .OrderByDescending(r => Math.Abs(r.Median - center))
                .ThenBy(r => r.Rig, StringComparer.Ordinal)
                .Take(InsightCaps.RigsShownWhenCut)
                .Select(r => r.Rig)
                .ToHashSet(StringComparer.Ordinal);
            shown = rigs.Where(r => far.Contains(r.Rig) || picked.Contains(r.Rig, StringComparer.Ordinal));
        }
        return new RigSpread(
            name,
            overall,
            shown.OrderBy(r => r.Median).ThenBy(r => r.Rig, StringComparer.Ordinal).ToList(),
            rigs.Count);
    }
}
