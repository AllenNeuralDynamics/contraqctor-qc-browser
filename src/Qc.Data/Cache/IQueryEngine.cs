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
}

/// <summary>The query engine is missing or a query failed; the message says why.</summary>
public sealed class QueryEngineException(string message) : Exception(message);
