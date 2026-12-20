using System.Globalization;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using Qc.Core.Matrix;

namespace Qc.Core.Results;

/// <summary>The results of one group, by suite.</summary>
/// <param name="Group">The group, or <see cref="ResultDisplay.NoGroup"/>.</param>
/// <param name="Summary">Number of the group's results with each status.</param>
public sealed record ResultSection(string Group, IReadOnlyList<SuiteSection> Suites, Summary Summary);

/// <summary>The results of one suite within a group, in the order they ran.</summary>
public sealed record SuiteSection(string Suite, IReadOnlyList<ResultEntry> Results);

/// <summary>
/// One row of the session page: a result, or several results of the same check with the same status and message that
/// differ only in their instance (shown once, "×N"). Entries are in the order they ran.
/// </summary>
public sealed record ResultRow(IReadOnlyList<ResultEntry> Entries)
{
    /// <summary>The first result, which the row's status, check and message are taken from.</summary>
    public ResultEntry First => Entries[0];

    /// <summary>Number of results in the row.</summary>
    public int Count => Entries.Count;

    /// <summary>The instance of each result (<c>/</c>-joined), empty when it has none.</summary>
    public IReadOnlyList<string> Instances => Entries.Select(ResultDisplay.Instance).ToList();
}

/// <summary>
/// One entry of a group on the session page: a single row, or several problem rows of different checks with the same
/// status and the identical message, shown once as "N checks". Rows are in the order they ran.
/// </summary>
public sealed record ResultBlock(IReadOnlyList<ResultRow> Rows)
{
    /// <summary>The first row, which the block's status and message are taken from.</summary>
    public ResultRow First => Rows[0];

    /// <summary>Several checks are merged into this block.</summary>
    public bool Merged => Rows.Count > 1;
}

/// <summary>A metric of a result with its spec.</summary>
/// <param name="Value">The value as text: a number, <c>true</c>/<c>false</c>, or <c>–</c> when there is none.</param>
/// <param name="OutOfRange">The value is below <paramref name="Min"/> or above <paramref name="Max"/>.</param>
public sealed record MetricRow(string Name, string Value, string? Unit, double? Min, double? Max, bool OutOfRange);

/// <summary>How an artifact is shown, from its media type.</summary>
public enum ArtifactKind
{
    /// <summary>An inline image.</summary>
    Image,

    /// <summary>A video player.</summary>
    Video,

    /// <summary>A sandboxed frame without scripts.</summary>
    Html,

    /// <summary>The file's text (plain text or JSON), capped.</summary>
    Text,

    /// <summary>The file as a table, capped in rows.</summary>
    Csv,

    /// <summary>A download link.</summary>
    Download,
}

/// <summary>Text of a file to show, and whether it was cut at the size limit.</summary>
public sealed record TextPreview(string Text, bool Truncated);

/// <summary>A CSV file read as a table.</summary>
/// <param name="Truncated">The file has more rows than were read.</param>
public sealed record CsvTable(IReadOnlyList<string> Header, IReadOnlyList<IReadOnlyList<string>> Rows, bool Truncated);

/// <summary>What the session page header shows of a results file.</summary>
/// <param name="Contract">The contract name and version; null when the results have no contract.</param>
public sealed record SessionHeader(string? Subject, string? SessionName, string? Rig, DateTimeOffset? Date, string? Contract);

/// <summary>Arranges a session's results for display.</summary>
public static class ResultDisplay
{
    /// <summary>Name shown for results without a group; such results come last.</summary>
    public const string NoGroup = "(no group)";

    /// <summary>A group as people read it (<see cref="Readable.Group"/>); "No group" for <see cref="NoGroup"/>.</summary>
    public static string GroupName(string group) => group == NoGroup ? "No group" : Readable.Group(group);

    /// <summary>Largest text artifact shown, in bytes (200 KB).</summary>
    public const int TextLimit = 200 * 1024;

    /// <summary>Most CSV rows shown.</summary>
    public const int CsvRowLimit = 500;

    /// <summary>Largest CSV artifact read, in bytes (2 MB); the rows past it are not shown.</summary>
    public const int CsvByteLimit = 2 * 1024 * 1024;

