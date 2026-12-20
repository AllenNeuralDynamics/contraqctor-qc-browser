using System.Globalization;
using System.Net;
using Microsoft.Extensions.Logging;
using Qc.Core;
using Qc.Core.Cache;
using Qc.Core.Matrix;

namespace Qc.Data.Cache;

/// <summary>
/// Reads the QC results cache at <c>&lt;root&gt;cache/</c>: its <c>manifest.json</c> over HTTP, and its
/// Parquet parts through an <see cref="IQueryEngine"/>. Only the latest run of each session is seen
/// (see <see cref="CacheSql.LatestViews"/>).
/// </summary>
public sealed class CacheClient
{
    private readonly HttpClient http;
    private readonly IQueryEngine engine;
    private readonly ILogger<CacheClient>? logger;
    private readonly Uri cacheRoot;
    private readonly SemaphoreSlim gate = new(1, 1);
    private bool loaded;
    private Manifest? manifest;

    /// <param name="http">Client for the manifest; it is requested by absolute address.</param>
    /// <param name="engine">Engine that reads the Parquet parts.</param>
    /// <param name="root">The data root; a missing trailing <c>/</c> is added.</param>
    /// <param name="logger">Receives a warning for each row that cannot be read.</param>
    public CacheClient(HttpClient http, IQueryEngine engine, Uri root, ILogger<CacheClient>? logger = null)
    {
        this.http = http;
        this.engine = engine;
        this.logger = logger;
        cacheRoot = new Uri(RelativePath.AsFolder(root), "cache/");
    }

    /// <summary>Address of the manifest.</summary>
    public Uri ManifestUri => new(cacheRoot, "manifest.json");

    /// <summary>
    /// Reads the manifest and (re)defines the engine's views over the parts it lists.
    /// Calling it again reloads the cache.
    /// </summary>
    /// <returns>The manifest, or null when there is no cache yet (<c>manifest.json</c> answers 404).</returns>
    /// <exception cref="HttpRequestException">
    /// The manifest could not be read (other than 404). For 403 the message says that S3 answers 403 for a
    /// missing object when listing is not allowed, so the cache may not exist yet, or access is denied.
    /// </exception>
    /// <exception cref="InvalidDataException">The manifest has an unsupported format version.</exception>
    /// <exception cref="System.Text.Json.JsonException">The manifest is malformed.</exception>
    /// <exception cref="QueryEngineException">The engine could not read the parts (for example a listed part is missing).</exception>
    public async Task<Manifest?> LoadAsync(CancellationToken ct = default)
    {
        await LoadCoreAsync(reload: true, ct);
        return manifest;
    }

    private async Task LoadCoreAsync(bool reload, CancellationToken ct)
    {
        await gate.WaitAsync(ct);
        try
        {
            if (loaded && !reload) return;
            loaded = false;
            manifest = await ReadManifestAsync(ct);
            if (manifest is not null)
            {
                await engine.QueryAsync(CacheSql.LatestViews(manifest, cacheRoot), ct);
            }
            loaded = true;
        }
        finally
        {
            gate.Release();
        }
    }

    /// <summary>A page of the latest sessions matching <paramref name="filter"/>, newest first; empty without a cache.</summary>
    public async Task<IReadOnlyList<SessionColumn>> SessionsAsync(SessionFilter filter, CancellationToken ct = default)
    {
        if (!await EnsureLoadedAsync(ct)) return [];
        var rows = await engine.QueryAsync(CacheSql.Sessions(filter), ct);
        return rows.Select(Column).ToList();
    }

    /// <summary>
    /// The latest run of the session <paramref name="sessionId"/>, which names its asset (the results folder);
    /// null when it is not in the cache or there is no cache.
    /// </summary>
    public async Task<SessionColumn?> SessionAsync(string sessionId, CancellationToken ct = default)
    {
        if (!await EnsureLoadedAsync(ct)) return null;
        var rows = await engine.QueryAsync(CacheSql.Session(sessionId), ct);
        return rows.Select(Column).FirstOrDefault(c => c.SessionId == sessionId);
    }

    private static SessionColumn Column(Dictionary<string, object?> r) => new(
        Text(r, "session_id") ?? "",
        Text(r, "run_id") ?? "",
        Text(r, "asset_name") ?? "",
        Time(r, "date"),
        Text(r, "rig_name"),
        Text(r, "subject_id"));

    /// <summary>The rigs, subjects and contract versions of the latest sessions; empty without a cache.</summary>
    public async Task<SessionFacets> FacetsAsync(CancellationToken ct = default)
    {
        if (!await EnsureLoadedAsync(ct)) return SessionFacets.Empty;
        var rows = await engine.QueryAsync(CacheSql.Facets(), ct);
        List<string> Values(string facet) => rows
            .Where(r => Text(r, "facet") == facet)
            .Select(r => Text(r, "value"))
            .OfType<string>()
            .Distinct(StringComparer.Ordinal)
            .Order(StringComparer.Ordinal)
            .ToList();
        return new SessionFacets(Values("rig"), Values("subject"), Values("contract"));
    }

