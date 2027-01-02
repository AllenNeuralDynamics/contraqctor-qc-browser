namespace Qc.Data.Cache;

/// <summary>Runs SQL against the QC results cache (DuckDB-WASM in the app).</summary>
public interface IQueryEngine
{
    /// <summary>
    /// Runs <paramref name="sql"/> (one or more statements; the rows are those of the last one).
    /// Values are null, <see cref="string"/>, <see cref="long"/>, <see cref="double"/> or <see cref="bool"/>;
    /// timestamps are ISO 8601 strings in UTC.
    /// </summary>
    /// <exception cref="QueryEngineException">The engine is missing or the query failed.</exception>
    Task<IReadOnlyList<Dictionary<string, object?>>> QueryAsync(string sql, CancellationToken ct);

    /// <summary>
    /// Starts the engine without waiting for it, so it loads while other work goes on; a failure to start shows on the
    /// first query. The default does nothing.
    /// </summary>
    Task WarmUpAsync(CancellationToken ct) => Task.CompletedTask;

    /// <summary>
    /// Makes the cache parts at <paramref name="parts"/> readable without HTTP where it can (the app downloads each
    /// part whole, in parallel, keeps it in the browser and registers it with DuckDB), and answers the name to read
    /// each such part by, keyed by its absolute address. A part left out is read by its address, as before.
    /// Parts are immutable and uniquely named, so one kept from an earlier load is used again without a request;
    /// kept parts under <paramref name="scope"/> (the cache folder) that are not in <paramref name="parts"/> are
    /// dropped when a scope is supplied. The default makes nothing local.
    /// </summary>
    /// <exception cref="QueryEngineException">A part is missing (the message says 404), so the manifest is stale.</exception>
    Task<IReadOnlyDictionary<string, string>> LocalPartsAsync(IReadOnlyList<Uri> parts, Uri? scope, CancellationToken ct) =>
        Task.FromResult<IReadOnlyDictionary<string, string>>(new Dictionary<string, string>());
}

/// <summary>The query engine is missing or a query failed; the message says why.</summary>
public sealed class QueryEngineException(string message) : Exception(message);