    private static readonly JsonWriterOptions Compact = new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    private static readonly JsonWriterOptions Indented = new()
    {
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
        Indented = true,
        NewLine = "\n",
    };

    /// <summary>
    /// The sections with only the results worth a look: passed and skipped results are left out (skipped carry no
    /// signal), except those with the key <paramref name="keep"/>. Suites and groups left empty are dropped; each group
    /// keeps the counts of all its results.
    /// </summary>
    public static IReadOnlyList<ResultSection> WithoutPassed(IReadOnlyList<ResultSection> sections, string? keep = null) =>
        sections
            .Select(section => section with
            {
                Suites = section.Suites
                    .Select(suite => suite with { Results = suite.Results.Where(r => Shown(r, keep)).ToList() })
                    .Where(suite => suite.Results.Count > 0)
                    .ToList(),
            })
            .Where(section => section.Suites.Count > 0)
            .ToList();

    /// <summary>How many passed and skipped results <see cref="WithoutPassed"/> leaves out.</summary>
    public static (int Passed, int Skipped) Hidden(IReadOnlyList<ResultEntry> results, string? keep = null) =>
        (results.Count(r => r.Status == QcStatus.Passed && !Shown(r, keep)),
         results.Count(r => r.Status == QcStatus.Skipped && !Shown(r, keep)));

    private static bool Shown(ResultEntry result, string? keep) =>
        result.Status is not (QcStatus.Passed or QcStatus.Skipped) || (keep is not null && result.Key == keep);

    /// <summary>The results by group, then suite, each in the order they first ran; ungrouped results last.</summary>
    public static IReadOnlyList<ResultSection> Sections(IReadOnlyList<ResultEntry> results) =>
        results
            .GroupBy(r => string.IsNullOrEmpty(r.Group) ? NoGroup : r.Group, StringComparer.Ordinal)
            .OrderBy(g => g.Key == NoGroup ? 1 : 0)
            .Select(g => new ResultSection(
                g.Key,
                g.GroupBy(r => r.Suite, StringComparer.Ordinal).Select(s => new SuiteSection(s.Key, s.ToList())).ToList(),
                Count(g)))
            .ToList();

    /// <summary>Number of results with each status.</summary>
    public static Summary Count(IEnumerable<ResultEntry> results)
    {
        var list = results.ToList();
        int Of(QcStatus status) => list.Count(r => r.Status == status);
        return new Summary
        {
            Passed = Of(QcStatus.Passed),
            Failed = Of(QcStatus.Failed),
            Warning = Of(QcStatus.Warning),
            Skipped = Of(QcStatus.Skipped),
            Error = Of(QcStatus.Error),
        };
    }

    /// <summary>
    /// The rows of a group: its results in the order of its suites, where results of the same check (key) with the same
    /// status and message, differing only in instance, are one row.
    /// </summary>
    public static IReadOnlyList<ResultRow> Rows(ResultSection section)
    {
        var rows = new List<List<ResultEntry>>();
        var byCheck = new Dictionary<(string Key, QcStatus Status, string Message), List<ResultEntry>>();
        foreach (var entry in section.Suites.SelectMany(s => s.Results))
        {
            var id = (entry.Key, entry.Status, (entry.Message ?? "").Trim());
            if (Instance(entry).Length > 0 && byCheck.TryGetValue(id, out var row) && row.All(r => Instance(r) != Instance(entry)))
            {
                row.Add(entry);
                continue;
            }
            var created = new List<ResultEntry> { entry };
            rows.Add(created);
            if (Instance(entry).Length > 0) byCheck.TryAdd(id, created);
        }
        return rows.Select(r => new ResultRow(r)).ToList();
    }

