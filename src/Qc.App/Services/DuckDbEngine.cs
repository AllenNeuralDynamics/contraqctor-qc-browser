using System.Text.Json;
using Microsoft.JSInterop;
using Qc.Data.Cache;

namespace Qc.App.Services;

/// <summary>
/// The cache's query engine: DuckDB-WASM in the browser, through <c>wwwroot/js/duckdb-bridge.js</c>
/// (adapted from catalog-browser). The engine is downloaded on the first query.
/// </summary>
public sealed class DuckDbEngine(IJSRuntime js) : IQueryEngine
{
    /// <inheritdoc />
    public async Task<IReadOnlyList<Dictionary<string, object?>>> QueryAsync(string sql, CancellationToken ct)
    {
        string reply;
        try
        {
            reply = await js.InvokeAsync<string>("qcDuckDb.query", ct, sql);
        }
        catch (JSException e)
        {
            throw new QueryEngineException($"The query engine is not available: {e.Message}");
        }
        return EngineReply.Parse(reply);
    }

    /// <inheritdoc />
    public async Task WarmUpAsync(CancellationToken ct)
    {
        try
        {
            await js.InvokeVoidAsync("qcDuckDb.warmUp", ct);
        }
        catch (JSException)
        {
            // the first query reports it
        }
    }

    /// <inheritdoc />
    /// <remarks>
    /// The bridge downloads the parts (six at a time), keeps them in the browser's Cache Storage and registers them
    /// with DuckDB. When it cannot (no engine, a host without CORS for fetch), nothing is local and DuckDB reads the
    /// parts over HTTP as before.
    /// </remarks>
    public async Task<IReadOnlyDictionary<string, string>> LocalPartsAsync(IReadOnlyList<Uri> parts, Uri? scope, CancellationToken ct)
    {
        string reply;
        try
        {
            reply = await js.InvokeAsync<string>("qcDuckDb.localParts", ct, parts.Select(p => p.AbsoluteUri).ToArray(), scope?.AbsoluteUri);
        }
        catch (JSException)
        {
            return new Dictionary<string, string>();
        }

        using var document = JsonDocument.Parse(reply);
        var root = document.RootElement;
        if (root.TryGetProperty("missing", out var missing) && missing.ValueKind == JsonValueKind.Array && missing.GetArrayLength() > 0)
        {
            // worded like DuckDB's own error, so CacheClient reads the manifest again
            throw new QueryEngineException($"HTTP Error: 404 (Not Found) {missing[0].GetString()}");
        }
        var names = new Dictionary<string, string>(StringComparer.Ordinal);
        if (root.TryGetProperty("names", out var map) && map.ValueKind == JsonValueKind.Object)
        {
            foreach (var entry in map.EnumerateObject())
            {
                if (entry.Value.GetString() is { } name) names[entry.Name] = name;
            }
        }
        return names;
    }
}
