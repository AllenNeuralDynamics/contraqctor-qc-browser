using System.Runtime.CompilerServices;
using System.Text.Json.Nodes;
using Qc.Core.Agent;

namespace Qc.Data.Agent;

public sealed class AgentOptions
{
    public const string Sonnet = "claude-sonnet-5-5";
    public const string Haiku = "claude-haiku-5-5";

    /// <summary>The only models the agent may use.</summary>
    public static readonly IReadOnlyList<string> AllowedModels = [Sonnet, Haiku];

    /// <summary>
    /// The model to use for a saved setting: the setting when it is allowed, else Sonnet (for example a model saved by
    /// an earlier version that is no longer offered).
    /// </summary>
    public static string AllowedOrDefault(string? model) => model is not null && AllowedModels.Contains(model) ? model : Sonnet;

    public string ApiKey { get; init; } = "";

    public string Model { get; init; } = Sonnet;

    /// <summary>Where the key and the conversation go: fixed, so no setting can send the key anywhere else.</summary>
    public const string BaseUrl = "https://api.anthropic.com";

    /// <summary>The most model calls one run may make (each tool round is one).</summary>
    public int MaxSteps { get; init; } = 15;

    public int MaxTokens { get; init; } = 4096;

    public int MaxRetries { get; init; } = 2;
}

/// <summary>
/// An AG-UI agent that talks to the Anthropic Messages API straight from the browser with the user's own key (adapted
/// from catalog-browser). The key is sent only to <see cref="AgentOptions.BaseUrl"/>, never logged, and never part of
/// an event. Every run uses effort "low", strict tools, prompt caching on the tool list and the system prompt, and
/// automatic tool choice.
/// </summary>
public sealed class BrowserAnthropicAgent : IAgentSource
{
    private readonly AgentToolbox toolbox;
    private readonly IAgentView view;
    private readonly AgentOptions options;
    private readonly AnthropicMessagesClient client;
    private readonly Func<DateOnly> today;

    /// <param name="handler">How requests are sent; tests pass a fake, the browser uses its fetch handler.</param>
    /// <param name="today">Today's date in the user's zone, told to the model with each question.</param>
    public BrowserAnthropicAgent(
        AgentToolbox toolbox, IAgentView view, AgentOptions options, HttpMessageHandler? handler = null, Func<DateOnly>? today = null)
    {
        if (string.IsNullOrWhiteSpace(options.ApiKey)) throw new ArgumentException("An Anthropic API key is required.", nameof(options));
        if (!AgentOptions.AllowedModels.Contains(options.Model))
            throw new ArgumentException($"The agent can only use {string.Join(", ", AgentOptions.AllowedModels)}, not '{options.Model}'.", nameof(options));

        this.toolbox = toolbox;
        this.view = view;
        this.options = options;
        this.today = today ?? (() => DateOnly.FromDateTime(DateTime.Now));
        client = new AnthropicMessagesClient(handler ?? new HttpClientHandler(), options.ApiKey, AgentOptions.BaseUrl, options.MaxRetries);
    }

    /// <summary>How long to wait before a retry; tests make it instant.</summary>
    public Func<TimeSpan, TimeSpan> RetryDelay
    {
        get => client.RetryDelay;
        init => client.RetryDelay = value;
    }

