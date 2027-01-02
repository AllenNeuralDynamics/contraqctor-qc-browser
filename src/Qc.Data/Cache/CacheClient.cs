using System.Globalization;
using System.Net;
using System.Text.RegularExpressions;
using Microsoft.Extensions.Logging;
using Qc.Core;
using Qc.Core.Cache;
using Qc.Core.Matrix;

namespace Qc.Data.Cache;

/// <summary>
/// Reads the QC results cache at <c>&lt;root&gt;cache/</c>: its <c>manifest.json</c> over HTTP, and its
/// Parquet parts through an <see cref="IQueryEngine"/>, which is first asked to hold the parts locally
/// (<see cref="IQueryEngine.LocalPartsAsync"/>). Only the latest run of each session is seen
/// (see <see cref="CacheSql.LatestViews"/>).
/// </summary>
public sealed class CacheClient
{
    private readonly HttpClient http;
    private readonly IQueryEngine engine;
    private readonly ILogger<CacheClient>? logger;
    private readonly Uri cacheRoot;
    private readonly Action<HttpRequestMessage>? prepareManifestRequest;
    private readonly SemaphoreSlim gate = new(1, 1);
    private bool loaded;
    private Manifest? manifest;

    /// <param name="http">Client for the manifest; it is requested by absolute address.</param>
    /// <param name="engine">Engine that reads the Parquet parts.</param>
    /// <param name="root">The data root; a missing trailing <c>/</c> is added.</param>
    /// <param name="logger">Receives a warning for each row that cannot be read.</param>
    /// <param name="prepareManifestRequest">
    /// Adjusts each request for the manifest before it is sent; the app uses it to bypass the browser's HTTP
    /// cache (<c>SetBrowserRequestCache(BrowserRequestCache.NoCache)</c>), so a rewritten manifest is seen at once.
    /// </param>
    public CacheClient(HttpClient http, IQueryEngine engine, Uri root, ILogger<CacheClient>? logger = null,
        Action<HttpRequestMessage>? prepareManifestRequest = null)
    {
        this.http = http;
        this.engine = engine;
        this.logger = logger;
        this.prepareManifestRequest = prepareManifestRequest;
        cacheRoot = new Uri(RelativePath.AsFolder(root), "cache/");
    }

    /// <summary>Address of the manifest.</summary>
    public Uri ManifestUri => new(cacheRoot, "manifest.json");

    /// <summary>The manifest last loaded; null before the first load, without a cache, or after a failed load.</summary>
    public Manifest? Current => manifest;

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
    /// <remarks>After a failure the cache counts as not loaded, so the next call (of any method) loads it again.</remarks>
    public async Task<Manifest?> LoadAsync(CancellationToken ct = default)
    {
        try
        {
            await LoadCoreAsync(reload: true, ct);
        }
        catch (QueryEngineException e) when (IsMissingPart(e.Message))
        {
            // the cache was rewritten between reading the manifest and reading its parts
            logger?.LogWarning("A cache part is missing, so the manifest is read again: {Error}", e.Message);
            await LoadCoreAsync(reload: true, ct);
        }
        return manifest;
    }

