using Microsoft.Extensions.Logging;
using Qc.Core;
using Qc.Core.Results;

namespace Qc.Data.Results;

/// <summary>
/// Reads a session's results folder over HTTP: <c>&lt;root&gt;&lt;asset name&gt;/contraqctor_qc/results.json</c>
/// and the artifacts next to it.
/// </summary>
public sealed class ResultsClient
{
    /// <summary>Name of the results folder inside an asset.</summary>
    public const string ResultsFolder = "contraqctor_qc";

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

    /// <summary>Address of the results folder of an asset, ending in <c>/</c>.</summary>
    public Uri FolderUri(string assetName) =>
        new(root, Uri.EscapeDataString(assetName) + "/" + ResultsFolder + "/");

    /// <summary>
    /// Reads the results of an asset. Entries without a <c>key</c> (missing or empty) cannot be told
    /// apart across sessions, so they are dropped, with a warning naming them.
    /// </summary>
    /// <exception cref="HttpRequestException">The file could not be read; the message has its address.</exception>
    /// <exception cref="System.Text.Json.JsonException">The file is not a valid results file.</exception>
    public async Task<ResultsFile> GetAsync(string assetName, CancellationToken ct = default)
    {
        var uri = new Uri(FolderUri(assetName), "results.json");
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

    /// <summary>The results of an asset as JSON, exactly as stored (for the agent, which reads every field).</summary>
    /// <exception cref="HttpRequestException">The file could not be read; the message has its address.</exception>
    /// <exception cref="System.Text.Json.JsonException">The file is not JSON.</exception>
    public async Task<System.Text.Json.Nodes.JsonNode?> GetJsonAsync(string assetName, CancellationToken ct = default)
    {
        var uri = new Uri(FolderUri(assetName), "results.json");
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
    public Uri ArtifactUri(string assetName, Artifact artifact) =>
        RelativePath.Resolve(FolderUri(assetName), artifact.Path);

    /// <summary>
    /// Reads an artifact of an asset's results, at most <paramref name="limit"/> + 1 bytes, so the caller can
    /// tell that it is longer than the limit without downloading all of it.
    /// </summary>
    /// <exception cref="HttpRequestException">The file could not be read; the message has its address.</exception>
    /// <exception cref="InvalidDataException">The artifact path leaves the results folder.</exception>
    public async Task<byte[]> ReadArtifactAsync(string assetName, Artifact artifact, int limit, CancellationToken ct = default)
    {
        ArgumentOutOfRangeException.ThrowIfNegative(limit);
        var uri = ArtifactUri(assetName, artifact);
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
