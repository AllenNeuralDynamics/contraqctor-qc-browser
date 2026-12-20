using System.Net;
using Qc.Core.Cache;
using Qc.Core.Matrix;
using Qc.Data.Cache;

namespace Qc.Data.Tests;

public class CacheClientTests
{
    private const string Root = "https://data.example.org/qc/";
    private const string ManifestUrl = Root + "cache/manifest.json";

    private const string ManifestText = """
        {
          "format_version": 1,
          "tables": {
            "sessions": ["sessions/part-1.parquet"],
            "results": ["results/part-1.parquet"],
            "metrics": ["metrics/part-1.parquet"]
          },
          "updated": "2026-12-19T10:00:00+00:00",
          "retired": [{"path": "sessions/part-0.parquet", "retired": "2026-12-18T00:00:00+00:00"}],
          "unknown": true
        }
        """;

    private static readonly SessionFilter AnyFilter = new(null, null, [], [], null, 60, 0);

    private static (CacheClient Client, FakeHandler Http, FakeEngine Engine) Create(
        Func<string, IReadOnlyList<Dictionary<string, object?>>>? answer = null,
        bool withManifest = true,
        ListLogger<CacheClient>? logger = null)
    {
        var http = new FakeHandler();
        if (withManifest) http.Respond(ManifestUrl, ManifestText);
        var engine = new FakeEngine(answer);
        return (new CacheClient(new HttpClient(http), engine, new Uri(Root), logger), http, engine);
    }

    [Fact]
    public async Task LoadReturnsNullWhenTheManifestIsMissing()
    {
        var (client, http, engine) = Create(withManifest: false);

        Assert.Null(await client.LoadAsync());
        Assert.Equal(ManifestUrl, Assert.Single(http.Requests).AbsoluteUri);
        Assert.Empty(engine.Queries);
    }

    [Fact]
    public async Task LoadParsesTheManifestAndCreatesTheLatestViews()
    {
        var (client, _, engine) = Create();

        var manifest = await client.LoadAsync();

        Assert.NotNull(manifest);
        Assert.Equal(["sessions/part-1.parquet"], manifest.Tables["sessions"]);
        Assert.Equal(new DateTimeOffset(2026, 12, 19, 10, 0, 0, TimeSpan.Zero), manifest.Updated);
        var sql = Assert.Single(engine.Queries);
        Assert.Equal(CacheSql.LatestViews(manifest, new Uri(Root + "cache/")), sql);
        Assert.Contains("'https://data.example.org/qc/cache/sessions/part-1.parquet'", sql);
        Assert.DoesNotContain("part-0", sql);
    }

    [Fact]
    public async Task LoadAppendsTheMissingSlashToTheRoot()
    {
        var http = new FakeHandler().Respond(ManifestUrl, ManifestText);
        var client = new CacheClient(new HttpClient(http), new FakeEngine(), new Uri("https://data.example.org/qc"));

        Assert.NotNull(await client.LoadAsync());
    }

    [Fact]
    public async Task LoadRejectsAnUnknownFormatVersion()
    {
        var http = new FakeHandler().Respond(ManifestUrl, """{"format_version": 2, "tables": {}}""");
        var client = new CacheClient(new HttpClient(http), new FakeEngine(), new Uri(Root));

        var error = await Assert.ThrowsAsync<InvalidDataException>(() => client.LoadAsync());
        Assert.Contains("format_version 2", error.Message);
    }

    [Fact]
    public async Task LoadReportsOtherHttpFailuresWithTheUrl()
    {
        var http = new FakeHandler().Respond(ManifestUrl, "oops", HttpStatusCode.InternalServerError);
        var client = new CacheClient(new HttpClient(http), new FakeEngine(), new Uri(Root));

        var error = await Assert.ThrowsAsync<HttpRequestException>(() => client.LoadAsync());
        Assert.Contains(ManifestUrl, error.Message);
        Assert.Equal(HttpStatusCode.InternalServerError, error.StatusCode);
    }

    [Fact]
    public async Task LoadExplainsThatS3Answers403ForAMissingManifest()
    {
        var http = new FakeHandler().Respond(ManifestUrl, "denied", HttpStatusCode.Forbidden);
        var client = new CacheClient(new HttpClient(http), new FakeEngine(), new Uri(Root));

        var error = await Assert.ThrowsAsync<HttpRequestException>(() => client.LoadAsync());
        Assert.Equal(HttpStatusCode.Forbidden, error.StatusCode);
        Assert.Contains(ManifestUrl, error.Message);
        Assert.Contains("S3 answers 403 for a missing object when listing is not allowed", error.Message);
        Assert.Contains("the cache may not exist yet, or access is denied", error.Message);
    }

