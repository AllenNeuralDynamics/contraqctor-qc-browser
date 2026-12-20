using System.Text.Json.Nodes;

namespace Qc.Core.Agent;

// The AG-UI protocol (https://docs.ag-ui.com), as catalog-browser uses it: an agent run is a stream of typed events,
// and the chat panel is built only from these. The QC browser has no remote agent, so the wire format and the shared
// state events are left out.

public abstract record AgUiEvent;

public sealed record RunStarted(string ThreadId, string RunId) : AgUiEvent;

public sealed record RunFinished(string ThreadId, string RunId, string? Result = null) : AgUiEvent;

public sealed record RunError(string Message, string? Code = null) : AgUiEvent;

public sealed record TextMessageStart(string MessageId, string Role) : AgUiEvent;

public sealed record TextMessageContent(string MessageId, string Delta) : AgUiEvent;

public sealed record TextMessageEnd(string MessageId) : AgUiEvent;

public sealed record ToolCallStart(string ToolCallId, string ToolCallName, string? ParentMessageId = null) : AgUiEvent;

public sealed record ToolCallArgs(string ToolCallId, string Delta) : AgUiEvent;

public sealed record ToolCallEnd(string ToolCallId) : AgUiEvent;

/// <param name="IsError">The tool failed; <paramref name="Content"/> says why (the model is told, the run goes on).</param>
public sealed record ToolCallResult(string MessageId, string ToolCallId, string Content, bool IsError = false) : AgUiEvent;

public sealed record CustomEvent(string Name, JsonNode? Value) : AgUiEvent;

public sealed record ChatMessage(string Role, string Content);

/// <summary>What starts a run: the conversation so far, ending with the user's question.</summary>
public sealed record AgentRunInput(string ThreadId, string RunId, IReadOnlyList<ChatMessage> Messages);

public interface IAgentSource
{
    /// <summary>Runs the agent and streams its events. Cancelling stops the run (and ends the stream).</summary>
    IAsyncEnumerable<AgUiEvent> RunAsync(AgentRunInput input, CancellationToken cancellationToken = default);
}

public sealed record AgentUsage(long InputTokens, long OutputTokens, long CacheReadTokens, int Steps)
{
    public static readonly AgentUsage None = new(0, 0, 0, 0);
}

public sealed class AgentMessage(string id, string role)
{
    public string Id { get; } = id;

    public string Role { get; } = role;

    public string Text { get; set; } = "";
}

public sealed class AgentToolCall(string id, string name)
{
    public string Id { get; } = id;

    public string Name { get; } = name;

    public string Arguments { get; set; } = "";

    public string? Result { get; set; }

    public bool IsError { get; set; }

    /// <summary>True once the result has arrived.</summary>
    public bool Done { get; set; }
}

/// <summary>Builds what the chat panel shows from a stream of AG-UI events.</summary>
public sealed class AgentTranscript
{
    private readonly Dictionary<string, AgentMessage> byMessageId = [];
    private readonly Dictionary<string, AgentToolCall> byCallId = [];

    public List<AgentMessage> Messages { get; } = [];

    /// <summary>Messages and tool calls in the order they began, for showing the run as a conversation.</summary>
    public List<object> Timeline { get; } = [];

    public List<AgentToolCall> ToolCalls { get; } = [];

    public bool Finished { get; private set; }

    public string? Error { get; private set; }

    public string? ErrorCode { get; private set; }

    public AgentUsage Usage { get; private set; } = AgentUsage.None;

    public void Apply(AgUiEvent e)
    {
        switch (e)
        {
            case TextMessageStart v:
                var message = new AgentMessage(v.MessageId, v.Role);
                byMessageId[v.MessageId] = message;
                Messages.Add(message);
                Timeline.Add(message);
                break;
            case TextMessageContent v when byMessageId.TryGetValue(v.MessageId, out var m):
                m.Text += v.Delta;
                break;
            case ToolCallStart v:
                var call = new AgentToolCall(v.ToolCallId, v.ToolCallName);
                byCallId[v.ToolCallId] = call;
                ToolCalls.Add(call);
                Timeline.Add(call);
                break;
            case ToolCallArgs v when byCallId.TryGetValue(v.ToolCallId, out var c):
                c.Arguments += v.Delta;
                break;
            case ToolCallResult v when byCallId.TryGetValue(v.ToolCallId, out var c):
                c.Result = v.Content;
                c.IsError = v.IsError;
                c.Done = true;
                break;
            case CustomEvent { Name: "usage", Value: JsonObject u }:
                Usage = new AgentUsage(Long(u, "inputTokens"), Long(u, "outputTokens"), Long(u, "cacheReadTokens"), (int)Long(u, "steps"));
                break;
            case RunError v:
                Error = v.Message;
                ErrorCode = v.Code;
                Finished = true;
                break;
            case RunFinished:
                Finished = true;
                break;
        }
    }

    /// <summary>A number from JSON that was either parsed (a JsonElement) or built in code (an int, long or double).</summary>
    private static long Long(JsonObject o, string key)
    {
        if (o[key] is not JsonValue v) return 0;
        if (v.TryGetValue<long>(out var l)) return l;
        if (v.TryGetValue<int>(out var i)) return i;
        if (v.TryGetValue<double>(out var d)) return (long)d;
        return 0;
    }
}
