using Qc.Core.Cache;
using Qc.Core.Matrix;

namespace Qc.Core.Charts;

/// <summary>A metric value placed on a chart: one session (and instance), at the session's date.</summary>
/// <param name="Rig">The session's rig, or <c>–</c> when it is not known.</param>
/// <param name="Instance">Dynamic collection instance; empty when there is none.</param>
/// <param name="Min">Lower end of the expected range this session recorded; null when it recorded none.</param>
/// <param name="Max">Upper end of the expected range this session recorded; null when it recorded none.</param>
public sealed record PlotPoint(string SessionId, DateTimeOffset Date, string Rig, string Instance, double Value, double? Min = null, double? Max = null);

/// <summary>The values of one metric of a check across sessions, ready to chart.</summary>
/// <param name="Unit">Unit of the newest session that gives one.</param>
/// <param name="Min">Lower end of the expected range in the newest session that gives a finite one.</param>
/// <param name="Max">Upper end of the expected range in the newest session that gives a finite one.</param>
/// <param name="Points">The plotted values, oldest session first.</param>
/// <param name="Rigs">Rigs of the plotted values, sorted (ordinal).</param>
/// <param name="Instances">Instances of the plotted values, sorted (ordinal); empty when the check has none.</param>
/// <param name="Undated">Values not plotted because their session has no date.</param>
/// <param name="Missing">Values not plotted because the check reported none, or one that is not finite.</param>
public sealed record MetricPlot(
    string Name,
    string? Unit,
    double? Min,
    double? Max,
    IReadOnlyList<PlotPoint> Points,
    IReadOnlyList<string> Rigs,
    IReadOnlyList<string> Instances,
    int Undated,
    int Missing)
{
    /// <summary>
    /// Whether sessions give different expected ranges (different finite min or max values); <see cref="Min"/> and
    /// <see cref="Max"/> are then the newest session's.
    /// </summary>
    public bool RangeVaries { get; init; }

    /// <summary>Whether a value is outside the expected range (<see cref="Min"/> to <see cref="Max"/>); false without one.</summary>
    public bool Outside(double value) => (Min is { } lo && value < lo) || (Max is { } hi && value > hi);

    /// <summary>
    /// Whether a point is outside the newest range (<see cref="Outside"/>) but inside the range its own session recorded:
    /// an older session judged by a spec that changed since, not a failure of its own.
    /// </summary>
    public bool InsideItsOwnRange(PlotPoint point) =>
        Outside(point.Value)
        && (point.Min is not null || point.Max is not null)
        && !((point.Min is { } lo && point.Value < lo) || (point.Max is { } hi && point.Value > hi));

    /// <summary>
    /// One plot per metric name (sorted, ordinal) of <paramref name="metrics"/>. Values of sessions not in
    /// <paramref name="sessions"/> are ignored.
    /// </summary>
    /// <param name="sessions">The sessions, newest first (as <see cref="Cache.SessionFilter"/> pages them).</param>
    public static IReadOnlyList<MetricPlot> Build(IReadOnlyList<MetricPoint> metrics, IReadOnlyList<SessionColumn> sessions)
    {
        var order = new Dictionary<string, (int Index, SessionColumn Column)>(StringComparer.Ordinal);
        for (var i = 0; i < sessions.Count; i++) order.TryAdd(sessions[i].SessionId, (i, sessions[i]));

        var plots = new List<MetricPlot>();
        foreach (var name in metrics.GroupBy(m => m.Name, StringComparer.Ordinal).OrderBy(g => g.Key, StringComparer.Ordinal))
        {
            var known = name.Where(m => order.ContainsKey(m.SessionId)).OrderBy(m => order[m.SessionId].Index).ToList();
            double? Newest(Func<MetricPoint, double?> pick) => known.Select(pick).FirstOrDefault(v => v is { } d && double.IsFinite(d));

            var points = new List<PlotPoint>();
            int undated = 0, missing = 0;
            foreach (var m in known)
            {
                var column = order[m.SessionId].Column;
                // NaN and infinities cannot be placed on an axis: they count as no value
                if (m.Value is not { } value || !double.IsFinite(value)) missing++;
                else if (column.Date is not { } date) undated++;
                else points.Add(new PlotPoint(m.SessionId, date, MatrixDisplay.Rig(column), m.Instance, value, Finite(m.Min), Finite(m.Max)));
            }
            points.Sort((a, b) => a.Date.CompareTo(b.Date));

            plots.Add(new MetricPlot(
                name.Key,
                known.Select(m => m.Unit).FirstOrDefault(u => !string.IsNullOrEmpty(u)),
                Newest(m => m.Min),
                Newest(m => m.Max),
                points,
                points.Select(p => p.Rig).Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToList(),
                points.Select(p => p.Instance).Where(i => i.Length > 0).Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToList(),
                undated,
                missing)
            {
                RangeVaries = Distinct(known.Select(m => m.Min)) > 1 || Distinct(known.Select(m => m.Max)) > 1,
            });
        }
        return plots;
    }

    private static double? Finite(double? value) => value is { } v && double.IsFinite(v) ? v : null;

    private static int Distinct(IEnumerable<double?> values) =>
        values.OfType<double>().Where(double.IsFinite).Distinct().Count();
}
