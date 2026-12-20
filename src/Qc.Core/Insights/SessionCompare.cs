using Qc.Core.Matrix;
using Qc.Core.Results;
using Qc.Core.View;

namespace Qc.Core.Insights;

/// <summary>
/// The sessions a comparison shows, in order, by session id; the first is the reference the others are compared with.
/// Ids are kept as given (they come from the cache or the address, never parsed); empty ones and repeats are dropped,
/// and only the first <see cref="Most"/> are kept.
/// </summary>
public sealed record CompareSelection
{
    /// <summary>The fewest sessions a comparison needs.</summary>
    public const int Fewest = 2;

    /// <summary>The most sessions a comparison shows.</summary>
    public const int Most = 8;

    public static CompareSelection Empty { get; } = new([]);

    private CompareSelection(IReadOnlyList<string> sessions) => Sessions = sessions;

    /// <summary>The session ids, the reference first.</summary>
    public IReadOnlyList<string> Sessions { get; }

    /// <summary>The reference session; null when none is picked.</summary>
    public string? Reference => Sessions.Count > 0 ? Sessions[0] : null;

    /// <summary>True with enough sessions to compare.</summary>
    public bool Ready => Sessions.Count >= Fewest;

    /// <summary>True when no more sessions can be added.</summary>
    public bool Full => Sessions.Count >= Most;

    /// <summary>The selection of <paramref name="sessionIds"/>, in order: the first is the reference.</summary>
    public static CompareSelection Of(IEnumerable<string?> sessionIds) =>
        new(sessionIds.OfType<string>().Where(s => s.Trim().Length > 0).Distinct(StringComparer.Ordinal).Take(Most).ToList());

    /// <summary>
    /// The selection of the compare page's address parameters: <c>ref</c>, then each <c>s</c> in order. The links of the
    /// two-session page still read: <c>a</c> is the reference (when there is no <c>ref</c>) and <c>b</c> comes after the
    /// <c>s</c> sessions.
    /// </summary>
    public static CompareSelection From(string? reference, IEnumerable<string>? others, string? a = null, string? b = null) =>
        Of([string.IsNullOrWhiteSpace(reference) ? a : reference, .. others ?? [], b]);

    /// <summary>Reads the selection from an address query (with or without the leading <c>?</c>); see <see cref="From"/>.</summary>
    public static CompareSelection Parse(string query)
    {
        var pairs = MatrixQuery.OtherParameters(query);
        string? First(string name) => pairs.Where(p => p.Key == name).Select(p => p.Value).FirstOrDefault();
        return From(First("ref"), pairs.Where(p => p.Key == "s").Select(p => p.Value), First("a"), First("b"));
    }

    /// <summary>The address parameters: <c>ref</c> for the reference, then one <c>s</c> per other session, in order.</summary>
    public IReadOnlyList<KeyValuePair<string, string>> Parameters() =>
        Sessions.Select((id, i) => new KeyValuePair<string, string>(i == 0 ? "ref" : "s", id)).ToList();

    /// <summary>With <paramref name="sessionId"/> added last (unchanged when it is already in, or when full).</summary>
    public CompareSelection Add(string sessionId) => Of([.. Sessions, sessionId]);

    /// <summary>Without <paramref name="sessionId"/>; removing the reference makes the next session the reference.</summary>
    public CompareSelection Remove(string sessionId) => Of(Sessions.Where(s => s != sessionId));

    /// <summary>With <paramref name="sessionId"/> as the reference, the others in their order (unchanged when it is not in).</summary>
    public CompareSelection WithReference(string sessionId) =>
        Sessions.Contains(sessionId, StringComparer.Ordinal) ? Of([sessionId, .. Sessions.Where(s => s != sessionId)]) : this;

    public bool Equals(CompareSelection? other) => other is not null && Sessions.SequenceEqual(other.Sessions, StringComparer.Ordinal);

    public override int GetHashCode() => Sessions.Aggregate(0, (h, s) => HashCode.Combine(h, StringComparer.Ordinal.GetHashCode(s)));
}

/// <summary>A result of a compared session, with its group (see <see cref="InsightSql.CompareResults"/>).</summary>
/// <param name="Group">The group its suite ran in, as in <c>results.json</c>; null or empty when ungrouped.</param>
/// <param name="Instance">Dynamic collection instance; empty when there is none.</param>
public sealed record CompareResult(string SessionId, string Key, string? Group, string Instance, QcStatus Status);

/// <summary>A check (one instance of it) in each compared session, in the sessions' order; a null status means it is not in that session.</summary>
public sealed record CompareRow(string Key, string Instance, IReadOnlyList<QcStatus?> Statuses)
{
    /// <summary>True when the status in session <paramref name="column"/> is not the reference's (never for the reference).</summary>
    public bool DiffersAt(int column) => column > 0 && Statuses[column] != Statuses[0];

    /// <summary>True when any session's status is not the reference's.</summary>
    public bool Differs => Statuses.Skip(1).Any(s => s != Statuses[0]);
}

/// <summary>The checks of one group (data stream), as the session page groups them.</summary>
/// <param name="Group">The group, or <see cref="ResultDisplay.NoGroup"/>.</param>
public sealed record CompareGroup(string Group, IReadOnlyList<CompareRow> Rows)
{
    /// <summary>The group as people read it, as on the session page.</summary>
    public string Name => ResultDisplay.GroupName(Group);

    /// <summary>The rows where a session differs from the reference.</summary>
    public int Differing => Rows.Count(r => r.Differs);
}

