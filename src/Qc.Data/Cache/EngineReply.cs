using System.Text.Json;

namespace Qc.Data.Cache;

/// <summary>
/// Reads the replies of <c>wwwroot/js/duckdb-bridge.js</c>: <c>{"ok": true, "columns": [...], "rows": [[...], ...]}</c>
/// or <c>{"ok": false, "error": "..."}</c>.
/// </summary>
public static class EngineReply
{
    /// <summary>The rows of a reply, each keyed by column name.</summary>
    /// <remarks>
    /// Integral numbers become <see cref="long"/>, other numbers <see cref="double"/>, strings
    /// <see cref="string"/>, booleans <see cref="bool"/>, arrays (list columns) a <see cref="List{T}"/> of such values;
    /// anything else is kept as its JSON text.
    /// </remarks>
    /// <exception cref="QueryEngineException">The reply reports an error.</exception>
    public static IReadOnlyList<Dictionary<string, object?>> Parse(string reply)
    {
        using var document = JsonDocument.Parse(reply);
        var root = document.RootElement;
        if (!root.TryGetProperty("ok", out var ok) || ok.ValueKind != JsonValueKind.True)
        {
            var error = root.TryGetProperty("error", out var e) && e.ValueKind == JsonValueKind.String
                ? e.GetString()!
                : "The query failed.";
            throw new QueryEngineException(Explain(error));
        }

        var columns = root.GetProperty("columns").EnumerateArray().Select(c => c.GetString() ?? "").ToList();
        var rows = new List<Dictionary<string, object?>>();
        foreach (var row in root.GetProperty("rows").EnumerateArray())
        {
            var values = new Dictionary<string, object?>(columns.Count, StringComparer.Ordinal);
            var i = 0;
            foreach (var value in row.EnumerateArray())
            {
                if (i < columns.Count) values[columns[i]] = Value(value);
                i++;
            }
            rows.Add(values);
        }
        return rows;
    }

    private static object? Value(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Null or JsonValueKind.Undefined => null,
        JsonValueKind.String => value.GetString(),
        JsonValueKind.True => true,
        JsonValueKind.False => false,
        JsonValueKind.Number => value.TryGetInt64(out var l) ? (object)l : value.GetDouble(),
        JsonValueKind.Array => value.EnumerateArray().Select(Value).ToList(),
        _ => value.GetRawText(),
    };

    /// <summary>Browsers report a blocked cross-origin read as an opaque failure; say what is likely behind it.</summary>
    private static string Explain(string error) =>
        error.Contains("fetch", StringComparison.OrdinalIgnoreCase) || error.Contains("NetworkError", StringComparison.OrdinalIgnoreCase)
            ? error + " (The data root must allow cross-origin GET, HEAD and Range requests (CORS).)"
            : error;
}
