using Microsoft.JSInterop;
using Qc.Core.Agent;
using Qc.Core.View;
using Qc.Data.Agent;
using Qc.Data.Cache;
using Qc.Data.Results;

namespace Qc.App.Services;

/// <summary>The chat's view of the matrix: the filters in the page address, kept by <see cref="AppState"/>.</summary>
public sealed class AppView(AppState state) : IAgentView
{
    public MatrixQuery Current => state.Query;

    public void Show(MatrixQuery query) => state.Show(query);

    public void Open(string path, MatrixQuery query, IReadOnlyList<KeyValuePair<string, string>> parameters) =>
        state.ShowAt(path, query, false, parameters.Select(p => (p.Key, p.Value)).ToArray());
}

public sealed class AgentTurn(string question)
{
    public string Question { get; } = question;

    public AgentTranscript Transcript { get; } = new();

    public bool Running { get; set; } = true;

    public bool Stopped { get; set; }
}

public sealed record StoredAgentSettings(string? Key, string? Model, bool Remember);

/// <summary>
/// Owns the chat and its settings (adapted from catalog-browser). The Anthropic key lives in memory and in
/// sessionStorage, or in localStorage when the user asks to remember it on this device, and is only ever sent
/// to the Anthropic API.
/// </summary>
public sealed class AgentService(AppState state, CacheClient cache, ResultsClient results, IJSRuntime js, MontySandbox sandbox)
{
    private readonly AppView view = new(state);
    private readonly AgentOutputs outputs = new();
    private CancellationTokenSource? cts;
    private bool loaded;

    public event Action? Changed;

    public bool PanelOpen { get; private set; }

    public string Model { get; private set; } = AgentOptions.Sonnet;

    public string? ApiKey { get; private set; }

    /// <summary>Whether the key is kept in localStorage (across visits) rather than sessionStorage (this tab).</summary>
    public bool RememberKey { get; private set; }

    public bool Running { get; private set; }

    public List<AgentTurn> Turns { get; } = [];

    public bool CanRun => !string.IsNullOrWhiteSpace(ApiKey);

    /// <summary>Set by <see cref="OpenSettings"/>; the panel shows its settings and clears it.</summary>
    public bool SettingsRequested { get; set; }

    public static string ModelLabel(string model) => model switch
    {
        AgentOptions.Haiku => "Haiku 5.5",
        _ => "Sonnet 5.5",
    };

    public async Task InitializeAsync()
    {
        if (loaded) return;
        loaded = true;
        await sandbox.CheckAsync();
        try
        {
            var stored = await js.InvokeAsync<StoredAgentSettings?>("qcAgent.load");
            if (stored is not null)
            {
                ApiKey = string.IsNullOrWhiteSpace(stored.Key) ? null : stored.Key;
                RememberKey = stored.Remember;
                Model = AgentOptions.AllowedOrDefault(stored.Model);
            }
        }
        catch (JSException)
        {
            // storage blocked: settings stay in memory for this visit
        }
        Changed?.Invoke();
    }

    public void TogglePanel(bool? open = null)
    {
        PanelOpen = open ?? !PanelOpen;
        Changed?.Invoke();
    }

    public void OpenSettings()
    {
        SettingsRequested = true;
        TogglePanel(true);
    }

    /// <param name="key">A new key, or null to keep the saved one.</param>
    /// <param name="model">The model.</param>
    /// <param name="remember">Keep the key in localStorage (this device, across visits) instead of sessionStorage (this tab).</param>
    public async Task SaveSettingsAsync(string? key, string model, bool remember)
    {
        if (!AgentOptions.AllowedModels.Contains(model)) throw new ArgumentException("That model is not available.", nameof(model));
        Model = model;
        RememberKey = remember;
        if (key is not null) ApiKey = string.IsNullOrWhiteSpace(key) ? null : key.Trim();
        try
        {
            await js.InvokeVoidAsync("qcAgent.save", ApiKey, model, remember);
        }
        catch (JSException)
        {
        }
        Changed?.Invoke();
    }

    /// <summary>Forgets the key, in memory, sessionStorage and localStorage.</summary>
    public async Task ForgetKeyAsync()
    {
        ApiKey = null;
        RememberKey = false;
        try
        {
            await js.InvokeVoidAsync("qcAgent.forget");
        }
        catch (JSException)
        {
        }
        Changed?.Invoke();
    }

    public void Clear()
    {
        if (Running) return;
        Turns.Clear();
        outputs.Clear();
        Changed?.Invoke();
    }

    public void Stop() => cts?.Cancel();

    public async Task SendAsync(string question)
    {
        question = question.Trim();
        if (Running || question.Length == 0 || !CanRun) return;

        var history = Turns.SelectMany(t => new[]
            {
                new ChatMessage("user", t.Question),
                new ChatMessage("assistant", string.Join("\n\n", t.Transcript.Messages.Select(m => m.Text).Where(x => x.Length > 0))),
            })
            .Where(m => m.Content.Length > 0)
            .ToList();

        var turn = new AgentTurn(question);
        Turns.Add(turn);
        Running = true;
        Changed?.Invoke();

        cts = new CancellationTokenSource();
        try
        {
            var toolbox = new AgentToolbox(cache, results, view, sandbox, outputs);
            var agent = new BrowserAnthropicAgent(toolbox, view, new AgentOptions { ApiKey = ApiKey!, Model = Model },
                today: () => DateOnly.FromDateTime(TimeZoneInfo.ConvertTime(DateTime.UtcNow, AppState.Zone)));
            var input = new AgentRunInput(Guid.NewGuid().ToString("n"), Guid.NewGuid().ToString("n"), [.. history, new ChatMessage("user", question)]);

            await foreach (var e in agent.RunAsync(input, cts.Token))
            {
                turn.Transcript.Apply(e);
                if (e is RunFinished { Result: "stopped" }) turn.Stopped = true;
                Changed?.Invoke();
            }
        }
        catch (ArgumentException ex)
        {
            turn.Transcript.Apply(new RunError(ex.Message, "settings"));
        }
        catch (Exception ex) when (ex is not OutOfMemoryException)
        {
            turn.Transcript.Apply(new RunError("The chat stopped unexpectedly: " + ex.Message, "failed"));
        }
        finally
        {
            turn.Running = false;
            Running = false;
            cts.Dispose();
            cts = null;
            Changed?.Invoke();
        }
    }
}