    [Fact]
    public async Task SessionsMapsEngineRowsToColumns()
    {
        var (client, _, engine) = Create(sql => sql.StartsWith("SELECT session_id, run_id", StringComparison.Ordinal)
            ?
            [
                new()
                {
                    ["session_id"] = "s1", ["run_id"] = "s1@2026-12-20T01:07:48.149930Z", ["asset_name"] = "asset_1",
                    ["date"] = "2026-12-19T15:30:00.000Z", ["rig_name"] = "rig-a", ["subject_id"] = "000001",
                },
                new()
                {
                    ["session_id"] = "s2", ["run_id"] = "s2@x", ["asset_name"] = "asset_2",
                    ["date"] = null, ["rig_name"] = null, ["subject_id"] = null,
                },
            ]
            : []);

        var sessions = await client.SessionsAsync(AnyFilter);

        Assert.Equal(
        [
            new SessionColumn("s1", "s1@2026-12-20T01:07:48.149930Z", "asset_1",
                new DateTimeOffset(2026, 12, 19, 15, 30, 0, TimeSpan.Zero), "rig-a", "000001"),
            new SessionColumn("s2", "s2@x", "asset_2", null, null, null),
        ], sessions);
        Assert.Equal(2, engine.Queries.Count);
        Assert.Equal(CacheSql.Sessions(AnyFilter), engine.Queries[1]);
    }

    [Fact]
    public async Task SessionFindsOneSessionAndItsAssetName()
    {
        var (client, _, engine) = Create(sql => sql == CacheSql.Session("s1")
            ?
            [
                new()
                {
                    ["session_id"] = "s1", ["run_id"] = "r1", ["asset_name"] = "behavior_s1",
                    ["date"] = null, ["rig_name"] = null, ["subject_id"] = "000001",
                },
            ]
            : []);

        Assert.Equal(new SessionColumn("s1", "r1", "behavior_s1", null, null, "000001"), await client.SessionAsync("s1"));
        Assert.Null(await client.SessionAsync("other"));
        Assert.Equal(CacheSql.Session("s1"), engine.Queries[1]);
    }

    [Fact]
    public async Task SessionIsNullWithoutACache()
    {
        var (client, _, engine) = Create(withManifest: false);

        Assert.Null(await client.SessionAsync("s1"));
        Assert.Empty(engine.Queries);
    }

    [Fact]
    public async Task FacetsSortsTheValuesOfEachFacet()
    {
        var (client, _, _) = Create(sql => sql == CacheSql.Facets()
            ?
            [
                new() { ["facet"] = "rig", ["value"] = "rig-b" },
                new() { ["facet"] = "subject", ["value"] = "100002" },
                new() { ["facet"] = "rig", ["value"] = "rig-a" },
                new() { ["facet"] = "contract", ["value"] = "1.1.0" },
                new() { ["facet"] = "subject", ["value"] = "100001" },
                new() { ["facet"] = "contract", ["value"] = "1.0.0" },
                new() { ["facet"] = "other", ["value"] = "x" },
            ]
            : []);

        var facets = await client.FacetsAsync();

        Assert.Equal(["rig-a", "rig-b"], facets.Rigs);
        Assert.Equal(["100001", "100002"], facets.Subjects);
        Assert.Equal(["1.0.0", "1.1.0"], facets.ContractVersions);
    }

    [Fact]
    public async Task AMissingCacheHasNoFacets()
    {
        var (client, _, engine) = Create(withManifest: false);

        var facets = await client.FacetsAsync();

        Assert.Empty(facets.Rigs);
        Assert.Empty(facets.Subjects);
        Assert.Empty(facets.ContractVersions);
        Assert.Empty(engine.Queries);
    }

    [Fact]
    public async Task CreatesTheViewsOnlyOnce()
    {
        var (client, http, engine) = Create();

        await client.SessionsAsync(AnyFilter);
        await client.ResultsAsync(["s1"]);
        await client.MetricsAsync("k", ["s1"]);

        Assert.Single(http.Requests);
        Assert.Single(engine.Queries, q => q.StartsWith("CREATE OR REPLACE VIEW", StringComparison.Ordinal));
    }

