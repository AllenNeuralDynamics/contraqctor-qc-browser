using System.Text.Json;
using Microsoft.AspNetCore.Components.WebAssembly.Http;
using Qc.Data;

namespace Qc.App.Services;

internal sealed record PipelineSource(string Id, string Name, Uri Root);

internal sealed record PipelineBuild(string Id, string Name, string? Package, string? Version, string? Commit);

internal sealed class PipelineSources(HttpClient http)
{
    public async Task<IReadOnlyList<PipelineSource>> ListAsync()
    {
        using var document = await ReadAsync(new Uri(http.BaseAddress!, "pipelines.json"));
        if (document?.RootElement is not { ValueKind: JsonValueKind.Array } entries) return [];

        var sources = new List<PipelineSource>();
        foreach (var item in entries.EnumerateArray())
        {
            if (ReadString(item, "id") is not { } id || ReadString(item, "root") is not { } address
                || !DataRootOptions.TryRoot(address, http.BaseAddress!, out var root))
            {
                continue;
            }

            sources.Add(new PipelineSource(id, ReadString(item, "name") ?? id, root));
        }

        return sources;
    }

    public async Task<PipelineBuild?> BuildAsync(Uri root)
    {
        using var document = await ReadAsync(new Uri(root, "cache/pipeline.json"));
        if (document?.RootElement is not { } item || ReadString(item, "id") is not { } id) return null;

        return new PipelineBuild(id, ReadString(item, "name") ?? id, ReadString(item, "package"),
            ReadString(item, "version"), ReadString(item, "commit"));
    }

    private async Task<JsonDocument?> ReadAsync(Uri uri)
    {
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, uri);
            request.SetBrowserRequestCache(BrowserRequestCache.NoCache);
            using var response = await http.SendAsync(request);
            if (!response.IsSuccessStatusCode) return null;
            await using var stream = await response.Content.ReadAsStreamAsync();
            return await JsonDocument.ParseAsync(stream);
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            // Existing deployments and caches may have neither file.
            return null;
        }
    }

    private static string? ReadString(JsonElement item, string key) =>
        item.ValueKind == JsonValueKind.Object && item.TryGetProperty(key, out var value)
        && value.ValueKind == JsonValueKind.String && value.GetString() is { } text
        && !string.IsNullOrWhiteSpace(text) ? text.Trim() : null;
}
