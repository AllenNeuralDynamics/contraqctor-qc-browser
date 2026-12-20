using System.Text.Json.Nodes;
using Microsoft.JSInterop;
using Qc.Data.Cache;

namespace Qc.App.Services;

/// <summary>
/// The cache's query engine: DuckDB-WASM in the browser, through <c>wwwroot/js/duckdb-bridge.js</c>
/// (adapted from catalog-browser). The engine is downloaded on the first query.
/// </summary>
public sealed class DuckDbEngine(IJSRuntime js) : IQueryEngine
{
    /// <summary>Whether the engine was vendored into this build (<c>node scripts/vendor-duckdb.mjs</c>).</summary>
    public async Task<bool> AvailableAsync() => await js.InvokeAsync<bool>("qcDuckDb.available");

    /// <summary>Starts the engine, downloading it the first time.</summary>
    /// <exception cref="QueryEngineException">The engine could not start.</exception>
    public async Task WarmAsync()
    {
        var reply = JsonNode.Parse(await js.InvokeAsync<string>("qcDuckDb.warm"))!;
        if ((bool?)reply["ok"] != true)
        {
            throw new QueryEngineException((string?)reply["error"] ?? "The query engine could not start.");
        }
    }

    /// <summary>Bytes of the engine downloaded so far, and of how many (0 while unknown).</summary>
    public async Task<(long Loaded, long Total)> ProgressAsync()
    {
        var reply = JsonNode.Parse(await js.InvokeAsync<string>("qcDuckDb.progress"))!;
        return ((long)(double)reply["loaded"]!, (long)(double)reply["total"]!);
    }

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
}
