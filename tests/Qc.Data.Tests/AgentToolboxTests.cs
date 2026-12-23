using System.Net;
using System.Text.Json.Nodes;
using Qc.Core.View;
using Qc.Data.Agent;
using Qc.Data.Cache;
using Qc.Data.Results;

namespace Qc.Data.Tests;

public class AgentToolboxTests
{
    private const string Root = "https://data.example.org/qc/";

    private const string ManifestText = """
        {"format_version": 1, "tables": {"sessions": ["sessions/a.parquet"], "results": ["results/a.parquet"], "metrics": ["metrics/a.parquet"]}, "retired": []}
        """;

    private const string ResultsText = """
        {
          "format_version": 1,
          "created": "2026-01-05T12:00:00Z",
          "summary": {"passed": 1, "error": 1},
          "results": [
            {"key": "A.test_a @ events", "suite": "x.A", "test": "test_a", "status": "passed"},
            {"key": "A.test_b @ events", "suite": "x.A", "test": "test_b", "status": "error",
             "error": {"type": "ValueError", "message": "bad", "traceback": "Traceback (most recent call last): ..."}}
          ]
        }
        """;

    private readonly FakeHandler http = new();
    private readonly FakeView view = new();
    private int rowsToReturn = 3;
    private string? engineError;
    private readonly List<string> wrapped = [];
    private readonly Dictionary<string, string?> locations = new() { ["rig-a_1"] = "rig-a_1" };

    private IReadOnlyList<Dictionary<string, object?>> Answer(string sql)
    {
        if (sql.StartsWith("SELECT * FROM (", StringComparison.Ordinal))
        {
            wrapped.Add(sql);
            if (engineError is not null) throw new QueryEngineException(engineError);
            return Enumerable.Range(0, rowsToReturn)
                .Select(i => new Dictionary<string, object?> { ["session_id"] = $"s{i}", ["n"] = (long)i, ["v"] = i == 0 ? double.NaN : 0.5 })
                .ToList();
        }
        if (sql.StartsWith("SELECT location FROM sessions", StringComparison.Ordinal))
        {
            return locations.Where(l => sql.Contains($"asset_name = '{l.Key}'", StringComparison.Ordinal))
                .Select(l => new Dictionary<string, object?> { ["location"] = l.Value })
                .ToList();
        }
        if (sql.Contains("'rig' AS facet", StringComparison.Ordinal))
        {
            return
            [
                new() { ["facet"] = "rig", ["value"] = "rig-a" },
                new() { ["facet"] = "subject", ["value"] = "100001" },
                new() { ["facet"] = "contract", ["value"] = "0.4.0" },
            ];
        }
        return [];
    }

    private AgentToolbox Create(bool manifest = true, IPythonSandbox? sandbox = null, AgentOutputs? outputs = null)
    {
        if (manifest) http.Respond(Root + "cache/manifest.json", ManifestText);
        http.Respond(Root + "rig-a_1/results.json", ResultsText);
        var client = new HttpClient(http);
        var cache = new CacheClient(client, new FakeEngine(Answer), new Uri(Root));
        var results = new ResultsClient(client, new Uri(Root));
        return new AgentToolbox(cache, results, view, sandbox, outputs);
    }

    private static JsonObject Args(string json) => (JsonObject)JsonNode.Parse(json)!;

    private static async Task<string> FailsAsync(AgentToolbox toolbox, string tool, string args) =>
        (await Assert.ThrowsAsync<AgentToolException>(() => toolbox.ExecuteAsync(tool, Args(args), default))).Message;

    // ---- definitions ---------------------------------------------------------------------------------------------

    [Fact]
    public void OffersTheFiveToolsWithStrictSchemas()
    {
        Assert.Equal(["query_cache", "get_session_results", "show_view", "show_insight"], Create().Tools.Select(t => t.Name));
        var tools = Create(sandbox: new FakeSandbox()).Tools;
        Assert.Equal(["query_cache", "get_session_results", "show_view", "show_insight", "run_python"], tools.Select(t => t.Name));

        foreach (var tool in tools)
        {
            AssertStrict(tool.InputSchema);
        }
        Assert.Equal(["sql"], Required(tools[0].InputSchema));
        Assert.Equal(["view", "filters", "sessions"], Required(tools[3].InputSchema));
        Assert.Equal(["code", "inputs"], Required(tools[4].InputSchema));
        Assert.Equal(["filters"], Required(tools[2].InputSchema));
    }

