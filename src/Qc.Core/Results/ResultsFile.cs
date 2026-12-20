using System.Text.Json;
using System.Text.Json.Serialization;
using Qc.Core.Matrix;

namespace Qc.Core.Results;

// Mirrors contraqctor's results format (src/contraqctor/qc/results/_model.py and
// results.schema.json). JSON names are snake_case; see ResultsJson for the options.
// Non-nullable members normalize null to their default: the source-generated deserializer
// assigns every init-only property, so a missing member would otherwise arrive as null.

/// <summary>Contents of a <c>contraqctor_qc/results.json</c> file.</summary>
public sealed record ResultsFile
{
    /// <summary>Version of the results format. Kept as written, so readers can warn about unknown versions.</summary>
    public int FormatVersion { get; init; }

    /// <summary>When the results were written.</summary>
    public DateTimeOffset Created { get; init; }

    /// <summary>Version of contraqctor that wrote the results.</summary>
    public string ContraqctorVersion { get; init => field = value ?? ""; } = "";

    /// <summary>Data contract the results were computed on, if any.</summary>
    public ContractRef? Contract { get; init; }

    /// <summary>Session metadata (base <c>Session</c> fields), if available.</summary>
    public JsonElement? Session { get; init; }

    /// <summary>Rig metadata (base <c>Rig</c> fields), if available.</summary>
    public JsonElement? Rig { get; init; }

    /// <summary>Number of results with each status.</summary>
    public Summary Summary { get; init => field = value ?? new(); } = new();

    /// <summary>The test results.</summary>
    public IReadOnlyList<ResultEntry> Results { get; init => field = value ?? []; } = [];
}

/// <summary>The outcome of a single test.</summary>
public sealed record ResultEntry
{
    /// <summary>Group the suite ran in, or null when ungrouped.</summary>
    public string? Group { get; init; }

    /// <summary>Qualified class path of the test suite.</summary>
    public string Suite { get; init => field = value ?? ""; } = "";

    /// <summary>Name of the test method.</summary>
    public string Test { get; init => field = value ?? ""; } = "";

    /// <summary>Stream the test checked, if known.</summary>
    public StreamRef? Stream { get; init; }

    /// <summary>Outcome of the test.</summary>
    public QcStatus Status { get; init; }

    /// <summary>Message the test reported.</summary>
    public string? Message { get; init; }

    /// <summary>Description of the test.</summary>
    public string? Description { get; init; }

    /// <summary>Scalar values the test measured (number, boolean or null), by name.</summary>
    public IReadOnlyDictionary<string, JsonElement> Metrics { get; init => field = value ?? new Dictionary<string, JsonElement>(); } = new Dictionary<string, JsonElement>();

    /// <summary>Units and expected ranges of the metrics, by metric name.</summary>
    public IReadOnlyDictionary<string, MetricSpec> MetricSpecs { get; init => field = value ?? new Dictionary<string, MetricSpec>(); } = new Dictionary<string, MetricSpec>();

    /// <summary>Tabular values the test produced, as lists of records, by name.</summary>
    public IReadOnlyDictionary<string, IReadOnlyList<IReadOnlyDictionary<string, JsonElement>>> Tables
    {
        get;
        init => field = value ?? new Dictionary<string, IReadOnlyList<IReadOnlyDictionary<string, JsonElement>>>();
    } = new Dictionary<string, IReadOnlyList<IReadOnlyDictionary<string, JsonElement>>>();

    /// <summary>Files the test produced.</summary>
    public IReadOnlyList<Artifact> Artifacts { get; init => field = value ?? []; } = [];

    /// <summary>Any other JSON value the test returned; null when absent or JSON null.</summary>
    public JsonElement? Data { get; init; }

    /// <summary>Details of the exception, when the test errored.</summary>
    public ErrorInfo? Error { get; init; }

    /// <summary>
    /// Key identifying the result across sessions, matching contraqctor's <c>ResultEntry.key</c>:
    /// <c>"{suite short name}.{test} @ {location}"</c>, where the location is the stream path joined
    /// by <c>.</c> (with <c>[*]</c> for dynamic collection instances), or the group
    /// (<c>"ungrouped"</c> when null) if there is no stream.
    /// </summary>
    [JsonIgnore]
    public string Key
    {
        get
        {
            var suiteName = Suite[(Suite.LastIndexOf('.') + 1)..];
            string location;
            if (Stream is not null)
            {
                location = Stream.PathText;
                if (Stream.Instance.Count > 0)
                {
                    location += "[*]";
                }
            }
            else
            {
                location = Group ?? "ungrouped";
            }
            return $"{suiteName}.{Test} @ {location}";
        }
    }
}

/// <summary>Reference to the data stream a result checked.</summary>
public sealed record StreamRef
{
    /// <summary>Names from the dataset root down to the stream.</summary>
    public IReadOnlyList<string> Path { get; init => field = value ?? []; } = [];

    /// <summary>Keys of the dynamic collection instance; empty when not inside one.</summary>
    public IReadOnlyList<string> Instance { get; init => field = value ?? []; } = [];

    /// <summary>The stream path joined by <c>.</c>.</summary>
    [JsonIgnore]
    public string PathText => string.Join('.', Path);
}

/// <summary>Description of a metric: its unit and the range it is expected in.</summary>
public sealed record MetricSpec
{
    public string? Unit { get; init; }
    public double? Min { get; init; }
    public double? Max { get; init; }
}

/// <summary>A file a result produced, stored in the results folder.</summary>
public sealed record Artifact
{
    /// <summary>Name of the artifact within its result.</summary>
    public string Name { get; init => field = value ?? ""; } = "";

    /// <summary>Name of the codec that encoded the artifact.</summary>
    public string Codec { get; init => field = value ?? ""; } = "";

    /// <summary>Media type of the stored file (e.g. <c>image/png</c>).</summary>
    public string MediaType { get; init => field = value ?? ""; } = "";

    /// <summary>Location of the file relative to the results folder, <c>/</c>-separated.</summary>
    public string Path { get; init => field = value ?? ""; } = "";
}

/// <summary>Details of an exception raised while running a test.</summary>
public sealed record ErrorInfo
{
    public string Type { get; init => field = value ?? ""; } = "";
    public string Message { get; init => field = value ?? ""; } = "";
    public string? Traceback { get; init; }
}

/// <summary>Reference to the data contract the results were computed on.</summary>
public sealed record ContractRef
{
    public string Name { get; init => field = value ?? ""; } = "";
    public string? Version { get; init; }
}

/// <summary>Number of results with each status.</summary>
public sealed record Summary
{
    public int Passed { get; init; }
    public int Failed { get; init; }
    public int Warning { get; init; }
    public int Skipped { get; init; }
    public int Error { get; init; }
}
