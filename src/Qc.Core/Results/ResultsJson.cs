using System.Text.Json;
using System.Text.Json.Serialization;
using Qc.Core.Matrix;

namespace Qc.Core.Results;

/// <summary>Reads contraqctor <c>results.json</c> files.</summary>
public static class ResultsJson
{
    /// <summary>The newest format version this reader was written for.</summary>
    public const int SupportedFormatVersion = 1;

    /// <summary>
    /// Parses a <c>results.json</c> document. Unknown fields are ignored and the format version is
    /// kept as written (a newer version does not throw), so callers can warn about it.
    /// </summary>
    /// <exception cref="JsonException">The document is not valid JSON or does not match the format.</exception>
    public static ResultsFile Parse(string json) =>
        JsonSerializer.Deserialize(json, ResultsJsonContext.Default.ResultsFile)
        ?? throw new JsonException("results.json is null.");
}

/// <summary>Maps <see cref="QcStatus"/> to its lowercase JSON name; reading is case-insensitive.</summary>
internal sealed class QcStatusConverter : JsonStringEnumConverter<QcStatus>
{
    public QcStatusConverter() : base(JsonNamingPolicy.SnakeCaseLower, allowIntegerValues: false)
    {
    }
}

[JsonSourceGenerationOptions(
    PropertyNamingPolicy = JsonKnownNamingPolicy.SnakeCaseLower,
    UnmappedMemberHandling = JsonUnmappedMemberHandling.Skip,
    Converters = [typeof(QcStatusConverter)])]
[JsonSerializable(typeof(ResultsFile))]
internal sealed partial class ResultsJsonContext : JsonSerializerContext;
