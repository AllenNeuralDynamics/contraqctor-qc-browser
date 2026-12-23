using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;
using Qc.Core.Agent;
using Qc.Core.Insights;
using Qc.Core.View;
using Qc.Data.Cache;
using Qc.Data.Results;

namespace Qc.Data.Agent;

/// <summary>
/// What the agent can do: query the QC cache (read-only), read one session's results, run Python in a sandbox over
/// what it already fetched, set the matrix filters, and open a cross-session view (an insight). Failures are <see cref="AgentToolException"/>s the model can
/// act on.
/// </summary>
public sealed class AgentToolbox
{
    private const string S = "string";
    private const string L = "array of strings";
    private const string B = "boolean";

    private readonly CacheClient cache;
    private readonly ResultsClient results;
    private readonly IAgentView view;
    private readonly IPythonSandbox? sandbox;
    private readonly AgentOutputs outputs;
    private IReadOnlyList<AgentTool>? tools;

    /// <param name="outputs">Where tool outputs are kept for <c>run_python</c>; pass the conversation's to keep them across questions.</param>
    public AgentToolbox(CacheClient cache, ResultsClient results, IAgentView view, IPythonSandbox? sandbox = null, AgentOutputs? outputs = null)
    {
        this.cache = cache;
        this.results = results;
        this.view = view;
        this.sandbox = sandbox is { Available: true } ? sandbox : null;
        this.outputs = outputs ?? new AgentOutputs();
    }

    // ---- definitions ---------------------------------------------------------------------------------------------

    public IReadOnlyList<AgentTool> Tools => tools ??= BuildTools();

    private List<AgentTool> BuildTools()
    {
        var list = new List<AgentTool>
        {
            new("query_cache",
                "Run one read-only DuckDB query (SELECT or WITH) over the views sessions, results and metrics, which hold the latest run of each session. " +
                $"Returns at most {ReadOnlySql.MaxRows} rows, and says when it cut; aggregate in SQL. The rows are saved for run_python.",
                Schema(("sql", S, "the query, e.g. SELECT status, count(*) AS n FROM results GROUP BY status"))),
            new("get_session_results",
                "Read one session's results.json (every result with its message, metrics, tables, data, artifacts and errors, plus the session and rig metadata). Saved for run_python.",
                Schema(("asset_name", S, "the session's asset_name from the sessions view"), ("include_tracebacks", B, "include error tracebacks (long; only when the error message is not enough)"))),
            new("show_view",
                "Set the matrix filters the user sees and open the matrix. Replaces every filter; empty strings and lists mean no filter.",
                Schema(("filters", "object", "the filters"))),
            new("show_insight",
                "Open one of the cross-session views, with the session filters (the same as show_view's; only_failing is ignored): " +
                "rigs (rig health: failing share per rig and week), cofail (checks that fail together), subjects (subject timeline), " +
                "versions (failing share per week by contract version) or compare (2 to 8 sessions side by side, each compared with the first, the reference: give their session_id values in sessions).",
                Schema(("view", S, "rigs, cofail, subjects, versions or compare"), ("filters", "object", "the filters"),
                    ("sessions", L, "for compare: 2 to 8 session_id values, the reference first; else empty"))),
        };
        if (sandbox is not null)
        {
            list.Add(new("run_python",
                "Run short Python in a sandbox (Monty: no network, files or third-party packages; a few seconds). Earlier tool outputs are variables named by their saved_as (e.g. r1) when listed in inputs. " +
                "Returns the value of the last expression and what was printed.",
                Schema(("code", S, "Python code; the value of the last expression is returned"), ("inputs", L, "names of earlier outputs to use, e.g. [\"r1\"]"))));
        }
        return list;
    }

    private static readonly JsonObject Filters = Schema(
        ("range", S, "a date range relative to today: today, 3d (last 3 days), 7d (last week), 30d (last month), or empty for from/to (both empty: all time)"),
        ("from", S, "first session day, YYYY-MM-DD, or empty (ignored when range is set)"),
        ("to", S, "last session day, YYYY-MM-DD, or empty (ignored when range is set)"),
        ("rigs", L, "rig names (rig_name) to keep; empty for all"),
        ("subjects", L, "subject ids (subject_id) to keep; empty for all"),
        ("experimenters", L, "experimenters to keep (a session matches when its experimenter list holds any); empty for all"),
        ("sessions", L, "sessions to keep, each an exact session_id, asset_name or session_name; empty for all"),
        ("contract", S, "contract_version to keep, or empty"),
        ("only_failing", B, "show only rows with a failed or error cell"));

