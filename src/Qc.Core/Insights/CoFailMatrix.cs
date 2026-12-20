namespace Qc.Core.Insights;

/// <summary>A row of <see cref="InsightSql.CoFail"/>: <paramref name="N"/> sessions where both <paramref name="A"/> and <paramref name="B"/> failed.</summary>
public sealed record CoFailPair(string A, string B, int N);

/// <summary>
/// Checks that fail together: keys in clustered order, and per ordered pair the sessions where both failed.
/// <see cref="Share"/> is conditional, so the matrix is not symmetric.
/// </summary>
/// <param name="Keys">The keys, ordered so keys that fail together sit together.</param>
/// <param name="Failing">Per key (same order), the sessions where it failed.</param>
public sealed record CoFailMatrix(IReadOnlyList<string> Keys, IReadOnlyList<int> Failing, int[,] Both)
{
    /// <summary>Sessions where key <paramref name="b"/> failed among those where key <paramref name="a"/> failed (by position in <see cref="Keys"/>).</summary>
    public double Share(int a, int b) => Failing[a] == 0 ? 0 : (double)Both[a, b] / Failing[a];

    /// <summary>The matrix of <paramref name="pairs"/> (each key with itself gives its failing sessions), in <see cref="Order"/>.</summary>
    public static CoFailMatrix Build(IReadOnlyList<CoFailPair> pairs)
    {
        var keys = pairs.Select(p => p.A).Concat(pairs.Select(p => p.B)).Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToList();
        var at = keys.Select((k, i) => (k, i)).ToDictionary(p => p.k, p => p.i, StringComparer.Ordinal);
        var both = new int[keys.Count, keys.Count];
        foreach (var p in pairs) both[at[p.A], at[p.B]] = p.N;

        var order = Order(both);
        var sorted = new int[keys.Count, keys.Count];
        for (var i = 0; i < order.Count; i++)
        {
            for (var j = 0; j < order.Count; j++) sorted[i, j] = both[order[i], order[j]];
        }
        return new CoFailMatrix(order.Select(i => keys[i]).ToList(), order.Select(i => both[i, i]).ToList(), sorted);
    }

    /// <summary>
    /// A greedy nearest-neighbour order of the keys (by position): start at the key failing most often, then repeatedly
    /// take the key most similar to the last one taken, where similarity is the mean of the two conditional shares. Ties
    /// go to the key failing more often, then to the earlier position, so the order is the same every time.
    /// </summary>
    /// <param name="both">Per pair of keys, the sessions where both failed; the diagonal holds each key's failing sessions.</param>
    public static IReadOnlyList<int> Order(int[,] both)
    {
        var n = both.GetLength(0);
        double Share(int a, int b) => both[a, a] == 0 ? 0 : (double)both[a, b] / both[a, a];
        double Similar(int a, int b) => (Share(a, b) + Share(b, a)) / 2;

        var left = Enumerable.Range(0, n).ToList();
        var order = new List<int>(n);
        while (left.Count > 0)
        {
            var next = order.Count == 0
                ? left.OrderByDescending(i => both[i, i]).ThenBy(i => i).First()
                : left.OrderByDescending(i => Similar(order[^1], i)).ThenByDescending(i => both[i, i]).ThenBy(i => i).First();
            order.Add(next);
            left.Remove(next);
        }
        return order;
    }

    /// <summary>A short label for a key: its test name without <c>test_</c>, and the stream after <c>@</c>.</summary>
    public static string Abbreviate(string key)
    {
        var (_, test) = Matrix.MatrixDisplay.SplitKey(key);
        if (test.StartsWith("test_", StringComparison.Ordinal)) test = test[5..];
        var at = key.IndexOf(" @ ", StringComparison.Ordinal);
        return at < 0 ? test : $"{test} @ {key[(at + 3)..]}";
    }
}
