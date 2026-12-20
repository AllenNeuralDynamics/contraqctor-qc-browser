using Qc.Core.Cache;
using Qc.Core.Matrix;

namespace Qc.Core.Insights;

/// <summary>A check (one instance of it) in two sessions; a null status means it is not in that session.</summary>
public sealed record StatusDiff(string Key, string Instance, QcStatus? A, QcStatus? B)
{
    public bool Changed => A != B;

    /// <summary>The worse of the two statuses' severities; -1 for a check in neither.</summary>
    public int Worst => Math.Max(Rank(A), Rank(B));

    internal static int Rank(QcStatus? status) => status is { } s ? QcStatuses.Severity(s) : -1;
}

/// <summary>A metric in two sessions; a null value means the session has none.</summary>
/// <param name="Min">Lower end of the expected range (session B's, else A's); null when none.</param>
/// <param name="Max">Upper end of the expected range (session B's, else A's); null when none.</param>
public sealed record MetricDiff(string Key, string Instance, string Name, double? A, double? B, string? Unit, double? Min, double? Max)
{
    /// <summary>B minus A; null unless both are numbers.</summary>
    public double? Delta => A is { } a && B is { } b && double.IsFinite(a) && double.IsFinite(b) ? b - a : null;

    public bool Changed => !Same(A, B);

    /// <summary>Whether <paramref name="value"/> is inside the expected range; null without a value or a range.</summary>
    public bool? Inside(double? value) =>
        value is not { } v || (Min is null && Max is null) ? null
        : double.IsFinite(v) && (Min is not { } lo || v >= lo) && (Max is not { } hi || v <= hi);

    private static bool Same(double? a, double? b) =>
        (a, b) switch
        {
            (null, null) => true,
            ({ } x, { } y) => x.Equals(y),
            _ => false,
        };
}

/// <summary>Two sessions side by side: every check and metric, the changed ones first.</summary>
public sealed record SessionComparison(IReadOnlyList<StatusDiff> Statuses, IReadOnlyList<MetricDiff> Metrics)
{
    /// <summary>
    /// Compares the results and metrics of session <paramref name="a"/> with those of <paramref name="b"/>. Statuses: the
    /// changed ones first, the worst change first (the worse of the two statuses by severity, then the larger jump),
    /// then by key and instance. Metrics: those whose being inside the expected range changed first, then the other
    /// changed ones, then by key, instance and name.
    /// </summary>
    public static SessionComparison Build(string a, string b, IReadOnlyList<ResultCellInput> results, IReadOnlyList<MetricRow> metrics)
    {
        var statuses = results
            .Where(r => r.SessionId == a || r.SessionId == b)
            .GroupBy(r => (r.Key, r.Instance))
            .Select(g => new StatusDiff(
                g.Key.Key,
                g.Key.Instance,
                g.Where(r => r.SessionId == a).Select(r => (QcStatus?)r.Status).FirstOrDefault(),
                g.Where(r => r.SessionId == b).Select(r => (QcStatus?)r.Status).FirstOrDefault()))
            .OrderBy(d => d.Changed ? 0 : 1)
            .ThenByDescending(d => d.Changed ? d.Worst : 0)
            .ThenByDescending(d => Math.Abs(StatusDiff.Rank(d.A) - StatusDiff.Rank(d.B)))
            .ThenBy(d => d.Key, StringComparer.Ordinal)
            .ThenBy(d => d.Instance, StringComparer.Ordinal)
            .ToList();

        var diffs = metrics
            .Where(m => m.SessionId == a || m.SessionId == b)
            .GroupBy(m => (m.Key, m.Instance, m.Name))
            .Select(g =>
            {
                var ma = g.FirstOrDefault(m => m.SessionId == a);
                var mb = g.FirstOrDefault(m => m.SessionId == b);
                var spec = mb is { } && (mb.Min is not null || mb.Max is not null) ? mb : ma;
                return new MetricDiff(g.Key.Key, g.Key.Instance, g.Key.Name, ma?.Value, mb?.Value, mb?.Unit ?? ma?.Unit, spec?.Min, spec?.Max);
            })
            .ToList();
        var ordered = diffs
            .OrderBy(d => d.Changed ? 0 : 1)
            .ThenBy(d => d.Inside(d.A) != d.Inside(d.B) ? 0 : 1)
            .ThenBy(d => d.Key, StringComparer.Ordinal)
            .ThenBy(d => d.Instance, StringComparer.Ordinal)
            .ThenBy(d => d.Name, StringComparer.Ordinal)
            .ToList();
        return new SessionComparison(statuses, ordered);
    }
}

/// <summary>A metric value of a session, of any check (see <see cref="InsightSql.MetricsOf"/>).</summary>
public sealed record MetricRow(string SessionId, string Key, string Instance, string Name, double? Value, string? Unit, double? Min, double? Max);

/// <summary>A session as a comparison shows it: its column, and its contract and contraqctor versions (null when unknown).</summary>
public sealed record CompareSession(SessionColumn Column, string? ContractName, string? ContractVersion, string? ContraqctorVersion);