    [Fact]
    public async Task AMissingCacheHasNoSessionsResultsOrMetrics()
    {
        var (client, _, engine) = Create(withManifest: false);

        Assert.Empty(await client.SessionsAsync(AnyFilter));
        Assert.Empty(await client.ResultsAsync(["s1"]));
        Assert.Empty(await client.MetricsAsync("k", ["s1"]));
        Assert.Empty(engine.Queries);
    }

    [Fact]
    public async Task ResultsMapsEngineRowsToCellInputs()
    {
        var (client, _, engine) = Create(sql => sql.StartsWith("SELECT session_id, \"key\"", StringComparison.Ordinal)
            ?
            [
                new()
                {
                    ["session_id"] = "s1", ["key"] = "CameraQc.test_frames @ Behavior.Cameras[*]",
                    ["stream_path"] = "Behavior.Cameras", ["instance"] = "FaceCamera/0", ["status"] = "failed",
                    ["message"] = "dropped frames",
                },
                new()
                {
                    ["session_id"] = "s1", ["key"] = "RigQc.test_rig", ["stream_path"] = null,
                    ["instance"] = null, ["status"] = "PASSED", ["message"] = null,
                },
            ]
            : []);

        var results = await client.ResultsAsync(["s1"]);

        Assert.Equal(
        [
            new ResultCellInput("s1", "CameraQc.test_frames @ Behavior.Cameras[*]", "Behavior.Cameras", "FaceCamera/0",
                QcStatus.Failed, "dropped frames"),
            new ResultCellInput("s1", "RigQc.test_rig", null, "", QcStatus.Passed, null),
        ], results);
        Assert.Equal(CacheSql.ResultsFor(["s1"]), engine.Queries[^1]);
    }

    [Fact]
    public async Task ResultsDropsUnknownStatusesWithAWarning()
    {
        var logger = new ListLogger<CacheClient>();
        var (client, _, _) = Create(
            sql => sql.StartsWith("SELECT session_id, \"key\"", StringComparison.Ordinal)
                ?
                [
                    new() { ["session_id"] = "s1", ["key"] = "a", ["stream_path"] = null, ["instance"] = "", ["status"] = "exploded", ["message"] = null },
                    new() { ["session_id"] = "s1", ["key"] = "b", ["stream_path"] = null, ["instance"] = "", ["status"] = "warning", ["message"] = null },
                ]
                : [],
            logger: logger);

        var result = Assert.Single(await client.ResultsAsync(["s1"]));

        Assert.Equal("b", result.Key);
        var warning = Assert.Single(logger.Warnings);
        Assert.Contains("exploded", warning);
    }

    [Fact]
    public async Task MetricsMapsEngineRowsToPoints()
    {
        var (client, _, engine) = Create(sql => sql.StartsWith("SELECT session_id, instance, name", StringComparison.Ordinal)
            ?
            [
                new()
                {
                    ["session_id"] = "s1", ["instance"] = "", ["name"] = "rate_hz", ["value"] = 29.5,
                    ["unit"] = "Hz", ["min"] = 25L, ["max"] = 35.0,
                },
                new()
                {
                    ["session_id"] = "s2", ["instance"] = null, ["name"] = "ok", ["value"] = null,
                    ["unit"] = null, ["min"] = null, ["max"] = null,
                },
            ]
            : []);

        var points = await client.MetricsAsync("EventsQc.test_event_rate @ events", ["s1", "s2"]);

        Assert.Equal(
        [
            new MetricPoint("s1", "", "rate_hz", 29.5, "Hz", 25.0, 35.0),
            new MetricPoint("s2", "", "ok", null, null, null, null),
        ], points);
        Assert.Equal(CacheSql.MetricsFor("EventsQc.test_event_rate @ events", ["s1", "s2"]), engine.Queries[^1]);
    }

    [Fact]
    public async Task EngineErrorsReachTheCaller()
    {
        var http = new FakeHandler().Respond(ManifestUrl, ManifestText);
        var engine = new ThrowingEngine();
        var client = new CacheClient(new HttpClient(http), engine, new Uri(Root));

        var error = await Assert.ThrowsAsync<QueryEngineException>(() => client.SessionsAsync(AnyFilter));
        Assert.Contains("results/part-1.parquet", error.Message);
    }

    private sealed class ThrowingEngine : IQueryEngine
    {
        public Task<IReadOnlyList<Dictionary<string, object?>>> QueryAsync(string sql, CancellationToken ct) =>
            throw new QueryEngineException("HTTP Error: 404 (Not Found) https://data.example.org/qc/cache/results/part-1.parquet");
    }
}
