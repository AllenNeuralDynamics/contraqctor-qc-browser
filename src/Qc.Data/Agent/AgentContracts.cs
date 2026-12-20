using System.Text.Json.Nodes;
using Qc.Core.View;

namespace Qc.Data.Agent;

/// <summary>The matrix view the user sees, which the agent reads and may set (it lives in the page address).</summary>
public interface IAgentView
{
    MatrixQuery Current { get; }

    /// <summary>Shows <paramref name="query"/> on the matrix page.</summary>
    void Show(MatrixQuery query);

    /// <summary>Opens another page (an insight, such as <c>insights/rigs</c> or <c>compare</c>) with the filters of <paramref name="query"/> and <paramref name="parameters"/>.</summary>
    void Open(string path, MatrixQuery query, IReadOnlyList<KeyValuePair<string, string>> parameters);
}

/// <summary>A tool call that failed in a way the model should hear about (it is returned as an error result, not thrown at the user).</summary>
public sealed class AgentToolException(string message) : Exception(message);

public sealed record AgentTool(string Name, string Description, JsonObject InputSchema);

public sealed record PythonResult(bool Ok, JsonNode? Value, string Stdout, string? Error);

/// <summary>A sandbox for short Python (Monty, in the browser). The code sees each input as a variable of that name.</summary>
public interface IPythonSandbox
{
    bool Available { get; }

    Task<PythonResult> RunAsync(string code, IReadOnlyDictionary<string, JsonNode?> inputs, CancellationToken cancellationToken);
}

/// <summary>
/// What the agent's tools returned in this conversation, by name (<c>r1</c>, <c>r2</c>, …), so <c>run_python</c> can
/// work on it. It holds the full data, while the model reads a copy cut to a readable length.
/// </summary>
public sealed class AgentOutputs
{
    /// <summary>The most outputs kept; the oldest go first.</summary>
    public const int MaxKept = 50;

    private readonly Dictionary<string, JsonNode> outputs = new(StringComparer.Ordinal);
    private readonly Queue<string> order = new();
    private int next;

    public IReadOnlyCollection<string> Names => order;

    /// <summary>Keeps a copy of <paramref name="value"/> and returns its name.</summary>
    public string Add(JsonNode value)
    {
        var name = "r" + (++next).ToString(System.Globalization.CultureInfo.InvariantCulture);
        outputs[name] = value.DeepClone();
        order.Enqueue(name);
        while (order.Count > MaxKept) outputs.Remove(order.Dequeue());
        return name;
    }

    public JsonNode? Get(string name) => outputs.GetValueOrDefault(name);

    public void Clear()
    {
        outputs.Clear();
        order.Clear();
        next = 0;
    }
}
