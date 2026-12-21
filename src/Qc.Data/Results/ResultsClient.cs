using Microsoft.Extensions.Logging;
using Qc.Core;
using Qc.Core.Results;

namespace Qc.Data.Results;

/// <summary>
/// Reads a session's results folder over HTTP: <c>&lt;root&gt;&lt;location&gt;/results.json</c> and the artifacts
/// next to it. The location is the cache's <c>location</c> column (the folder relative to the root, such as
/// <c>&lt;asset name&gt;</c>, or <c>&lt;asset name&gt;/contraqctor_qc</c> for results written before the folder was
/// flattened); without one, the folder is the asset name.
/// </summary>
public sealed class ResultsClient
{
    private readonly HttpClient http;
    private readonly ILogger<ResultsClient>? logger;
    private readonly Uri root;

    /// <param name="http">Client for the files; they are requested by absolute address.</param>
    /// <param name="root">The data root; a missing trailing <c>/</c> is added.</param>
    /// <param name="logger">Receives a warning when entries are dropped.</param>
    public ResultsClient(HttpClient http, Uri root, ILogger<ResultsClient>? logger = null)
    {
        this.http = http;
        this.logger = logger;
        this.root = RelativePath.AsFolder(root);
    }

    /// <summary>
    /// The results folder of a session relative to the root: <paramref name="location"/>, or
    /// <paramref name="assetName"/> when the location is null or empty. Leading and trailing <c>/</c> are dropped.
    /// </summary>
    public static string Folder(string assetName, string? location) =>
        (string.IsNullOrWhiteSpace(location) ? assetName : location).Trim('/');

    /// <summary>
    /// Address of the results folder of a session, ending in <c>/</c>. Each segment of the folder is escaped;
    /// the <c>/</c> between them are kept.
    /// </summary>
    /// <param name="assetName">The session's asset name, the folder when there is no location.</param>
    /// <param name="location">The cache's <c>location</c> of the session; null or empty when unknown.</param>
    /// <exception cref="InvalidDataException">The folder is empty or has an empty, <c>.</c> or <c>..</c> segment.</exception>
    public Uri FolderUri(string assetName, string? location) =>
        RelativePath.AsFolder(RelativePath.Resolve(root, Folder(assetName, location)));

    /// <summary>
    /// Reads the results of an asset. Entries without a <c>key</c> (missing or empty) cannot be told
    /// apart across sessions, so they are dropped, with a warning naming them.
    /// </summary>
    /// <exception cref="HttpRequestException">The file could not be read; the message has its address.</exception>
    /// <exception cref="System.Text.Json.JsonException">The file is not a valid results file.</exception>
    public async Task<ResultsFile> GetAsync(string assetName, string? location, CancellationToken ct = default)
    {
        var uri = new Uri(FolderUri(assetName, location), "results.json");
        using var response = await http.GetAsync(uri, ct);
        if (!response.IsSuccessStatusCode)
        {
            throw new HttpRequestException(
                $"Could not read {uri}: {(int)response.StatusCode} {response.ReasonPhrase}.", null, response.StatusCode);
        }

        var file = ResultsJson.Parse(await response.Content.ReadAsStringAsync(ct));
        var keyless = file.Results.Where(r => string.IsNullOrWhiteSpace(r.Key)).ToList();
        if (keyless.Count == 0) return file;

        logger?.LogWarning(
            "Dropped {Count} result(s) without a key from {Uri}: {Tests}.",
            keyless.Count,
            uri,
            string.Join(", ", keyless.Select(r => $"{r.Suite}.{r.Test}")));
        return file with { Results = file.Results.Where(r => !string.IsNullOrWhiteSpace(r.Key)).ToList() };
    }

