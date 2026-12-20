using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Qc.Data.Agent;

public enum AnthropicErrorKind { InvalidKey, RateLimited, Unavailable, BadRequest }

public sealed class AnthropicApiException(AnthropicErrorKind kind, int statusCode, string errorType, string apiMessage)
    : Exception($"Anthropic answered {statusCode}{(string.IsNullOrEmpty(errorType) ? "" : $" ({errorType})")}: {apiMessage}")
{
    public AnthropicErrorKind Kind { get; } = kind;

    public int StatusCode { get; } = statusCode;

    public string ErrorType { get; } = errorType;

    public string ApiMessage { get; } = apiMessage;
}

/// <summary>A Messages API reply: the JSON, with the few fields the agent reads.</summary>
public sealed class MessagesResponse(JsonObject json)
{
    public JsonObject Json { get; } = json;

    public string? StopReason => (string?)Json["stop_reason"];

    public JsonArray Content => Json["content"] as JsonArray ?? [];

    public string? RefusalExplanation => (string?)Json["stop_details"]?["explanation"];

    public long InputTokens => Usage("input_tokens");

    public long OutputTokens => Usage("output_tokens");

    public long CacheReadTokens => Usage("cache_read_input_tokens");

    private long Usage(string name) => Json["usage"]?[name] is JsonValue v && v.TryGetValue<long>(out var n) ? n : 0;
}

/// <summary>
/// A minimal client for <c>POST /v1/messages</c>. The official C# SDK cannot be constructed in Blazor WebAssembly
/// (its constructor sets <c>HttpClientHandler.AutomaticDecompression</c>, which the browser handler does not support),
/// so this sends the documented request directly. It retries rate limits and server errors, honours
/// <c>retry-after</c>, and turns failures into <see cref="AnthropicApiException"/>s. The key is sent only in the
/// <c>x-api-key</c> header to <c>baseUrl</c>, and is scrubbed from any message that echoes it.
/// </summary>
public sealed class AnthropicMessagesClient
{
    public const string ApiVersion = "2026-10-21";

    private readonly HttpClient _http;
    private readonly string _apiKey;
    private readonly Uri _endpoint;
    private readonly int _maxRetries;

    public AnthropicMessagesClient(HttpMessageHandler handler, string apiKey, string baseUrl, int maxRetries = 2)
    {
        _http = new HttpClient(handler, disposeHandler: false);
        _apiKey = apiKey;
        _endpoint = new Uri(baseUrl.TrimEnd('/') + "/v1/messages");
        _maxRetries = Math.Max(0, maxRetries);
    }

    /// <summary>How long to wait before retry number <c>n</c>; tests make it instant. The server's retry-after wins.</summary>
    public Func<TimeSpan, TimeSpan> RetryDelay { get; set; } = delay => delay;

    public async Task<MessagesResponse> CreateAsync(JsonObject request, CancellationToken ct)
    {
        var body = request.ToJsonString(new JsonSerializerOptions { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping });

        for (var attempt = 0; ; attempt++)
        {
            ct.ThrowIfCancellationRequested();     // a stopped run must never send another request
            using var message = new HttpRequestMessage(HttpMethod.Post, _endpoint) { Content = new StringContent(body, Encoding.UTF8, "application/json") };
            message.Headers.TryAddWithoutValidation("x-api-key", _apiKey);
            message.Headers.TryAddWithoutValidation("anthropic-version", ApiVersion);
            // browsers only reach api.anthropic.com when the page says it knowingly holds the key
            message.Headers.TryAddWithoutValidation("anthropic-dangerous-direct-browser-access", "true");

            using var response = await _http.SendAsync(message, ct);
            var text = await response.Content.ReadAsStringAsync(ct);

            if (response.IsSuccessStatusCode)
            {
                try
                {
                    return new MessagesResponse(JsonNode.Parse(text) as JsonObject
                                                ?? throw new AnthropicApiException(AnthropicErrorKind.Unavailable, (int)response.StatusCode, "invalid_response", "The reply was not a JSON object."));
                }
                catch (JsonException)
                {
                    throw new AnthropicApiException(AnthropicErrorKind.Unavailable, (int)response.StatusCode, "invalid_response", "The reply was not valid JSON.");
                }
            }

            var error = ToException(response, text);
            if (attempt >= _maxRetries || error.Kind is not (AnthropicErrorKind.RateLimited or AnthropicErrorKind.Unavailable))
                throw error;

            var wait = response.Headers.RetryAfter?.Delta ?? TimeSpan.FromMilliseconds(500 * Math.Pow(2, attempt));
            await Task.Delay(RetryDelay(wait), ct);
        }
    }

    private AnthropicApiException ToException(HttpResponseMessage response, string text)
    {
        var status = (int)response.StatusCode;
        var type = "";
        var apiMessage = "";
        try
        {
            if (JsonNode.Parse(text) is JsonObject json && json["error"] is JsonObject error)
            {
                type = (string?)error["type"] ?? "";
                apiMessage = (string?)error["message"] ?? "";
            }
        }
        catch (JsonException)
        {
            // an HTML error page from a proxy, say
        }
        if (apiMessage.Length == 0) apiMessage = response.ReasonPhrase ?? "request failed";

        var kind = response.StatusCode switch
        {
            HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden => AnthropicErrorKind.InvalidKey,
            HttpStatusCode.TooManyRequests => AnthropicErrorKind.RateLimited,
            _ when status >= 500 => AnthropicErrorKind.Unavailable,
            _ => AnthropicErrorKind.BadRequest,
        };
        return new AnthropicApiException(kind, status, type, apiMessage.Replace(_apiKey, "[key]", StringComparison.Ordinal));
    }
}