    /// <summary>
    /// The blocks of a group: its <see cref="Rows"/>, where problem rows (failed, error, warning) of different checks with
    /// the same status and the identical, non-empty message are one block, placed where the first of them ran.
    /// </summary>
    public static IReadOnlyList<ResultBlock> Blocks(ResultSection section)
    {
        var blocks = new List<List<ResultRow>>();
        var byMessage = new Dictionary<(QcStatus Status, string Message), List<ResultRow>>();
        foreach (var row in Rows(section))
        {
            var message = (row.First.Message ?? "").Trim();
            var problem = row.First.Status is QcStatus.Failed or QcStatus.Error or QcStatus.Warning;
            var id = (row.First.Status, message);
            if (problem && message.Length > 0 && byMessage.TryGetValue(id, out var block) && block.All(r => r.First.Key != row.First.Key))
            {
                block.Add(row);
                continue;
            }
            var created = new List<ResultRow> { row };
            blocks.Add(created);
            if (problem && message.Length > 0) byMessage.TryAdd(id, created);
        }
        return blocks.Select(b => new ResultBlock(b)).ToList();
    }

    /// <summary>The instance of a result, <c>/</c>-joined; empty when it has none.</summary>
    public static string Instance(ResultEntry entry) =>
        entry.Stream is { Instance.Count: > 0 } stream ? string.Join("/", stream.Instance) : "";

    /// <summary>
    /// Whether a row starts open: the result asked for (<paramref name="highlighted"/>), or the only row with a problem
    /// (failed, error or warning) on the page, since there is nothing else to scan.
    /// </summary>
    public static bool OpenByDefault(QcStatus status, bool highlighted, int problemRows) =>
        highlighted || (problemRows == 1 && status is not (QcStatus.Passed or QcStatus.Skipped));

    /// <summary>The metrics of a result in the order written, then specs without a value.</summary>
    public static IReadOnlyList<MetricRow> MetricRows(ResultEntry entry)
    {
        var rows = new List<MetricRow>();
        foreach (var (name, value) in entry.Metrics)
        {
            var spec = entry.MetricSpecs.GetValueOrDefault(name);
            double? number = value.ValueKind == JsonValueKind.Number ? value.GetDouble() : null;
            var outOfRange = number is { } v && ((spec?.Min is { } min && v < min) || (spec?.Max is { } max && v > max));
            rows.Add(new MetricRow(name, MetricText(value), spec?.Unit, spec?.Min, spec?.Max, outOfRange));
        }
        foreach (var (name, spec) in entry.MetricSpecs)
        {
            if (!entry.Metrics.ContainsKey(name)) rows.Add(new MetricRow(name, "–", spec.Unit, spec.Min, spec.Max, false));
        }
        return rows;
    }

    /// <summary>A number as shown: up to ten significant digits, invariant culture.</summary>
    public static string Number(double value) => value.ToString("G10", CultureInfo.InvariantCulture);

    /// <summary>How an artifact with <paramref name="mediaType"/> is shown (parameters such as <c>charset</c> are ignored).</summary>
    public static ArtifactKind Kind(string mediaType)
    {
        var type = mediaType.Split(';')[0].Trim().ToLowerInvariant();
        if (type.StartsWith("image/", StringComparison.Ordinal)) return ArtifactKind.Image;
        if (type.StartsWith("video/", StringComparison.Ordinal)) return ArtifactKind.Video;
        return type switch
        {
            "text/html" => ArtifactKind.Html,
            "text/csv" => ArtifactKind.Csv,
            "text/plain" or "application/json" => ArtifactKind.Text,
            _ when type.EndsWith("+json", StringComparison.Ordinal) => ArtifactKind.Text,
            _ => ArtifactKind.Download,
        };
    }

    /// <summary>The columns of a table: every key of its records, in order of first appearance.</summary>
    public static IReadOnlyList<string> Columns(IReadOnlyList<IReadOnlyDictionary<string, JsonElement>> table) =>
        table.SelectMany(r => r.Keys).Distinct(StringComparer.Ordinal).ToList();

    /// <summary>A JSON value as a table cell: strings as they are, null as empty, anything else as compact JSON.</summary>
    public static string Cell(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.String => value.GetString() ?? "",
        JsonValueKind.Null or JsonValueKind.Undefined => "",
        _ => Write(value, Compact),
    };

    /// <summary>A JSON value as indented JSON.</summary>
    public static string Json(JsonElement value) => Write(value, Indented);