    [Fact]
    public void LeavesOutPythonWhenTheSandboxIsMissing() =>
        Assert.DoesNotContain("run_python", Create(sandbox: new FakeSandbox(available: false)).Tools.Select(t => t.Name));

    private static string[] Required(JsonObject schema) => schema["required"]!.AsArray().Select(x => (string)x!).ToArray();

    private static void AssertStrict(JsonObject schema)
    {
        if ((string?)schema["type"] == "object")
        {
            Assert.False((bool)schema["additionalProperties"]!);
            var properties = schema["properties"]!.AsObject();
            Assert.Equal(properties.Select(p => p.Key).Order(), Required(schema).Order());
            foreach (var (_, property) in properties) AssertStrict(property!.AsObject());
        }
    }

    // ---- query_cache ---------------------------------------------------------------------------------------------

    [Theory]
    [InlineData("DROP TABLE x")]
    [InlineData("SELECT 1; SELECT 2")]
    [InlineData("SELECT * FROM read_parquet('https://elsewhere/x.parquet')")]
    public async Task QueryCacheRejectsAnythingButOneReadOnlySelect(string sql)
    {
        var toolbox = Create();
        var message = await FailsAsync(toolbox, "query_cache", new JsonObject { ["sql"] = sql }.ToJsonString());
        Assert.StartsWith("That query is not allowed", message);
        Assert.Empty(wrapped);
    }

    [Fact]
    public async Task QueryCacheReturnsAtMost200RowsAndSaysWhenItCut()
    {
        rowsToReturn = 201;
        var result = (JsonObject)await Create().ExecuteAsync("query_cache", Args("""{"sql": "SELECT * FROM sessions -- all"}"""), default);

        Assert.Equal("SELECT * FROM (\nSELECT * FROM sessions\n) LIMIT 201", Assert.Single(wrapped));
        Assert.Equal(200, result["rows"]!.AsArray().Count);
        Assert.Equal(200, (int)result["returned"]!);
        Assert.True((bool)result["truncated"]!);
        Assert.Contains("200", (string)result["note"]!);
    }

    [Fact]
    public async Task QueryCacheReturnsTheRowsAndSavesThemForPython()
    {
        var outputs = new AgentOutputs();
        var result = (JsonObject)await Create(outputs: outputs).ExecuteAsync("query_cache", Args("""{"sql": "SELECT 1"}"""), default);

        Assert.False((bool)result["truncated"]!);
        Assert.Equal(["session_id", "n", "v"], result["columns"]!.AsArray().Select(c => (string)c!));
        var rows = result["rows"]!.AsArray();
        Assert.Equal(3, rows.Count);
        Assert.Equal("s1", (string)rows[1]!["session_id"]!);
        Assert.Equal(1L, (long)rows[1]!["n"]!);
        Assert.Equal("NaN", (string)rows[0]!["v"]!);
        Assert.Equal("r1", (string)result["saved_as"]!);
        Assert.True(JsonNode.DeepEquals(rows, outputs.Get("r1")));
    }

    [Fact]
    public async Task QueryCacheSaysWhenThereIsNoCache()
    {
        var message = await FailsAsync(Create(manifest: false), "query_cache", """{"sql": "SELECT 1"}""");
        Assert.Contains("no QC cache", message);
    }

    [Fact]
    public async Task QueryCacheReportsTheEngineError()
    {
        engineError = "Binder Error: column \"nope\" not found";
        var message = await FailsAsync(Create(), "query_cache", """{"sql": "SELECT nope FROM sessions"}""");
        Assert.Contains("column \"nope\" not found", message);
    }

    // ---- get_session_results -------------------------------------------------------------------------------------

    [Fact]
    public async Task SessionResultsLeaveOutTracebacksUnlessAsked()
    {
        var toolbox = Create();
        var trimmed = await toolbox.ExecuteAsync("get_session_results", Args("""{"asset_name": "rig-a_1", "include_tracebacks": false}"""), default);
        var error = trimmed["results"]![1]!["error"]!.AsObject();
        Assert.Equal("bad", (string)error["message"]!);
        Assert.False(error.ContainsKey("traceback"));
        Assert.Equal("r1", (string)trimmed["saved_as"]!);

        var full = await toolbox.ExecuteAsync("get_session_results", Args("""{"asset_name": "rig-a_1", "include_tracebacks": true}"""), default);
        Assert.StartsWith("Traceback", (string)full["results"]![1]!["error"]!["traceback"]!);
        Assert.Equal("r2", (string)full["saved_as"]!);
    }

