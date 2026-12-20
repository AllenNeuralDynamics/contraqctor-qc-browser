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
}