    /// <summary>
    /// The text of a file, cut at <paramref name="limit"/> bytes. A complete JSON file (by media type) that
    /// parses is indented.
    /// </summary>
    /// <param name="bytes">The file, or its first bytes (at least <paramref name="limit"/> + 1 to tell that it is longer).</param>
    public static TextPreview Text(ReadOnlySpan<byte> bytes, string mediaType, int limit = TextLimit)
    {
        var truncated = bytes.Length > limit;
        var text = Encoding.UTF8.GetString(truncated ? bytes[..limit] : bytes);
        if (!truncated && IsJson(mediaType))
        {
            try
            {
                using var document = JsonDocument.Parse(text);
                text = Json(document.RootElement);
            }
            catch (JsonException)
            {
                // shown as written
            }
        }
        return new TextPreview(text, truncated);
    }

    /// <summary>
    /// Reads CSV text (RFC 4180: quoted fields may hold commas, quotes and line breaks): the first record is
    /// the header, then at most <paramref name="maxRows"/> rows.
    /// </summary>
    public static CsvTable Csv(string text, int maxRows = CsvRowLimit)
    {
        var records = new List<IReadOnlyList<string>>();
        var truncated = false;
        var fields = new List<string>();
        var field = new StringBuilder();
        var quoted = false;
        var started = false;

        bool EndRecord()
        {
            fields.Add(field.ToString());
            field.Clear();
            if (records.Count > maxRows)
            {
                truncated = true;
                return false;
            }
            records.Add(fields);
            fields = [];
            started = false;
            return true;
        }

        for (var i = 0; i < text.Length; i++)
        {
            var c = text[i];
            if (quoted)
            {
                if (c != '"') field.Append(c);
                else if (i + 1 < text.Length && text[i + 1] == '"') { field.Append('"'); i++; }
                else quoted = false;
                continue;
            }

            switch (c)
            {
                case '"': quoted = true; started = true; break;
                case ',': fields.Add(field.ToString()); field.Clear(); started = true; break;
                case '\r': break;
                case '\n':
                    if (!EndRecord()) return Table(records, true);
                    break;
                default: field.Append(c); started = true; break;
            }
        }
        if (started || field.Length > 0 || fields.Count > 0) EndRecord();
        return Table(records, truncated);

        static CsvTable Table(List<IReadOnlyList<string>> records, bool truncated) =>
            records.Count == 0 ? new CsvTable([], [], truncated) : new CsvTable(records[0], records.Skip(1).ToList(), truncated);
    }

    /// <summary>The subject, session name, rig, date and contract of a results file, where it has them.</summary>
    public static SessionHeader Header(ResultsFile file)
    {
        string? Field(JsonElement? element, string name) =>
            element is { ValueKind: JsonValueKind.Object } e && e.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.String
                ? value.GetString()
                : null;

        DateTimeOffset? date = DateTimeOffset.TryParse(Field(file.Session, "date"), CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out var d)
            ? d
            : null;
        var contract = file.Contract is { } c && c.Name.Length > 0 ? (c.Version is { } v ? $"{c.Name} {v}" : c.Name) : null;
        return new SessionHeader(Field(file.Session, "subject"), Field(file.Session, "session_name"), Field(file.Rig, "rig_name"), date, contract);
    }

    private static bool IsJson(string mediaType)
    {
        var type = mediaType.Split(';')[0].Trim().ToLowerInvariant();
        return type == "application/json" || type.EndsWith("+json", StringComparison.Ordinal);
    }

    private static string MetricText(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Number => Number(value.GetDouble()),
        JsonValueKind.True => "true",
        JsonValueKind.False => "false",
        JsonValueKind.Null or JsonValueKind.Undefined => "–",
        JsonValueKind.String => value.GetString() ?? "–",
        _ => Write(value, Compact),
    };

    private static string Write(JsonElement value, JsonWriterOptions options)
    {
        using var stream = new MemoryStream();
        using (var writer = new Utf8JsonWriter(stream, options))
        {
            value.WriteTo(writer);
        }
        return Encoding.UTF8.GetString(stream.ToArray());
    }
}
