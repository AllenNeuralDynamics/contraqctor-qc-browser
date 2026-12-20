namespace Qc.Core.Insights;

/// <summary>A version's sessions in the filter: <paramref name="N"/> sessions, <paramref name="K"/> failing, first and last seen (null without dates).</summary>
public sealed record VersionSummary(string Version, int N, int K, DateOnly? FirstSeen, DateOnly? LastSeen)
{
    public double Rate => N == 0 ? 0 : (double)K / N;
}

/// <summary>A version's sessions in one week (starting on <paramref name="Week"/>, a Monday).</summary>
public sealed record VersionWeek(string Version, DateOnly Week, int N, int K)
{
    public double Rate => N == 0 ? 0 : (double)K / N;
}

/// <summary>A key's sessions in one version: where it ran and where it failed or errored.</summary>
public sealed record KeyShare(string Version, string Key, int Ran, int Failing)
{
    public double Rate => Ran == 0 ? 0 : (double)Failing / Ran;
}

/// <summary>A key that fails more often in a version than in the one before it.</summary>
/// <param name="Before">The failing share in the previous version.</param>
/// <param name="After">The failing share in this version.</param>
public sealed record Regression(string Key, double Before, double After)
{
    public double Rise => After - Before;
}

/// <summary>The releases view's arithmetic.</summary>
public static class Releases
{
    /// <summary>
    /// The versions to draw: the <paramref name="max"/> newest by first seen (versions never seen on a date last), shown
    /// oldest first.
    /// </summary>
    public static IReadOnlyList<VersionSummary> Shown(IReadOnlyList<VersionSummary> versions, int max = InsightCaps.Versions) =>
        Chronological(versions).TakeLast(max).ToList();

    /// <summary>The versions by first seen, oldest first; those never seen on a date come last, by name.</summary>
    public static IReadOnlyList<VersionSummary> Chronological(IEnumerable<VersionSummary> versions) =>
        versions
            .OrderBy(v => v.FirstSeen is null ? 1 : 0)
            .ThenBy(v => v.FirstSeen ?? DateOnly.MaxValue)
            .ThenBy(v => v.Version, StringComparer.Ordinal)
            .ToList();

    /// <summary>
    /// Per version (in <paramref name="versions"/>' order; the first has none), the keys whose failing share rose the most
    /// against the version before it: only keys that ran in both, with a rise above zero, the largest first (ties by key),
    /// at most <paramref name="top"/>.
    /// </summary>
    public static IReadOnlyDictionary<string, IReadOnlyList<Regression>> Regressions(
        IReadOnlyList<string> versions, IReadOnlyList<KeyShare> shares, int top = InsightCaps.RegressionKeys)
    {
        var byVersion = shares
            .Where(s => s.Ran > 0)
            .GroupBy(s => s.Version, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.ToDictionary(s => s.Key, StringComparer.Ordinal), StringComparer.Ordinal);
        var result = new Dictionary<string, IReadOnlyList<Regression>>(StringComparer.Ordinal);
        for (var i = 0; i < versions.Count; i++)
        {
            if (i == 0 || !byVersion.TryGetValue(versions[i], out var now) || !byVersion.TryGetValue(versions[i - 1], out var before))
            {
                result[versions[i]] = [];
                continue;
            }
            result[versions[i]] = now.Values
                .Where(s => before.ContainsKey(s.Key))
                .Select(s => new Regression(s.Key, before[s.Key].Rate, s.Rate))
                .Where(r => r.Rise > 0)
                .OrderByDescending(r => r.Rise)
                .ThenBy(r => r.Key, StringComparer.Ordinal)
                .Take(top)
                .ToList();
        }
        return result;
    }
}