/// <summary>A metric in each compared session, in the sessions' order; a null value means that session has none.</summary>
/// <param name="Min">Lower end of the expected range (the reference's, else the first session's that has one); null when none.</param>
/// <param name="Max">Upper end of the expected range (as <paramref name="Min"/>); null when none.</param>
public sealed record MetricCompare(string Key, string Instance, string Name, IReadOnlyList<double?> Values, string? Unit, double? Min, double? Max)
{
    /// <summary>The value of session <paramref name="column"/> minus the reference's; null for the reference and unless both are finite numbers.</summary>
    public double? Delta(int column) =>
        column > 0 && Values[0] is { } r && Values[column] is { } v && double.IsFinite(r) && double.IsFinite(v) ? v - r : null;

    /// <summary>True when the value of session <paramref name="column"/> is not the reference's (never for the reference).</summary>
    public bool DiffersAt(int column) => column > 0 && !Same(Values[0], Values[column]);

    /// <summary>True when any session's value is not the reference's.</summary>
    public bool Differs => Enumerable.Range(1, Math.Max(0, Values.Count - 1)).Any(DiffersAt);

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

/// <summary>
/// Sessions side by side, each compared with the first (the reference): every check, grouped by data stream as the
/// session page groups them, and every metric.
/// </summary>
/// <param name="Sessions">The session ids, the reference first; the statuses and values are in this order.</param>
public sealed record SessionComparison(IReadOnlyList<string> Sessions, IReadOnlyList<CompareGroup> Groups, IReadOnlyList<MetricCompare> Metrics)
{
    /// <summary>The check rows where a session differs from the reference.</summary>
    public int ChecksDiffering => Groups.Sum(g => g.Differing);

    /// <summary>The checks, in every group.</summary>
    public int Checks => Groups.Sum(g => g.Rows.Count);

    /// <summary>The metrics where a session differs from the reference.</summary>
    public int MetricsDiffering => Metrics.Count(m => m.Differs);

    /// <summary>
    /// Compares <paramref name="sessions"/> (the first is the reference). Groups are ordered by name, results without a
    /// group last; rows by key then instance; metrics by key, instance and name. A check's group is the one its result
    /// has in the first session (in <paramref name="sessions"/>' order) that ran it. Results and metrics of other
    /// sessions are ignored.
    /// </summary>
    public static SessionComparison Build(IReadOnlyList<string> sessions, IReadOnlyList<CompareResult> results, IReadOnlyList<MetricRow> metrics)
    {
        var index = new Dictionary<string, int>(StringComparer.Ordinal);
        for (var i = 0; i < sessions.Count; i++) index.TryAdd(sessions[i], i);

        var groups = results
            .Where(r => index.ContainsKey(r.SessionId))
            .GroupBy(r => (r.Key, r.Instance))
            .Select(g =>
            {
                var statuses = new QcStatus?[sessions.Count];
                foreach (var r in g)
                {
                    var i = index[r.SessionId];
                    // two results of one check and instance in a session (should not happen): the worse one
                    statuses[i] = statuses[i] is { } s ? QcStatuses.Worst([s, r.Status]) : r.Status;
                }
                var group = g.OrderBy(r => index[r.SessionId]).Select(r => r.Group).FirstOrDefault(n => !string.IsNullOrEmpty(n));
                return (Group: group ?? ResultDisplay.NoGroup, Row: new CompareRow(g.Key.Key, g.Key.Instance, statuses));
            })
            .GroupBy(x => x.Group, StringComparer.Ordinal)
            .OrderBy(g => g.Key == ResultDisplay.NoGroup ? 1 : 0)
            .ThenBy(g => g.Key, StringComparer.Ordinal)
            .Select(g => new CompareGroup(
                g.Key,
                g.Select(x => x.Row).OrderBy(r => r.Key, StringComparer.Ordinal).ThenBy(r => r.Instance, StringComparer.Ordinal).ToList()))
            .ToList();

        var compared = metrics
            .Where(m => index.ContainsKey(m.SessionId))
            .GroupBy(m => (m.Key, m.Instance, m.Name))
            .Select(g =>
            {
                var values = new double?[sessions.Count];
                foreach (var m in g) values[index[m.SessionId]] ??= m.Value;
                var ordered = g.OrderBy(m => index[m.SessionId]).ToList();
                var spec = ordered.FirstOrDefault(m => m.Min is not null || m.Max is not null);
                var unit = ordered.Select(m => m.Unit).FirstOrDefault(u => u is not null);
                return new MetricCompare(g.Key.Key, g.Key.Instance, g.Key.Name, values, unit, spec?.Min, spec?.Max);
            })
            .OrderBy(m => m.Key, StringComparer.Ordinal)
            .ThenBy(m => m.Instance, StringComparer.Ordinal)
            .ThenBy(m => m.Name, StringComparer.Ordinal)
            .ToList();

        return new SessionComparison(sessions, groups, compared);
    }

    /// <summary>The groups to show: every row with <paramref name="all"/>, else only rows that differ from the reference (and groups left with rows).</summary>
    public IReadOnlyList<CompareGroup> ShownGroups(bool all) =>
        all
            ? Groups
            : Groups.Select(g => g with { Rows = g.Rows.Where(r => r.Differs).ToList() }).Where(g => g.Rows.Count > 0).ToList();

    /// <summary>The metrics to show: all with <paramref name="all"/>, else only those that differ from the reference.</summary>
    public IReadOnlyList<MetricCompare> ShownMetrics(bool all) => all ? Metrics : Metrics.Where(m => m.Differs).ToList();
}

/// <summary>A metric value of a session, of any check (see <see cref="InsightSql.MetricsOf"/>).</summary>
public sealed record MetricRow(string SessionId, string Key, string Instance, string Name, double? Value, string? Unit, double? Min, double? Max);

/// <summary>A session as a comparison shows it: its column, and its contract and contraqctor versions (null when unknown).</summary>
public sealed record CompareSession(SessionColumn Column, string? ContractName, string? ContractVersion, string? ContraqctorVersion);
