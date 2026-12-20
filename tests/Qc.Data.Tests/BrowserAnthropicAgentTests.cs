using System.Net;
using System.Text.Json.Nodes;
using Qc.Core.Agent;
using Qc.Data.Agent;
using Qc.Data.Cache;
using Qc.Data.Results;

namespace Qc.Data.Tests;

public class BrowserAnthropicAgentTests
{
    private const string Key = "sk-ant-api03-FAKE-test-key-1234567890";
    private const string Root = "https://data.example.org/qc/";

    private readonly FakeAnthropic api = new();
    private readonly FakeView view = new();

    private BrowserAnthropicAgent Create(string model = AgentOptions.Sonnet)
    {
        var data = new FakeHandler().Respond(Root + "cache/manifest.json",
            """{"format_version": 1, "tables": {"sessions": ["s.parquet"], "results": ["r.parquet"], "metrics": ["m.parquet"]}, "retired": []}""");
        var engine = new FakeEngine(sql => sql.StartsWith("SELECT * FROM (", StringComparison.Ordinal)
            ? [new Dictionary<string, object?> { ["n"] = 9L }]
            : []);
        var toolbox = new AgentToolbox(new CacheClient(new HttpClient(data), engine, new Uri(Root)), new ResultsClient(new HttpClient(data), new Uri(Root)), view);
        return new BrowserAnthropicAgent(toolbox, view, new AgentOptions { ApiKey = Key, Model = model }, api, () => new DateOnly(2026, 12, 19))
        {
            RetryDelay = _ => TimeSpan.Zero,
        };
    }

    private static AgentRunInput Input(params string[] turns) =>
        new("t", "r", turns.Select((t, i) => new ChatMessage(i % 2 == 0 ? "user" : "assistant", t)).ToList());

    private static async Task<List<AgUiEvent>> RunAsync(BrowserAnthropicAgent agent, AgentRunInput input, CancellationToken ct = default)
    {
        var events = new List<AgUiEvent>();
        await foreach (var e in agent.RunAsync(input, ct)) events.Add(e);
        return events;
    }

    [Fact]
    public void OffersSonnetAndHaikuOnly() =>
        Assert.Equal(["claude-sonnet-5-5", "claude-haiku-5-5"], AgentOptions.AllowedModels);

    [Theory]
    [InlineData("claude-haiku-5-5", "claude-haiku-5-5")]
    [InlineData("claude-sonnet-5-5", "claude-sonnet-5-5")]
    [InlineData("claude-opus-5-5", "claude-sonnet-5-5")]
    [InlineData("something-else", "claude-sonnet-5-5")]
    [InlineData(null, "claude-sonnet-5-5")]
    public void ASavedModelThatIsNoLongerAllowedFallsBackToSonnet(string? saved, string used) =>
        Assert.Equal(used, AgentOptions.AllowedOrDefault(saved));

    [Fact]
    public void OpusIsRefused() =>
        Assert.Throws<ArgumentException>(() => Create("claude-opus-5-5"));

    [Fact]
    public void TheKeyCanOnlyGoToAnthropic()
    {
        const string baseUrl = AgentOptions.BaseUrl; // a constant: no option can point the key elsewhere
        Assert.Equal("https://api.anthropic.com", baseUrl);
    }

    [Fact]
    public void RefusesOtherModelsAndAMissingKey()
    {
        Assert.Throws<ArgumentException>(() => Create("claude-fable-5-2"));
        Assert.Throws<ArgumentException>(() => new BrowserAnthropicAgent(null!, view, new AgentOptions { ApiKey = " " }, api));
    }