    public async IAsyncEnumerable<AgUiEvent> RunAsync(AgentRunInput input, [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        yield return new RunStarted(input.ThreadId, input.RunId);

        var tools = BuildTools();
        var system = new JsonArray
        {
            new JsonObject
            {
                ["type"] = "text",
                ["text"] = AgentPrompt.System(),
                ["cache_control"] = new JsonObject { ["type"] = "ephemeral" },
            },
        };
        var messages = BuildMessages(input);
        var usage = AgentUsage.None;

        for (var step = 1; step <= options.MaxSteps; step++)
        {
            if (cancellationToken.IsCancellationRequested)
            {
                yield return new RunFinished(input.ThreadId, input.RunId, "stopped");
                yield break;
            }

            var (response, failure) = await CallAsync(system, tools, messages, cancellationToken);
            if (failure is not null)
            {
                yield return failure is { Code: "stopped" } ? new RunFinished(input.ThreadId, input.RunId, "stopped") : failure;
                yield break;
            }

            usage = usage with
            {
                InputTokens = usage.InputTokens + response!.InputTokens,
                OutputTokens = usage.OutputTokens + response.OutputTokens,
                CacheReadTokens = usage.CacheReadTokens + response.CacheReadTokens,
                Steps = step,
            };
            yield return UsageEvent(usage);

            var assistantContent = new JsonArray();
            var toolUses = new List<(string Id, string Name, JsonObject Input)>();
            foreach (var block in response.Content.OfType<JsonObject>())
            {
                switch ((string?)block["type"])
                {
                    case "text":
                        var text = (string?)block["text"] ?? "";
                        assistantContent.Add(new JsonObject { ["type"] = "text", ["text"] = text });
                        if (text.Length == 0) break;
                        var messageId = $"{input.RunId}-m{step}-{assistantContent.Count}";
                        yield return new TextMessageStart(messageId, "assistant");
                        yield return new TextMessageContent(messageId, text);
                        yield return new TextMessageEnd(messageId);
                        break;

                    case "tool_use":
                        var id = (string?)block["id"] ?? "";
                        var name = (string?)block["name"] ?? "";
                        var toolInput = block["input"] as JsonObject ?? new JsonObject();
                        assistantContent.Add(new JsonObject { ["type"] = "tool_use", ["id"] = id, ["name"] = name, ["input"] = toolInput.DeepClone() });
                        toolUses.Add((id, name, toolInput));
                        break;

                    default:
                        // thinking blocks (and their signatures) travel back untouched
                        assistantContent.Add(block.DeepClone());
                        break;
                }
            }

            if (toolUses.Count == 0)
            {
                foreach (var e in EndingNotes(input, step, response)) yield return e;
                yield return new RunFinished(input.ThreadId, input.RunId);
                yield break;
            }

            // answer every tool call in one message, in order
            var toolResults = new JsonArray();
            foreach (var (id, name, toolInput) in toolUses)
            {
                yield return new ToolCallStart(id, name, $"{input.RunId}-m{step}");
                yield return new ToolCallArgs(id, toolInput.ToJsonString());
                yield return new ToolCallEnd(id);

                var (content, isError) = await ExecuteAsync(name, toolInput, cancellationToken);
                yield return new ToolCallResult($"{input.RunId}-r{step}-{id}", id, content, isError);

                var result = new JsonObject { ["type"] = "tool_result", ["tool_use_id"] = id, ["content"] = content };
                if (isError) result["is_error"] = true;
                toolResults.Add(result);
            }

            messages.Add(new JsonObject { ["role"] = "assistant", ["content"] = assistantContent });
            messages.Add(new JsonObject { ["role"] = "user", ["content"] = toolResults });
        }

        yield return new RunError(
            $"The agent stopped after {options.MaxSteps} steps without finishing. Ask it to continue or narrow the question.",
            "step_limit");
    }

    // ---- request -------------------------------------------------------------------------------------------------

    private JsonArray BuildTools()
    {
        var list = new JsonArray();
        var definitions = toolbox.Tools;
        for (var i = 0; i < definitions.Count; i++)
        {
            var d = definitions[i];
            var tool = new JsonObject
            {
                ["name"] = d.Name,
                ["description"] = d.Description,
                ["input_schema"] = d.InputSchema.DeepClone(),
                ["strict"] = true,
            };
            // one breakpoint after the last tool caches the whole tool list
            if (i == definitions.Count - 1) tool["cache_control"] = new JsonObject { ["type"] = "ephemeral" };
            list.Add(tool);
        }
        return list;
    }

    private JsonArray BuildMessages(AgentRunInput input)
    {
        var messages = new JsonArray();
        for (var i = 0; i < input.Messages.Count; i++)
        {
            var m = input.Messages[i];
            var content = m.Content;
            if (m.Role != "assistant" && i == input.Messages.Count - 1)
            {
                // what changes between questions comes with the question, so the cached prefix stays the same
                content = $"{AgentPrompt.ViewContext(view.Current, today())}\n\n{m.Content}";
            }
            messages.Add(new JsonObject { ["role"] = m.Role == "assistant" ? "assistant" : "user", ["content"] = content });
        }
        return messages;
    }

    private async Task<(MessagesResponse? Response, RunError? Failure)> CallAsync(
        JsonArray system, JsonArray tools, JsonArray messages, CancellationToken ct)
    {
        // clones, so the request is a snapshot even though the conversation keeps growing
        var request = new JsonObject
        {
            ["model"] = options.Model,
            ["max_tokens"] = options.MaxTokens,
            ["system"] = system.DeepClone(),
            ["tools"] = tools.DeepClone(),
            ["tool_choice"] = new JsonObject { ["type"] = "auto" },
            ["output_config"] = new JsonObject { ["effort"] = "low" },
            ["messages"] = messages.DeepClone(),
        };

        try
        {
            return (await client.CreateAsync(request, ct), null);
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested)
        {
            return (null, new RunError("Stopped.", "stopped"));
        }
        catch (Exception ex) when (ex is not OutOfMemoryException)
        {
            return (null, Classify(ex));
        }
    }

    /// <summary>Turns a failure into a message the user can act on. The key is never included.</summary>
    private RunError Classify(Exception ex) => ex switch
    {
        AnthropicApiException { Kind: AnthropicErrorKind.InvalidKey } => new RunError(
            "Anthropic rejected the API key. Open the chat settings to check or replace it.", "invalid_api_key"),
        AnthropicApiException { Kind: AnthropicErrorKind.RateLimited } => new RunError(
            "Anthropic's rate limit was reached. Wait a moment and try again.", "rate_limited"),
        AnthropicApiException { Kind: AnthropicErrorKind.Unavailable } => new RunError(
            "Anthropic's API is unavailable right now. Try again shortly.", "unavailable"),
        AnthropicApiException api => new RunError($"Anthropic could not process the request: {Scrub(api.ApiMessage)}", "request_failed"),
        HttpRequestException or TaskCanceledException => new RunError("Could not reach api.anthropic.com. Check the connection.", "network"),
        _ => new RunError($"The agent failed: {Scrub(ex.Message)}", "failed"),
    };

    private string Scrub(string text) => text.Replace(options.ApiKey, "[key]", StringComparison.Ordinal);

    // ---- tools ---------------------------------------------------------------------------------------------------

    private async Task<(string Content, bool IsError)> ExecuteAsync(string name, JsonObject args, CancellationToken ct)
    {
        try
        {
            var result = await toolbox.ExecuteAsync(name, args, ct);
            return (AgentToolbox.ToResultText(result), false);
        }
        catch (AgentToolException ex)
        {
            return (ex.Message, true);
        }
        catch (OperationCanceledException)
        {
            throw;
        }
        catch (Exception ex) when (ex is not OutOfMemoryException)
        {
            return ($"The tool failed: {ex.Message}", true);
        }
    }

    // ---- events --------------------------------------------------------------------------------------------------

    private static CustomEvent UsageEvent(AgentUsage u) => new("usage", new JsonObject
    {
        ["inputTokens"] = u.InputTokens,
        ["outputTokens"] = u.OutputTokens,
        ["cacheReadTokens"] = u.CacheReadTokens,
        ["steps"] = u.Steps,
    });

    /// <summary>Refusals and cut-off answers are shown as they are, not hidden.</summary>
    private static IEnumerable<AgUiEvent> EndingNotes(AgentRunInput input, int step, MessagesResponse response)
    {
        string? note = response.StopReason switch
        {
            "refusal" => "The model declined this request" + (string.IsNullOrWhiteSpace(response.RefusalExplanation) ? "." : $": {response.RefusalExplanation}"),
            "max_tokens" => "\n\n(The answer was cut off at the length limit.)",
            _ => null,
        };
        if (note is null) yield break;

        var id = $"{input.RunId}-note{step}";
        yield return new TextMessageStart(id, "assistant");
        yield return new TextMessageContent(id, note);
        yield return new TextMessageEnd(id);
    }
}