    /// <summary>Every property is required and no others are allowed, so the schema is valid for strict tool use.</summary>
    private static JsonObject Schema(params (string Name, string Type, string Description)[] properties)
    {
        var props = new JsonObject();
        foreach (var (name, type, text) in properties)
        {
            props[name] = type switch
            {
                L => new JsonObject { ["type"] = "array", ["items"] = new JsonObject { ["type"] = "string" }, ["description"] = text },
                "object" => WithDescription((JsonObject)Filters.DeepClone(), text),
                _ => new JsonObject { ["type"] = type, ["description"] = text },
            };
        }
        return new JsonObject
        {
            ["type"] = "object",
            ["properties"] = props,
            ["required"] = new JsonArray(properties.Select(p => (JsonNode?)JsonValue.Create(p.Name)).ToArray()),
            ["additionalProperties"] = false,
        };
    }

    private static JsonObject WithDescription(JsonObject schema, string text)
    {
        schema["description"] = text;
        return schema;
    }

    // ---- execution -----------------------------------------------------------------------------------------------

    public async Task<JsonNode> ExecuteAsync(string name, JsonObject args, CancellationToken ct)
    {
        try
        {
            return name switch
            {
                "query_cache" => await QueryCacheAsync(Str(args, "sql"), ct),
                "get_session_results" => await SessionResultsAsync(Str(args, "asset_name"), Bool(args, "include_tracebacks"), ct),
                "show_view" => await ShowViewAsync(Obj(args, "filters"), ct),
                "show_insight" => await ShowInsightAsync(args, ct),
                "run_python" when sandbox is not null => await RunPythonAsync(Str(args, "code"), StrList(args, "inputs"), ct),
                _ => throw new AgentToolException($"Unknown tool `{name}`."),
            };
        }
        catch (QueryEngineException ex)
        {
            throw new AgentToolException("The query failed: " + ex.Message);
        }
        catch (HttpRequestException ex)
        {
            throw new AgentToolException(ex.Message);
        }
    }

    // ---- query_cache ---------------------------------------------------------------------------------------------

    private async Task<JsonNode> QueryCacheAsync(string sql, CancellationToken ct)
    {
        var check = ReadOnlySql.Check(sql);
        if (!check.Ok) throw new AgentToolException("That query is not allowed: " + check.Problem);

        var rows = await cache.QueryAsync(ReadOnlySql.Wrap(check.Statement!), ct)
                   ?? throw new AgentToolException($"There is no QC cache yet ({cache.ManifestUri} was not found).");

        var truncated = rows.Count > ReadOnlySql.MaxRows;
        var kept = rows.Take(ReadOnlySql.MaxRows).ToList();
        var array = new JsonArray(kept.Select(r => (JsonNode?)Row(r)).ToArray());
        var result = new JsonObject
        {
            ["columns"] = new JsonArray((rows.FirstOrDefault()?.Keys ?? Enumerable.Empty<string>()).Select(k => (JsonNode?)JsonValue.Create(k)).ToArray()),
            ["returned"] = kept.Count,
            ["truncated"] = truncated,
            ["rows"] = array,
        };
        if (truncated) result["note"] = $"Only the first {ReadOnlySql.MaxRows} rows are returned. Aggregate, filter or add ORDER BY and LIMIT in SQL.";
        result["saved_as"] = outputs.Add(array);
        return result;
    }

    private static JsonObject Row(Dictionary<string, object?> row)
    {
        var obj = new JsonObject();
        foreach (var (key, value) in row) obj[key] = Node(value);
        return obj;
    }

    private static JsonNode? Node(object? value) => value switch
    {
        null => null,
        double d when !double.IsFinite(d) => d.ToString(CultureInfo.InvariantCulture),
        double d => d,
        long l => l,
        bool b => b,
        string s => s,
        IEnumerable<object?> list => new JsonArray(list.Select(Node).ToArray()),
        _ => Convert.ToString(value, CultureInfo.InvariantCulture),
    };

    // ---- get_session_results -------------------------------------------------------------------------------------