    /// <summary>
    /// The results of the latest run of each session, as matrix input; empty without a cache.
    /// Rows with a status this reader does not know are left out with a warning.
    /// </summary>
    public async Task<IReadOnlyList<ResultCellInput>> ResultsAsync(IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (!await EnsureLoadedAsync(ct)) return [];
        var rows = await engine.QueryAsync(CacheSql.ResultsFor(sessionIds), ct);
        var results = new List<ResultCellInput>(rows.Count);
        foreach (var r in rows)
        {
            var sessionId = Text(r, "session_id") ?? "";
            var key = Text(r, "key") ?? "";
            var statusText = Text(r, "status");
            if (ParseStatus(statusText) is not { } status)
            {
                logger?.LogWarning("Left out the result {Key} of session {SessionId}: unknown status '{Status}'.", key, sessionId, statusText);
                continue;
            }

            results.Add(new ResultCellInput(sessionId, key, Text(r, "stream_path"), Text(r, "instance") ?? "", status, Text(r, "message")));
        }
        return results;
    }

    /// <summary>The metrics of the result <paramref name="key"/> in the sessions; empty without a cache.</summary>
    public async Task<IReadOnlyList<MetricPoint>> MetricsAsync(string key, IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (!await EnsureLoadedAsync(ct)) return [];
        var rows = await engine.QueryAsync(CacheSql.MetricsFor(key, sessionIds), ct);
        return rows.Select(r => new MetricPoint(
            Text(r, "session_id") ?? "",
            Text(r, "instance") ?? "",
            Text(r, "name") ?? "",
            Number(r, "value"),
            Text(r, "unit"),
            Number(r, "min"),
            Number(r, "max"))).ToList();
    }

    /// <summary>
    /// Runs <paramref name="sql"/> over the views (<c>sessions</c>, <c>results</c>, <c>metrics</c>) as it is; null
    /// when there is no cache. The caller decides what may run (the agent allows only read-only queries).
    /// </summary>
    /// <exception cref="QueryEngineException">The query failed.</exception>
    public async Task<IReadOnlyList<Dictionary<string, object?>>?> QueryAsync(string sql, CancellationToken ct = default)
    {
        if (!await EnsureLoadedAsync(ct)) return null;
        return await engine.QueryAsync(sql, ct);
    }

    private async Task<bool> EnsureLoadedAsync(CancellationToken ct)
    {
        await LoadCoreAsync(reload: false, ct);
        return manifest is not null;
    }

    private async Task<Manifest?> ReadManifestAsync(CancellationToken ct)
    {
        var uri = ManifestUri;
        using var response = await http.GetAsync(uri, ct);
        if (response.StatusCode == HttpStatusCode.NotFound) return null;
        if (response.StatusCode == HttpStatusCode.Forbidden)
        {
            throw new HttpRequestException(
                $"Could not read {uri}: 403 Forbidden. S3 answers 403 for a missing object when listing is not allowed,"
                + " so the cache may not exist yet, or access is denied.", null, response.StatusCode);
        }
        if (!response.IsSuccessStatusCode)
        {
            throw new HttpRequestException(
                $"Could not read {uri}: {(int)response.StatusCode} {response.ReasonPhrase}.", null, response.StatusCode);
        }

        var parsed = ManifestJson.Parse(await response.Content.ReadAsStringAsync(ct));
        if (parsed.FormatVersion != ManifestJson.SupportedFormatVersion)
        {
            throw new InvalidDataException(
                $"{uri} has cache format_version {parsed.FormatVersion}; this browser reads version {ManifestJson.SupportedFormatVersion}.");
        }
        return parsed;
    }

    private static QcStatus? ParseStatus(string? text)
    {
        foreach (var status in Enum.GetValues<QcStatus>())
        {
            if (string.Equals(status.ToString(), text, StringComparison.OrdinalIgnoreCase)) return status;
        }
        return null;
    }

    private static string? Text(Dictionary<string, object?> row, string column) =>
        row.GetValueOrDefault(column) switch
        {
            null => null,
            string s => s,
            IFormattable f => f.ToString(null, CultureInfo.InvariantCulture),
            var other => other.ToString(),
        };

    private static double? Number(Dictionary<string, object?> row, string column) =>
        row.GetValueOrDefault(column) switch
        {
            null => null,
            double d => d,
            float f => f,
            long l => l,
            int i => i,
            decimal m => (double)m,
            bool b => b ? 1 : 0,
            string s when double.TryParse(s, NumberStyles.Float, CultureInfo.InvariantCulture, out var d) => d,
            _ => null,
        };

    private static DateTimeOffset? Time(Dictionary<string, object?> row, string column) =>
        row.GetValueOrDefault(column) switch
        {
            null => null,
            DateTimeOffset t => t,
            DateTime t => new DateTimeOffset(DateTime.SpecifyKind(t, t.Kind == DateTimeKind.Unspecified ? DateTimeKind.Utc : t.Kind)),
            string s when DateTimeOffset.TryParse(s, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out var t) => t,
            _ => null,
        };
}
