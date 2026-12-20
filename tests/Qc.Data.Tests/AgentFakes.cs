using System.Net;
using System.Text.Json.Nodes;
using Qc.Core.View;
using Qc.Data.Agent;

namespace Qc.Data.Tests;

/// <summary>The matrix view the agent sees and sets.</summary>
internal sealed class FakeView : IAgentView
{
    public MatrixQuery Current { get; set; } = MatrixQuery.Default;

    public List<MatrixQuery> Shown { get; } = [];

    public void Show(MatrixQuery query)
    {
        Shown.Add(query);
        Current = query;
    }

    public List<(string Path, MatrixQuery Query, IReadOnlyList<KeyValuePair<string, string>> Parameters)> Opened { get; } = [];

    public void Open(string path, MatrixQuery query, IReadOnlyList<KeyValuePair<string, string>> parameters) =>
        Opened.Add((path, query, parameters));
}

/// <summary>A Python sandbox that records what it was given and returns a canned value.</summary>
internal sealed class FakeSandbox(bool available = true) : IPythonSandbox
{
    public bool Available => available;

    public string? LastCode { get; private set; }

    public IReadOnlyDictionary<string, JsonNode?>? LastInputs { get; private set; }

    public PythonResult Result { get; set; } = new(true, JsonValue.Create(42), "printed\n", null);

    public Task<PythonResult> RunAsync(string code, IReadOnlyDictionary<string, JsonNode?> inputs, CancellationToken ct)
    {
        LastCode = code;
        LastInputs = inputs;
        return Task.FromResult(Result);
    }
}

/// <summary>Stands in for api.anthropic.com: replies with canned Messages API responses and records what was sent.</summary>
internal sealed class FakeAnthropic : HttpMessageHandler
{
    private readonly Queue<(HttpStatusCode Status, string Body)> responses = new();

    public List<(HttpRequestMessage Request, JsonObject Body)> Calls { get; } = [];

    public Func<CancellationToken, Task>? BeforeReply { get; set; }

    public FakeAnthropic Reply(string body, HttpStatusCode status = HttpStatusCode.OK)
    {
        responses.Enqueue((status, body));
        return this;
    }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
    {
        var body = (JsonObject)JsonNode.Parse(await request.Content!.ReadAsStringAsync(ct))!;
        Calls.Add((request, body));
        if (BeforeReply is not null) await BeforeReply(ct);
        var (status, text) = responses.Count > 0 ? responses.Dequeue() : throw new InvalidOperationException("no canned reply left");
        return new HttpResponseMessage(status) { Content = new StringContent(text, System.Text.Encoding.UTF8, "application/json") };
    }

    public static string Msg(string stopReason, string contentJson, int input = 100, int output = 20, int cacheRead = 0) =>
        new JsonObject
        {
            ["id"] = "msg_x",
            ["type"] = "message",
            ["role"] = "assistant",
            ["model"] = "claude-sonnet-5-5",
            ["content"] = JsonNode.Parse(contentJson),
            ["stop_reason"] = stopReason,
            ["usage"] = new JsonObject { ["input_tokens"] = input, ["output_tokens"] = output, ["cache_read_input_tokens"] = cacheRead },
        }.ToJsonString();

    public static string Text(string text) => new JsonObject { ["type"] = "text", ["text"] = text }.ToJsonString();

    public static string ToolUse(string id, string name, string inputJson) =>
        new JsonObject { ["type"] = "tool_use", ["id"] = id, ["name"] = name, ["input"] = JsonNode.Parse(inputJson) }.ToJsonString();

    public static string Error(string type, string message) =>
        new JsonObject { ["type"] = "error", ["error"] = new JsonObject { ["type"] = type, ["message"] = message } }.ToJsonString();
}