    private async Task<JsonNode> SessionResultsAsync(string assetName, bool tracebacks, CancellationToken ct)
    {
        // one folder name: what RelativePath accepts as a segment, and no separator
        if (assetName.Trim().Length == 0 || assetName is "." or ".." || assetName.Contains('/') || assetName.Contains('\\'))
            throw new AgentToolException($"`{assetName}` is not an asset name: use asset_name from the sessions view.");

        JsonNode? json;
        try
        {
            // the folder is the cache's location of the session; without one, the asset name
            var location = await cache.LocationAsync(assetName, ct);
            json = await results.GetJsonAsync(assetName, location, ct);
        }
        catch (JsonException ex)
        {
            throw new AgentToolException($"The results of {assetName} are not valid JSON: {ex.Message}");
        }
        catch (InvalidDataException ex)
        {
            throw new AgentToolException($"The results folder of {assetName} is not valid: {ex.Message}");
        }
        if (json is not JsonObject file) throw new AgentToolException($"The results of {assetName} are not a JSON object.");

        if (!tracebacks && file["results"] is JsonArray entries)
        {
            foreach (var entry in entries.OfType<JsonObject>())
                if (entry["error"] is JsonObject error) error.Remove("traceback");
        }
        file["saved_as"] = outputs.Add(file.DeepClone());
        return file;
    }

    // ---- show_view -----------------------------------------------------------------------------------------------

    private async Task<JsonNode> ShowViewAsync(JsonObject filters, CancellationToken ct)
    {
        var (query, warnings) = await QueryFromAsync(filters, ct);
        view.Show(query);
        return Shown(query.ToQueryString(), warnings);
    }

    private static JsonObject Shown(string address, List<string> warnings)
    {
        var result = new JsonObject { ["ok"] = true, ["view"] = address };
        if (warnings.Count > 0) result["warnings"] = new JsonArray(warnings.Select(w => (JsonNode?)JsonValue.Create(w)).ToArray());
        return result;
    }

    // ---- show_insight --------------------------------------------------------------------------------------------

    /// <summary>The views <c>show_insight</c> opens, by name, and their routes.</summary>
    public static IReadOnlyDictionary<string, string> InsightRoutes { get; } = new Dictionary<string, string>(StringComparer.Ordinal)
    {
        ["rigs"] = "insights/rigs",
        ["cofail"] = "insights/cofail",
        ["subjects"] = "insights/subjects",
        ["versions"] = "insights/versions",
        ["compare"] = "compare",
    };

    private async Task<JsonNode> ShowInsightAsync(JsonObject args, CancellationToken ct)
    {
        var name = Str(args, "view").Trim();
        if (!InsightRoutes.TryGetValue(name, out var path))
            throw new AgentToolException($"`view` must be one of {string.Join(", ", InsightRoutes.Keys)} (it was `{name}`).");
        var (query, warnings) = await QueryFromAsync(Obj(args, "filters"), ct);
        query = query with { OnlyFailing = false, Expanded = [], Collapsed = [] };

        var parameters = new List<KeyValuePair<string, string>>();
        if (name == "compare")
        {
            // `sessions`, the reference first; a call in the older shape gives `a` (the reference) and `b`
            var ids = args.ContainsKey("sessions")
                ? Values(args, "sessions")
                : new[] { "a", "b" }.Where(args.ContainsKey).Select(k => Str(args, k, allowEmpty: true).Trim()).Where(s => s.Length > 0).Distinct().ToList();
            if (ids.Count is < CompareSelection.Fewest or > CompareSelection.Most)
                throw new AgentToolException($"compare needs {CompareSelection.Fewest} to {CompareSelection.Most} different session_id values in `sessions`, the reference first (it got {ids.Count}).");
            var known = (await cache.FacetsAsync(ct)).Sessions;
            foreach (var id in ids.Where(id => !known.Any(v => v.Value == id && v.SessionId == id)))
                warnings.Add($"No session in the cache has session_id `{id}`.");
            parameters.AddRange(CompareSelection.Of(ids).Parameters());
            // the compare page shows the sessions named, whatever the filters
            query = MatrixQuery.Default;
        }

        view.Open(path, query, parameters);
        return Shown(path + query.ToQueryString(parameters), warnings);
    }

