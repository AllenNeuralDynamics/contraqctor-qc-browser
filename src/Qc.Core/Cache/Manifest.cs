using System.Globalization;
using System.Text.Json;

namespace Qc.Core.Cache;

// Mirrors contraqctor's cache manifest (src/contraqctor/qc/results/_cache.py, docs/qc-results.md):
// {"format_version": 1, "tables": {"sessions": [...], "results": [...], "metrics": [...]},
//  "updated": iso, "retired": [{"path", "retired"}], ...}. Part paths are relative to the cache
// folder and /-separated. "retired" and unknown keys are ignored: retired parts are never read.

/// <summary>The <c>manifest.json</c> of a QC results cache.</summary>
/// <param name="FormatVersion">Version of the cache format, kept as written.</param>
/// <param name="Tables">
/// Part paths of each table, relative to the cache folder. Always holds <c>sessions</c>,
/// <c>results</c> and <c>metrics</c> (empty when the manifest does not list them).
/// </param>
/// <param name="Updated">When the manifest was last written; null for a new cache.</param>
public sealed record Manifest(int FormatVersion, IReadOnlyDictionary<string, IReadOnlyList<string>> Tables, DateTimeOffset? Updated);

/// <summary>Reads cache manifests.</summary>
public static class ManifestJson
{
    /// <summary>The cache format version this reader understands.</summary>
    public const int SupportedFormatVersion = 1;

    /// <summary>The tables of the cache.</summary>
    public static readonly IReadOnlyList<string> TableNames = ["sessions", "results", "metrics"];

    /// <summary>
    /// Parses a manifest. Unknown keys and <c>retired</c> are ignored; the format version is kept as
    /// written, so callers decide what to do with a newer one.
    /// </summary>
    /// <exception cref="JsonException">The text is not JSON or not a manifest.</exception>
    public static Manifest Parse(string json)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        if (root.ValueKind != JsonValueKind.Object)
        {
            throw new JsonException("The cache manifest is not a JSON object.");
        }

        if (!root.TryGetProperty("format_version", out var version) || version.ValueKind != JsonValueKind.Number
            || !version.TryGetInt32(out var formatVersion))
        {
            throw new JsonException("The cache manifest has no integer format_version.");
        }

        var tables = new Dictionary<string, IReadOnlyList<string>>(StringComparer.Ordinal);
        if (root.TryGetProperty("tables", out var tablesElement) && tablesElement.ValueKind == JsonValueKind.Object)
        {
            foreach (var table in tablesElement.EnumerateObject())
            {
                if (table.Value.ValueKind != JsonValueKind.Array)
                {
                    throw new JsonException($"The cache manifest lists table '{table.Name}' as {table.Value.ValueKind}, not an array.");
                }

                tables[table.Name] = table.Value.EnumerateArray()
                    .Select(part => part.ValueKind == JsonValueKind.String
                        ? part.GetString()!
                        : throw new JsonException($"The cache manifest lists a part of '{table.Name}' that is not a string."))
                    .ToList();
            }
        }

        foreach (var name in TableNames)
        {
            tables.TryAdd(name, []);
        }

        DateTimeOffset? updated = null;
        // informational only: an unreadable time is left out rather than failing the whole cache
        if (root.TryGetProperty("updated", out var updatedElement) && updatedElement.ValueKind == JsonValueKind.String
            && DateTimeOffset.TryParse(updatedElement.GetString(), CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out var parsed))
        {
            updated = parsed;
        }

        return new Manifest(formatVersion, tables, updated);
    }
}
