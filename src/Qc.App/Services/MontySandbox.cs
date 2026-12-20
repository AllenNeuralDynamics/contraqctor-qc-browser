using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.JSInterop;
using Qc.Data.Agent;

namespace Qc.App.Services;

/// <summary>
/// Runs the chat's Python in Monty, a sandbox in a Web Worker (adapted from catalog-browser). The code sees its
/// named inputs and nothing else: no network, files or page. Time and memory are capped by Monty itself. Present
/// only when scripts/vendor-monty.mjs has put the runtime in place.
/// </summary>
public sealed class MontySandbox(IJSRuntime js) : IPythonSandbox
{
    private const int Seconds = 5;
    private const long MaxMemory = 64_000_000;

    public bool Available { get; private set; }

    /// <summary>Looks for the vendored runtime; the chat offers run_python only if it is there.</summary>
    public async Task CheckAsync()
    {
        try
        {
            Available = await js.InvokeAsync<bool>("qcMonty.available");
        }
        catch (JSException)
        {
            Available = false;
        }
    }

    public async Task<PythonResult> RunAsync(string code, IReadOnlyDictionary<string, JsonNode?> inputs, CancellationToken cancellationToken)
    {
        var inputsJson = new JsonObject(inputs.Select(p => KeyValuePair.Create(p.Key, p.Value?.DeepClone())))
            .ToJsonString(new JsonSerializerOptions { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping });
        var reply = await js.InvokeAsync<string>("qcMonty.run", cancellationToken, code, inputsJson, new { seconds = Seconds, maxMemory = MaxMemory });

        var json = JsonNode.Parse(reply)!.AsObject();
        var ok = (bool?)json["ok"] == true;
        var stdout = (string?)json["stdout"] ?? "";
        if (!ok) return new PythonResult(false, null, stdout, (string?)json["error"] ?? "The Python code failed.");

        var value = json["valueJson"] is JsonValue v && v.TryGetValue<string>(out var text) ? JsonNode.Parse(text) : null;
        return new PythonResult(true, value, stdout, null);
    }
}