    /// <summary>
    /// The latest run of the session <paramref name="sessionId"/> (from <paramref name="lookup"/>, the cache) and its
    /// results. While the cache is asked, the results are already read from the usual folder, <c>&lt;root&gt;&lt;session
    /// id&gt;/</c> (the runner writes a session to its asset name, which is usually its id); they are used only when
    /// the cache names that same folder, else the folder it names is read. On a page opened directly this overlaps the
    /// results with loading the cache.
    /// </summary>
    /// <returns>The session and its results; both null when the session is not in the cache.</returns>
    /// <exception cref="HttpRequestException">The results could not be read; the message has their address.</exception>
    /// <exception cref="System.Text.Json.JsonException">The file is not a valid results file.</exception>
    public async Task<(Qc.Core.Matrix.SessionColumn? Column, ResultsFile? File)> SessionAsync(
        string sessionId, Func<CancellationToken, Task<Qc.Core.Matrix.SessionColumn?>> lookup, CancellationToken ct = default)
    {
        var early = GetAsync(sessionId, null, ct);
        // observed here, so a guess that fails is never an unobserved exception
        _ = early.ContinueWith(t => t.Exception, TaskScheduler.Default);

        var column = await lookup(ct);
        if (column is null) return (null, null);
        if (Folder(column.AssetName, column.Location) == Folder(sessionId, null))
        {
            try
            {
                return (column, await early);
            }
            catch (HttpRequestException)
            {
                // read again below: the failure may have been passing
            }
        }
        return (column, await GetAsync(column.AssetName, column.Location, ct));
    }

    /// <summary>The results of an asset as JSON, exactly as stored (for the agent, which reads every field).</summary>
    /// <exception cref="HttpRequestException">The file could not be read; the message has its address.</exception>
    /// <exception cref="System.Text.Json.JsonException">The file is not JSON.</exception>
    public async Task<System.Text.Json.Nodes.JsonNode?> GetJsonAsync(string assetName, string? location, CancellationToken ct = default)
    {
        var uri = new Uri(FolderUri(assetName, location), "results.json");
        using var response = await http.GetAsync(uri, ct);
        if (!response.IsSuccessStatusCode)
        {
            throw new HttpRequestException(
                $"Could not read {uri}: {(int)response.StatusCode} {response.ReasonPhrase}.", null, response.StatusCode);
        }

        return System.Text.Json.Nodes.JsonNode.Parse(await response.Content.ReadAsStringAsync(ct));
    }

    /// <summary>Address of an artifact of an asset's results.</summary>
    /// <exception cref="InvalidDataException">The artifact path leaves the results folder.</exception>
    public Uri ArtifactUri(string assetName, string? location, Artifact artifact) =>
        RelativePath.Resolve(FolderUri(assetName, location), artifact.Path);

    /// <summary>
    /// Reads an artifact of an asset's results, at most <paramref name="limit"/> + 1 bytes, so the caller can
    /// tell that it is longer than the limit without downloading all of it.
    /// </summary>
    /// <exception cref="HttpRequestException">The file could not be read; the message has its address.</exception>
    /// <exception cref="InvalidDataException">The artifact path leaves the results folder.</exception>
    public async Task<byte[]> ReadArtifactAsync(string assetName, string? location, Artifact artifact, int limit, CancellationToken ct = default)
    {
        ArgumentOutOfRangeException.ThrowIfNegative(limit);
        var uri = ArtifactUri(assetName, location, artifact);
        using var response = await http.GetAsync(uri, HttpCompletionOption.ResponseHeadersRead, ct);
        if (!response.IsSuccessStatusCode)
        {
            throw new HttpRequestException(
                $"Could not read {uri}: {(int)response.StatusCode} {response.ReasonPhrase}.", null, response.StatusCode);
        }

        await using var stream = await response.Content.ReadAsStreamAsync(ct);
        var buffer = new byte[limit + 1];
        var read = 0;
        while (read < buffer.Length)
        {
            var n = await stream.ReadAsync(buffer.AsMemory(read), ct);
            if (n == 0) break;
            read += n;
        }
        return buffer[..read];
    }
}