    [Fact]
    public async Task SessionResultsReadTheFolderAtTheCachedLocation()
    {
        locations["rig-a_2"] = "rig-a_2/contraqctor_qc";
        http.Respond(Root + "rig-a_2/contraqctor_qc/results.json", ResultsText);

        var file = await Create().ExecuteAsync("get_session_results", Args("""{"asset_name": "rig-a_2", "include_tracebacks": false}"""), default);

        Assert.Equal(2, file["results"]!.AsArray().Count);
        Assert.Contains(http.Requests, r => r.AbsoluteUri == Root + "rig-a_2/contraqctor_qc/results.json");
    }

    [Fact]
    public async Task SessionResultsFallBackToTheAssetFolderWithoutALocation()
    {
        locations["rig-a_3"] = null;
        http.Respond(Root + "rig-a_3/results.json", ResultsText);

        var file = await Create().ExecuteAsync("get_session_results", Args("""{"asset_name": "rig-a_3", "include_tracebacks": false}"""), default);

        Assert.Equal(2, file["results"]!.AsArray().Count);
    }

    [Theory]
    [InlineData("")]
    [InlineData(".")]
    [InlineData("..")]
    [InlineData("../secret")]
    [InlineData("a/b")]
    [InlineData("a\\b")]
    public async Task SessionResultsRejectANameThatIsNotOneFolder(string name)
    {
        var message = await FailsAsync(Create(), "get_session_results", new JsonObject { ["asset_name"] = name, ["include_tracebacks"] = false }.ToJsonString());
        Assert.True(message.Contains("not an asset name", StringComparison.Ordinal) || message.Contains("non-empty", StringComparison.Ordinal), message);
        Assert.DoesNotContain(http.Requests, r => r.AbsolutePath.EndsWith("results.json", StringComparison.Ordinal));
    }

    [Fact]
    public async Task SessionResultsSayWhenTheFileIsMissing()
    {
        var message = await FailsAsync(Create(), "get_session_results", """{"asset_name": "nope", "include_tracebacks": false}""");
        Assert.Contains("404", message);
    }

    // ---- show_view -----------------------------------------------------------------------------------------------

    [Fact]
    public async Task ShowViewSetsTheMatrixFilters()
    {
        view.Current = MatrixQuery.Default with { Page = 3, Expanded = ["k"] };
        var result = await Create().ExecuteAsync("show_view", Args("""
            {"filters": {"from": "2026-01-01", "to": "", "rigs": ["rig-a"], "subjects": [], "contract": "0.4.0", "only_failing": true}}
            """), default);

        var shown = Assert.Single(view.Shown);
        Assert.Equal(new DateOnly(2026, 1, 1), shown.From);
        Assert.Null(shown.To);
        Assert.Equal(["rig-a"], shown.Rigs);
        Assert.Empty(shown.Subjects);
        Assert.Equal("0.4.0", shown.Contract);
        Assert.True(shown.OnlyFailing);
        Assert.Equal(0, shown.Page);
        Assert.Equal(["k"], shown.Expanded);
        Assert.True((bool)result["ok"]!);
        Assert.Null(result["warnings"]);
    }

    [Fact]
    public async Task ShowViewWarnsAboutValuesTheCacheDoesNotHave()
    {
        var result = await Create().ExecuteAsync("show_view", Args("""
            {"filters": {"from": "", "to": "", "rigs": ["rig-z"], "subjects": ["999"], "contract": "", "only_failing": false}}
            """), default);
        var warnings = string.Join(" ", result["warnings"]!.AsArray().Select(w => (string)w!));
        Assert.Contains("rig-z", warnings);
        Assert.Contains("999", warnings);
        Assert.Single(view.Shown);
    }

    [Fact]
    public async Task ShowViewSetsExperimentersSessionsAndAPreset()
    {
        view.Current = MatrixQuery.Default with { From = new DateOnly(2026, 1, 1) };
        var result = await Create().ExecuteAsync("show_view", Args("""
            {"filters": {"range": "7d", "from": "2026-01-01", "to": "", "rigs": [], "subjects": [], "experimenters": ["Ada Example"],
             "sessions": ["rig-a_1"], "contract": "", "only_failing": false}}
            """), default);

        var shown = Assert.Single(view.Shown);
        Assert.Equal(DateRange.LastWeek, shown.Range);
        Assert.Null(shown.From);
        Assert.Equal(["Ada Example"], shown.Experimenters);
        Assert.Equal(["rig-a_1"], shown.Sessions);
        // the last week is the default range, so the address leaves it out
        Assert.Equal("?experimenter=Ada%20Example&session=rig-a_1", (string)result["view"]!);
    }