    private async Task LoadCoreAsync(bool reload, CancellationToken ct)
    {
        await gate.WaitAsync(ct);
        try
        {
            if (loaded && !reload) return;
            // stays false when anything below fails, so the next call loads again
            loaded = false;
            manifest = null;
            // the engine starts while the manifest is read; its failures show on the queries below
            _ = engine.WarmUpAsync(ct).ContinueWith(t => t.Exception, TaskScheduler.Default);
            var read = await ReadManifestAsync(ct);
            if (read is not null)
            {
                // the parts are downloaded whole and kept (they never change); a part that could not be is read over HTTP
                var local = await engine.LocalPartsAsync(CacheSql.PartAddresses(read, cacheRoot), cacheRoot, ct);
                await engine.QueryAsync(CacheSql.LatestViews(read, cacheRoot, local), ct);
            }
            manifest = read;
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
        var rows = await RunAsync(CacheSql.Sessions(filter), ct);
        return rows is null ? [] : rows.Select(Column).ToList();
    }

    /// <summary>Session coverage for another data root, reading only session parts and leaving the active cache views intact.</summary>
    public async Task<IReadOnlyList<SessionColumn>> CoverageAsync(Uri root, CancellationToken ct = default)
    {
        var folder = new Uri(RelativePath.AsFolder(root), "cache/");
        var uri = new Uri(folder, "manifest.json");
        for (var attempt = 0; ; attempt++)
        {
            try
            {
                var read = await ReadManifestAsync(uri, ct);
                if (read is null) return [];

                var parts = read.Tables.GetValueOrDefault("sessions", [])
                    .Select(part => RelativePath.Resolve(folder, part)).Distinct().ToList();
                if (parts.Count == 0) return [];

                var local = await engine.LocalPartsAsync(parts, scope: null, ct);
                var rows = await engine.QueryAsync(CacheSql.CoverageSessions(parts, local), ct);
                return rows.Select(Column).Where(column => column.SessionId.Length > 0).ToList();
            }
            catch (QueryEngineException e) when (attempt == 0 && IsMissingPart(e.Message))
            {
                logger?.LogWarning("A session part is missing, so {Manifest} is read again: {Error}", uri, e.Message);
            }
        }
    }

    /// <summary>
    /// The latest run of the session <paramref name="sessionId"/>, which names its asset (the results folder);
    /// null when it is not in the cache or there is no cache.
    /// </summary>
    public async Task<SessionColumn?> SessionAsync(string sessionId, CancellationToken ct = default)
    {
        var rows = await RunAsync(CacheSql.Session(sessionId), ct);
        return rows?.Select(Column).FirstOrDefault(c => c.SessionId == sessionId);
    }

    /// <summary>
    /// The results folder (relative to the data root) of the latest session with the asset <paramref name="assetName"/>,
    /// as the cache's <c>location</c>; null when it is not known (no cache, no such session, or no location).
    /// </summary>
    public async Task<string?> LocationAsync(string assetName, CancellationToken ct = default)
    {
        var rows = await RunAsync(CacheSql.LocationOf(assetName), ct);
        return rows is { Count: > 0 } ? Text(rows[0], "location") : null;
    }

    internal static SessionColumn Column(Dictionary<string, object?> r) => new(
        Text(r, "session_id") ?? "",
        Text(r, "run_id") ?? "",
        Text(r, "asset_name") ?? "",
        Time(r, "date"),
        Text(r, "rig_name"),
        Text(r, "subject_id"),
        Names(r, "experimenter"),
        Text(r, "location"));

    /// <summary>
    /// The values the filters can take (rigs, subjects, experimenters, session ids and names, contract versions) with
    /// their session counts, from the latest sessions; empty without a cache.
    /// </summary>
    public async Task<SessionFacets> FacetsAsync(CancellationToken ct = default)
    {
        if (await RunAsync(CacheSql.Facets(), ct) is not { } rows) return SessionFacets.Empty;
        List<FacetValue> Values(string facet, bool withSession = false) => rows
            .Where(r => Text(r, "facet") == facet && Text(r, "value") is not null)
            .GroupBy(r => Text(r, "value")!, StringComparer.Ordinal)
            .Select(g =>
            {
                var count = (int)g.Sum(r => Number(r, "n") ?? 0);
                return new FacetValue(g.Key, count, withSession && count == 1 ? Text(g.First(), "session_id") : null);
            })
            .OrderBy(v => v.Value, StringComparer.Ordinal)
            .ToList();
        return new SessionFacets(
            Values("rig"), Values("subject"), Values("experimenter"), Values("session", withSession: true),
            Values("contract").Select(v => v.Value).ToList());
    }

    /// <summary>
    /// The results of the latest run of each session, as matrix input; only those of the result
    /// <paramref name="key"/> when it is given; empty without a cache.
    /// Rows without a key, or with a status this reader does not know, are left out with a warning.
    /// </summary>
    public async Task<IReadOnlyList<ResultCellInput>> ResultsAsync(IReadOnlyList<string> sessionIds, string? key = null, CancellationToken ct = default)
    {
        if (await RunAsync(CacheSql.ResultsFor(sessionIds, key), ct) is not { } rows) return [];
        var results = new List<ResultCellInput>(rows.Count);
        foreach (var r in rows)
        {
            var sessionId = Text(r, "session_id") ?? "";
            if (Text(r, "key") is not { } rowKey)
            {
                logger?.LogWarning("Left out a result of session {SessionId}: it has no key.", sessionId);
                continue;
            }

            var statusText = Text(r, "status");
            if (ParseStatus(statusText) is not { } status)
            {
                logger?.LogWarning("Left out the result {Key} of session {SessionId}: unknown status '{Status}'.", rowKey, sessionId, statusText);
                continue;
            }

            results.Add(new ResultCellInput(sessionId, rowKey, Text(r, "stream_path"), Text(r, "instance") ?? "",
                status, Text(r, "message"), Text(r, "group"), (int)(Number(r, "artifact_count") ?? 0)));
        }
        return results;
    }

    /// <summary>The metrics of the result <paramref name="key"/> in the sessions; empty without a cache.</summary>
    public async Task<IReadOnlyList<MetricPoint>> MetricsAsync(string key, IReadOnlyList<string> sessionIds, CancellationToken ct = default)
    {
        if (await RunAsync(CacheSql.MetricsFor(key, sessionIds), ct) is not { } rows) return [];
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
    public Task<IReadOnlyList<Dictionary<string, object?>>?> QueryAsync(string sql, CancellationToken ct = default) =>
        RunAsync(sql, ct);

    /// <summary>
    /// Runs <paramref name="sql"/> over the views, loading the cache first if needed; null without a cache.
    /// When a part the views read is missing (the cache was compacted or rewritten since the manifest was read),
    /// reloads the manifest once, redefines the views and runs the query again.
    /// </summary>
    private async Task<IReadOnlyList<Dictionary<string, object?>>?> RunAsync(string sql, CancellationToken ct)
    {
        for (var attempt = 0; ; attempt++)
        {
            try
            {
                await LoadCoreAsync(reload: attempt > 0, ct);
                if (manifest is null) return null;
                return await engine.QueryAsync(sql, ct);
            }
            catch (QueryEngineException e) when (attempt == 0 && IsMissingPart(e.Message))
            {
                logger?.LogWarning("A cache part is missing, so the manifest is read again: {Error}", e.Message);
            }
            catch (QueryEngineException e) when (IsMissingPart(e.Message))
            {
                // still inconsistent: read the manifest again on the next call
                loaded = false;
                throw;
            }
        }
    }

    /// <summary>Whether an engine error says that a file it was asked to read is not there (HTTP 404 or file not found).</summary>
    public static bool IsMissingPart(string error) => MissingPart.IsMatch(error);

    private static readonly Regex MissingPart = new(
        @"\b404\b|No files found|No such file|file not found|Cannot open file",
        RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

    private Task<Manifest?> ReadManifestAsync(CancellationToken ct) => ReadManifestAsync(ManifestUri, ct);

    private async Task<Manifest?> ReadManifestAsync(Uri uri, CancellationToken ct)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, uri);
        prepareManifestRequest?.Invoke(request);
        using var response = await http.SendAsync(request, ct);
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

    internal static QcStatus? ParseStatus(string? text)
    {
        foreach (var status in Enum.GetValues<QcStatus>())
        {
            if (string.Equals(status.ToString(), text, StringComparison.OrdinalIgnoreCase)) return status;
        }
        return null;
    }

    internal static string? Text(Dictionary<string, object?> row, string column) =>
        row.GetValueOrDefault(column) switch
        {
            null => null,
            string s => s,
            IFormattable f => f.ToString(null, CultureInfo.InvariantCulture),
            var other => other.ToString(),
        };

    /// <summary>A list column as <c>", "</c>-joined text; null when it is null or empty.</summary>
    internal static string? Names(Dictionary<string, object?> row, string column) =>
        row.GetValueOrDefault(column) switch
        {
            IEnumerable<object?> list when list.OfType<string>().Where(s => s.Length > 0).ToList() is { Count: > 0 } names => string.Join(", ", names),
            string s when s.Length > 0 => s,
            _ => null,
        };

    internal static double? Number(Dictionary<string, object?> row, string column) =>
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

    internal static DateTimeOffset? Time(Dictionary<string, object?> row, string column) =>
        row.GetValueOrDefault(column) switch
        {
            null => null,
            DateTimeOffset t => t,
            DateTime t => new DateTimeOffset(DateTime.SpecifyKind(t, t.Kind == DateTimeKind.Unspecified ? DateTimeKind.Utc : t.Kind)),
            string s when DateTimeOffset.TryParse(s, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out var t) => t,
            _ => null,
        };
}