    [Fact]
    public async Task RunsAToolAndAnswers()
    {
        api.Reply(FakeAnthropic.Msg("tool_use", $"[{FakeAnthropic.Text("Counting.")}, {FakeAnthropic.ToolUse("t1", "query_cache", """{"sql": "SELECT count(*) AS n FROM sessions"}""")}]"))
           .Reply(FakeAnthropic.Msg("end_turn", $"[{FakeAnthropic.Text("There are **9** sessions.")}]", cacheRead: 300));

        var events = await RunAsync(Create(), Input("how many sessions?"));
        var transcript = new AgentTranscript();
        foreach (var e in events) transcript.Apply(e);

        Assert.True(transcript.Finished);
        Assert.Null(transcript.Error);
        Assert.Equal(["Counting.", "There are **9** sessions."], transcript.Messages.Select(m => m.Text));
        var call = Assert.Single(transcript.ToolCalls);
        Assert.Equal("query_cache", call.Name);
        Assert.False(call.IsError);
        Assert.Contains("\"n\":9", call.Result);
        Assert.Equal(2, transcript.Usage.Steps);
        Assert.Equal(300, transcript.Usage.CacheReadTokens);

        var (request, body) = api.Calls[0];
        Assert.Equal("https://api.anthropic.com/v1/messages", request.RequestUri!.AbsoluteUri);
        Assert.Equal(Key, request.Headers.GetValues("x-api-key").Single());
        Assert.Equal("true", request.Headers.GetValues("anthropic-dangerous-direct-browser-access").Single());
        Assert.Equal("claude-sonnet-5-5", (string)body["model"]!);
        Assert.Equal("low", (string)body["output_config"]!["effort"]!);
        Assert.Equal("auto", (string)body["tool_choice"]!["type"]!);
        Assert.Equal("ephemeral", (string)body["system"]![0]!["cache_control"]!["type"]!);
        Assert.Equal("ephemeral", (string)body["tools"]!.AsArray().Last()!["cache_control"]!["type"]!);
        Assert.All(body["tools"]!.AsArray(), t => Assert.True((bool)t!["strict"]!));
        var question = (string)body["messages"]![0]!["content"]!;
        Assert.Contains("Today's date: 2026-12-19", question);
        Assert.EndsWith("how many sessions?", question);

        var second = api.Calls[1].Body["messages"]!.AsArray();
        Assert.Equal(["user", "assistant", "user"], second.Select(m => (string)m!["role"]!));
        Assert.Equal("t1", (string)second[2]!["content"]![0]!["tool_use_id"]!);
        // the system prompt and tools are byte-identical between calls, so the cache applies
        Assert.Equal(body["system"]!.ToJsonString(), api.Calls[1].Body["system"]!.ToJsonString());
        Assert.Equal(body["tools"]!.ToJsonString(), api.Calls[1].Body["tools"]!.ToJsonString());
    }

    [Fact]
    public async Task AFailingToolIsAnErrorResultNotAFailedRun()
    {
        api.Reply(FakeAnthropic.Msg("tool_use", $"[{FakeAnthropic.ToolUse("t1", "query_cache", """{"sql": "DROP TABLE sessions"}""")}]"))
           .Reply(FakeAnthropic.Msg("end_turn", $"[{FakeAnthropic.Text("I cannot do that.")}]"));

        var transcript = new AgentTranscript();
        foreach (var e in await RunAsync(Create(), Input("drop it"))) transcript.Apply(e);

        Assert.Null(transcript.Error);
        Assert.True(Assert.Single(transcript.ToolCalls).IsError);
        var result = api.Calls[1].Body["messages"]!.AsArray().Last()!["content"]![0]!;
        Assert.True((bool)result["is_error"]!);
    }

    [Fact]
    public async Task ARejectedKeyIsExplainedWithoutTheKey()
    {
        api.Reply(FakeAnthropic.Error("authentication_error", $"invalid x-api-key {Key}"), HttpStatusCode.Unauthorized);
        var error = Assert.IsType<RunError>((await RunAsync(Create(), Input("hi"))).Last());
        Assert.Equal("invalid_api_key", error.Code);
        Assert.DoesNotContain(Key, error.Message);
    }

    [Fact]
    public async Task OtherApiErrorsNeverEchoTheKey()
    {
        api.Reply(FakeAnthropic.Error("invalid_request_error", $"bad thing near {Key}"), HttpStatusCode.BadRequest);
        var error = Assert.IsType<RunError>((await RunAsync(Create(), Input("hi"))).Last());
        Assert.DoesNotContain(Key, error.Message);
        Assert.Contains("[key]", error.Message);
    }

    [Fact]
    public async Task StopsAtTheStepLimit()
    {
        var agent = new BrowserAnthropicAgent(
            new AgentToolbox(new CacheClient(new HttpClient(new FakeHandler()), new FakeEngine(), new Uri(Root)), new ResultsClient(new HttpClient(new FakeHandler()), new Uri(Root)), view),
            view, new AgentOptions { ApiKey = Key, MaxSteps = 2 }, api);
        for (var i = 0; i < 2; i++) api.Reply(FakeAnthropic.Msg("tool_use", $"[{FakeAnthropic.ToolUse($"t{i}", "query_cache", """{"sql": "SELECT 1"}""")}]"));

        var error = Assert.IsType<RunError>((await RunAsync(agent, Input("loop"))).Last());
        Assert.Equal("step_limit", error.Code);
    }

    [Fact]
    public async Task CancellingEndsTheRunAsStopped()
    {
        using var cts = new CancellationTokenSource();
        api.BeforeReply = async ct =>
        {
            await cts.CancelAsync();
            ct.ThrowIfCancellationRequested();
        };
        api.Reply(FakeAnthropic.Msg("end_turn", $"[{FakeAnthropic.Text("never")}]"));
        var last = (await RunAsync(Create(), Input("slow"), cts.Token)).Last();
        Assert.Equal("stopped", Assert.IsType<RunFinished>(last).Result);
    }

    [Fact]
    public async Task ShowsARefusal()
    {
        api.Reply(FakeAnthropic.Msg("refusal", "[]"));
        var transcript = new AgentTranscript();
        foreach (var e in await RunAsync(Create(), Input("x"))) transcript.Apply(e);
        Assert.Contains("declined", Assert.Single(transcript.Messages).Text);
    }
}