    [Fact]
    public async Task ShowViewRejectsAnUnknownPreset()
    {
        var message = await FailsAsync(Create(), "show_view", """
            {"filters": {"range": "2w", "from": "", "to": "", "rigs": [], "subjects": [], "experimenters": [], "sessions": [], "contract": "", "only_failing": false}}
            """);
        Assert.Contains("today, 3d, 7d, 30d", message);
    }

    // ---- show_insight --------------------------------------------------------------------------------------------

    [Fact]
    public async Task ShowInsightOpensAViewWithTheFilters()
    {
        view.Current = MatrixQuery.Default with { Page = 2, Expanded = ["k"] };
        var result = await Create().ExecuteAsync("show_insight", Args("""
            {"view": "rigs", "filters": {"range": "30d", "from": "", "to": "", "rigs": ["rig-a"], "subjects": [], "experimenters": [], "sessions": [],
             "contract": "", "only_failing": true}, "sessions": []}
            """), default);

        Assert.Empty(view.Shown);
        var (path, query, parameters) = Assert.Single(view.Opened);
        Assert.Equal("insights/rigs", path);
        Assert.Equal(DateRange.LastMonth, query.Range);
        Assert.Equal(["rig-a"], query.Rigs);
        Assert.False(query.OnlyFailing);
        Assert.Equal(0, query.Page);
        Assert.Empty(query.Expanded);
        Assert.Empty(parameters);
        Assert.Equal("insights/rigs?range=30d&rig=rig-a", (string)result["view"]!);
    }

    [Theory]
    [InlineData("cofail", "insights/cofail")]
    [InlineData("subjects", "insights/subjects")]
    [InlineData("versions", "insights/versions")]
    public async Task ShowInsightOpensEachView(string name, string path)
    {
        await Create().ExecuteAsync("show_insight", Args($$"""
            {"view": "{{name}}", "filters": {"from": "", "to": "", "rigs": [], "subjects": [], "contract": "", "only_failing": false}, "sessions": []}
            """), default);
        Assert.Equal(path, Assert.Single(view.Opened).Path);
    }

    [Fact]
    public async Task ShowInsightComparesSessionsWithTheFirstAsTheReference()
    {
        var result = await Create().ExecuteAsync("show_insight", Args("""
            {"view": "compare", "filters": {"from": "", "to": "", "rigs": ["rig-a"], "subjects": [], "contract": "", "only_failing": false}, "sessions": ["s1", "s2", "s3"]}
            """), default);
        var (path, query, parameters) = Assert.Single(view.Opened);
        Assert.Equal("compare", path);
        Assert.Equal(MatrixQuery.Default, query);
        Assert.Equal([new("ref", "s1"), new("s", "s2"), new KeyValuePair<string, string>("s", "s3")], parameters);
        Assert.Equal("compare?ref=s1&s=s2&s=s3", (string)result["view"]!);
        // the fake cache knows no sessions
        Assert.Contains("s1", string.Join(" ", result["warnings"]!.AsArray().Select(w => (string)w!)));
    }

    [Fact]
    public async Task ShowInsightStillReadsACompareGivenAsAAndB()
    {
        var result = await Create().ExecuteAsync("show_insight", Args("""
            {"view": "compare", "filters": {"from": "", "to": "", "rigs": [], "subjects": [], "contract": "", "only_failing": false}, "a": "s1", "b": "s2"}
            """), default);
        Assert.Equal("compare?ref=s1&s=s2", (string)result["view"]!);
    }

