using Qc.Core.Cache;
using Qc.Core.Insights;
using Qc.Data.Cache;

namespace Qc.Data.Tests;

public class InsightsClientTests
{
    private const string Root = "https://data.example.org/qc/";

    private const string ManifestText = """
        {"format_version": 1, "tables": {"sessions": ["sessions/a.parquet"], "results": ["results/a.parquet"], "metrics": ["metrics/a.parquet"]}, "retired": []}
        """;

    private static readonly SessionFilter AnyFilter = new(null, null, [], [], [], [], null, 60, 0);

    private static (InsightsClient Client, FakeEngine Engine) Create(Func<string, IReadOnlyList<Dictionary<string, object?>>> answer, bool withManifest = true)
    {
        var http = new FakeHandler();
        if (withManifest) http.Respond(Root + "cache/manifest.json", ManifestText);
        var engine = new FakeEngine(sql => sql.StartsWith("CREATE", StringComparison.Ordinal) ? [] : answer(sql));
        return (new InsightsClient(new CacheClient(new HttpClient(http), engine, new Uri(Root))), engine);
    }

    [Fact]
    public async Task EveryReadIsNullWithoutACache()
    {
        var (client, engine) = Create(_ => throw new InvalidOperationException("no query without a cache"), withManifest: false);
        Assert.Null(await client.CountsAsync(AnyFilter, 0));
        Assert.Null(await client.RigHealthAsync(AnyFilter, false, 0));
        Assert.Null(await client.SubjectsAsync(AnyFilter, 0));
        Assert.Empty(engine.Queries);
    }

    [Fact]
    public async Task RigBucketsAreDaysFromDayNumbers()
    {
        var (client, _) = Create(_ =>
        [
            new() { ["rig"] = "rig-01", ["bucket"] = 20703L, ["n"] = 3L, ["k"] = 1L },
            new() { ["rig"] = null, ["bucket"] = 20703L, ["n"] = 1L, ["k"] = 1L },
        ]);
        var buckets = await client.RigHealthAsync(AnyFilter, false, 0);
        Assert.Equal([new RigBucket("rig-01", new DateOnly(2026, 9, 7), 3, 1)], buckets);
    }

    [Fact]
    public async Task SubjectRowsKeepTheirRankAndTheUnknownSubject()
    {
        var (client, _) = Create(_ =>
        [
            new() { ["rank"] = 1L, ["subject_id"] = "s1", ["session_id"] = "a", ["date"] = "2026-09-07T09:00:00Z", ["worst"] = "failed", ["subjects"] = 2L },
            new() { ["rank"] = 1L, ["subject_id"] = "s1", ["session_id"] = "b", ["date"] = null, ["worst"] = null, ["subjects"] = 2L },
            new() { ["rank"] = 2L, ["subject_id"] = null, ["session_id"] = "c", ["date"] = "2026-09-08T09:00:00Z", ["worst"] = "passed", ["subjects"] = 2L },
        ]);
        var timeline = (await client.SubjectsAsync(AnyFilter, 0))!;
        Assert.Equal(2, timeline.Subjects);
        Assert.Equal(["s1", null], timeline.Rows.Select(r => r.Subject));
        Assert.Equal(Qc.Core.Matrix.QcStatus.Failed, timeline.Rows[0].Sessions[0].Worst);
        Assert.Null(timeline.Rows[0].Sessions[1].Date);
    }

    [Fact]
    public async Task RigSpreadSplitsTheOverallRowFromTheRigs()
    {
        var (client, engine) = Create(_ =>
        [
            new() { ["name"] = "rate", ["rig"] = null, ["overall"] = true, ["n"] = 4L, ["lo"] = 1.0, ["q1"] = 2.0, ["median"] = 3.0, ["q3"] = 4.0, ["hi"] = 5.0 },
            new() { ["name"] = "rate", ["rig"] = "rig-01", ["overall"] = false, ["n"] = 2L, ["lo"] = 1.0, ["q1"] = 1.5, ["median"] = 2.0, ["q3"] = 2.5, ["hi"] = 3.0 },
        ]);
        var spread = Assert.Single((await client.RigSpreadAsync("K", ["a"]))!);
        Assert.Equal("rate", spread.Name);
        Assert.Equal(3.0, spread.Overall!.Median);
        Assert.Equal("rig-01", Assert.Single(spread.Rigs).Rig);
        Assert.Contains(engine.Queries, q => q.Contains("m.session_id IN ('a')", StringComparison.Ordinal));
    }

    [Fact]
    public async Task FailingAllKeepsTheOrderOfTheSessionsGiven()
    {
        var (client, _) = Create(_ => [new() { ["session_id"] = "a" }, new() { ["session_id"] = "c" }]);
        Assert.Equal(["c", "a"], await client.FailingAllAsync(["c", "b", "a"], ["K1", "K2"]));
        Assert.Empty((await client.FailingAllAsync([], ["K1"]))!);
    }

    [Fact]
    public async Task CompareResultsReadEverySessionInOneQueryWithTheirGroups()
    {
        var (client, engine) = Create(_ =>
        [
            new() { ["session_id"] = "r", ["key"] = "K.a", ["group"] = "Behavior", ["instance"] = null, ["status"] = "Failed" },
            new() { ["session_id"] = "x", ["key"] = "K.a", ["group"] = null, ["instance"] = "Side", ["status"] = "passed" },
            new() { ["session_id"] = "y", ["key"] = "K.a", ["group"] = "Behavior", ["instance"] = "", ["status"] = "unknown" },
            new() { ["session_id"] = "y", ["key"] = null, ["group"] = "Behavior", ["instance"] = "", ["status"] = "passed" },
        ]);
        var results = (await client.CompareResultsAsync(["r", "x", "y"]))!;
        Assert.Equal(
            [new CompareResult("r", "K.a", "Behavior", "", Qc.Core.Matrix.QcStatus.Failed), new CompareResult("x", "K.a", null, "Side", Qc.Core.Matrix.QcStatus.Passed)],
            results);
        Assert.Single(engine.Queries, q => q.Contains("FROM results", StringComparison.Ordinal) && q.Contains("session_id IN ('r', 'x', 'y')", StringComparison.Ordinal));
        Assert.Empty((await client.CompareResultsAsync([]))!);
    }
}