    private async Task<(MatrixQuery Query, List<string> Warnings)> QueryFromAsync(JsonObject filters, CancellationToken ct)
    {
        var from = Day(filters, "from");
        var to = Day(filters, "to");
        var rigs = Values(filters, "rigs");
        var subjects = Values(filters, "subjects");
        // added later than the others: a call without them means no such filter
        var experimenters = filters.ContainsKey("experimenters") ? Values(filters, "experimenters") : [];
        var sessions = filters.ContainsKey("sessions") ? Values(filters, "sessions") : [];
        var rangeText = filters.ContainsKey("range") ? Str(filters, "range", allowEmpty: true).Trim() : "";
        var range = rangeText.Length == 0
            ? DateRange.All
            : DateRanges.Parse(rangeText) ?? throw new AgentToolException($"`range` must be today, 3d, 7d, 30d or empty (it was `{rangeText}`).");
        var contract = Str(filters, "contract", allowEmpty: true).Trim();
        var failing = Bool(filters, "only_failing");
        if (from is { } f && to is { } t && f > t) throw new AgentToolException("`from` is after `to`.");

        var current = view.Current;
        var query = current with
        {
            Range = range,
            From = range == DateRange.All ? from : null,
            To = range == DateRange.All ? to : null,
            Rigs = rigs,
            Subjects = subjects,
            Experimenters = experimenters,
            Sessions = sessions,
            Contract = contract.Length == 0 ? null : contract,
            OnlyFailing = failing,
            Page = 0,
        };

        var warnings = new List<string>();
        var facets = await cache.FacetsAsync(ct);
        void Check(IEnumerable<string> values, IReadOnlyList<string> known, string what)
        {
            foreach (var v in values.Where(v => !known.Contains(v, StringComparer.Ordinal)))
                warnings.Add($"No session in the cache has {what} `{v}`.");
        }
        Check(rigs, facets.Rigs.Select(v => v.Value).ToList(), "rig_name");
        Check(subjects, facets.Subjects.Select(v => v.Value).ToList(), "subject_id");
        Check(experimenters, facets.Experimenters.Select(v => v.Value).ToList(), "experimenter");
        Check(sessions, facets.Sessions.Select(v => v.Value).ToList(), "session_id, asset_name or session_name");
        Check(query.Contract is { } c ? [c] : [], facets.ContractVersions, "contract_version");

        return (query, warnings);
    }

    private static List<string> Values(JsonObject args, string key) =>
        StrList(args, key).Select(s => s.Trim()).Where(s => s.Length > 0).Distinct().ToList();

    private static DateOnly? Day(JsonObject args, string key)
    {
        var text = Str(args, key, allowEmpty: true).Trim();
        if (text.Length == 0) return null;
        return DateOnly.TryParseExact(text, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var day)
            ? day
            : throw new AgentToolException($"`{key}` must be a date as YYYY-MM-DD, or empty (it was `{text}`).");
    }

    // ---- run_python ----------------------------------------------------------------------------------------------

    private async Task<JsonNode> RunPythonAsync(string code, List<string> names, CancellationToken ct)
    {
        var inputs = new Dictionary<string, JsonNode?>(StringComparer.Ordinal);
        foreach (var name in names.Distinct())
        {
            inputs[name] = outputs.Get(name)?.DeepClone() ?? throw new AgentToolException(
                $"There is no saved output `{name}`." + (outputs.Names.Count == 0 ? " Nothing is saved yet." : $" Saved: {string.Join(", ", outputs.Names)}."));
        }

        var run = await sandbox!.RunAsync(code, inputs, ct);
        var result = new JsonObject { ["ok"] = run.Ok, ["stdout"] = run.Stdout };
        if (run.Value is not null) result["value"] = run.Value.DeepClone();
        if (run.Error is not null) result["error"] = run.Error;
        if (run.Ok && run.Value is not null) result["saved_as"] = outputs.Add(run.Value);
        return result;
    }

    // ---- arguments -----------------------------------------------------------------------------------------------

    private static string Str(JsonObject args, string key, bool allowEmpty = false)
    {
        if (args[key] is JsonValue v && v.TryGetValue<string>(out var s) && (allowEmpty || s.Trim().Length > 0)) return s;
        throw new AgentToolException($"Argument `{key}` must be {(allowEmpty ? "a string" : "a non-empty string")}.");
    }

    private static bool Bool(JsonObject args, string key)
    {
        if (args[key] is JsonValue v && v.TryGetValue<bool>(out var b)) return b;
        throw new AgentToolException($"Argument `{key}` must be true or false.");
    }

    private static JsonObject Obj(JsonObject args, string key) =>
        args[key] as JsonObject ?? throw new AgentToolException($"Argument `{key}` must be an object.");

    private static List<string> StrList(JsonObject args, string key)
    {
        if (args[key] is JsonArray array && array.All(x => x is JsonValue v && v.TryGetValue<string>(out _)))
            return array.Select(x => x!.GetValue<string>()).ToList();
        throw new AgentToolException($"Argument `{key}` must be a list of strings.");
    }

    // ---- formatting ----------------------------------------------------------------------------------------------

    /// <summary>A tool result as the text the model reads: compact JSON, cut with a note if it is very long.</summary>
    public static string ToResultText(JsonNode result, int maxChars = 20_000)
    {
        var text = result.ToJsonString(new JsonSerializerOptions { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping });
        return text.Length <= maxChars
            ? text
            : text[..maxChars] + $"… [cut: {(text.Length - maxChars).ToString("N0", CultureInfo.InvariantCulture)} more characters; the full output is saved for run_python]";
    }
}