    [Fact]
    public async Task ShowInsightRejectsAnUnknownViewAndACompareWithoutTwoSessions()
    {
        const string filters = """{"from": "", "to": "", "rigs": [], "subjects": [], "contract": "", "only_failing": false}""";
        Assert.Contains("rigs, cofail, subjects, versions, compare",
            await FailsAsync(Create(), "show_insight", $$"""{"view": "heatmap", "filters": {{filters}}, "sessions": []}"""));
        Assert.Contains("2 to 8 different session_id values",
            await FailsAsync(Create(), "show_insight", $$"""{"view": "compare", "filters": {{filters}}, "sessions": ["s1", "s1"]}"""));
        var nine = string.Join(", ", Enumerable.Range(1, 9).Select(i => $"\"s{i}\""));
        Assert.Contains("(it got 9)",
            await FailsAsync(Create(), "show_insight", $$"""{"view": "compare", "filters": {{filters}}, "sessions": [{{nine}}]}"""));
        Assert.Empty(view.Opened);
    }

    [Fact]
    public void ShowInsightHasAStrictSchema()
    {
        var schema = Create().Tools.Single(t => t.Name == "show_insight").InputSchema;
        Assert.Equal(["view", "filters", "sessions"], schema["required"]!.AsArray().Select(n => (string)n!));
        Assert.False((bool)schema["additionalProperties"]!);
        Assert.Equal("only_failing", schema["properties"]!["filters"]!["properties"]!.AsObject().Last().Key);
    }

    [Fact]
    public void ShowViewOffersTheNewFilters()
    {
        var filters = Create().Tools.Single(t => t.Name == "show_view").InputSchema["properties"]!["filters"]!["properties"]!.AsObject();
        Assert.Equal(["range", "from", "to", "rigs", "subjects", "experimenters", "sessions", "contract", "only_failing"], filters.Select(p => p.Key));
    }

    [Fact]
    public async Task ShowViewRejectsABadDate()
    {
        var message = await FailsAsync(Create(), "show_view", """
            {"filters": {"from": "Jan 5", "to": "", "rigs": [], "subjects": [], "contract": "", "only_failing": false}}
            """);
        Assert.Contains("YYYY-MM-DD", message);
        Assert.Empty(view.Shown);
    }

    // ---- run_python ----------------------------------------------------------------------------------------------

    [Fact]
    public async Task RunPythonGetsEarlierOutputsAsNamedInputs()
    {
        var sandbox = new FakeSandbox();
        var toolbox = Create(sandbox: sandbox);
        await toolbox.ExecuteAsync("query_cache", Args("""{"sql": "SELECT 1"}"""), default);

        var result = await toolbox.ExecuteAsync("run_python", Args("""{"code": "len(r1)", "inputs": ["r1"]}"""), default);

        Assert.Equal("len(r1)", sandbox.LastCode);
        Assert.Equal(["r1"], sandbox.LastInputs!.Keys);
        Assert.Equal(3, sandbox.LastInputs["r1"]!.AsArray().Count);
        Assert.True((bool)result["ok"]!);
        Assert.Equal(42, (int)result["value"]!);
        Assert.Equal("printed\n", (string)result["stdout"]!);
        Assert.Equal("r2", (string)result["saved_as"]!);
    }

    [Fact]
    public async Task RunPythonNamesTheOutputsItCanUse()
    {
        var message = await FailsAsync(Create(sandbox: new FakeSandbox()), "run_python", """{"code": "1", "inputs": ["r9"]}""");
        Assert.Contains("r9", message);
    }

    [Fact]
    public async Task RunPythonReportsAPythonErrorAsAResult()
    {
        var sandbox = new FakeSandbox { Result = new PythonResult(false, null, "", "ZeroDivisionError: division by zero") };
        var result = await Create(sandbox: sandbox).ExecuteAsync("run_python", Args("""{"code": "1/0", "inputs": []}"""), default);
        Assert.False((bool)result["ok"]!);
        Assert.Contains("ZeroDivisionError", (string)result["error"]!);
        Assert.Null(result["saved_as"]);
    }

    [Fact]
    public async Task RunPythonIsUnknownWithoutTheSandbox() =>
        Assert.Contains("Unknown tool", await FailsAsync(Create(), "run_python", """{"code": "1", "inputs": []}"""));

    // ---- formatting ----------------------------------------------------------------------------------------------

    [Fact]
    public void LongResultsAreCutWithANote()
    {
        var text = AgentToolbox.ToResultText(new JsonObject { ["x"] = new string('a', 50) }, maxChars: 20);
        Assert.StartsWith("{\"x\":\"aaaa", text);
        Assert.Contains("[cut:", text);
    }

    [Fact]
    public async Task ArgumentsOfTheWrongTypeAreExplained() =>
        Assert.Contains("`sql`", await FailsAsync(Create(), "query_cache", """{"sql": 5}"""));
}
