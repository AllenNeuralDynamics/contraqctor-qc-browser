using System.Net;
using System.Text;
using Microsoft.Extensions.Logging;
using Qc.Data.Cache;

namespace Qc.Data.Tests;

/// <summary>Answers requests from a table of absolute URLs; anything else is a 404.</summary>
internal sealed class FakeHandler : HttpMessageHandler
{
    private readonly Dictionary<string, (HttpStatusCode Status, string Body)> responses = new(StringComparer.Ordinal);

    public List<Uri> Requests { get; } = [];

    public FakeHandler Respond(string url, string body, HttpStatusCode status = HttpStatusCode.OK)
    {
        responses[url] = (status, body);
        return this;
    }

    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var uri = request.RequestUri ?? throw new InvalidOperationException("No request URI.");
        Assert.True(uri.IsAbsoluteUri, $"Requests must use absolute URIs: {uri}");
        Requests.Add(uri);
        var (status, body) = responses.TryGetValue(uri.AbsoluteUri, out var r) ? r : (HttpStatusCode.NotFound, "");
        return Task.FromResult(new HttpResponseMessage(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") });
    }
}

/// <summary>
/// A query engine that records the SQL it runs and answers from a callback; <see cref="Local"/>, when set, answers
/// <see cref="IQueryEngine.LocalPartsAsync"/> (else nothing is local).
/// </summary>
internal sealed class FakeEngine(Func<string, IReadOnlyList<Dictionary<string, object?>>>? answer = null) : IQueryEngine
{
    public List<string> Queries { get; } = [];

    public List<(IReadOnlyList<Uri> Parts, Uri? Scope)> LocalRequests { get; } = [];

    public int WarmUps { get; private set; }

    public Task WarmUpAsync(CancellationToken ct)
    {
        WarmUps++;
        return Task.CompletedTask;
    }

    public Func<IReadOnlyList<Uri>, IReadOnlyDictionary<string, string>>? Local { get; set; }

    public Task<IReadOnlyDictionary<string, string>> LocalPartsAsync(IReadOnlyList<Uri> parts, Uri? scope, CancellationToken ct)
    {
        LocalRequests.Add((parts, scope));
        return Task.FromResult(Local?.Invoke(parts) ?? new Dictionary<string, string>());
    }

    public Task<IReadOnlyList<Dictionary<string, object?>>> QueryAsync(string sql, CancellationToken ct)
    {
        Queries.Add(sql);
        return Task.FromResult(answer?.Invoke(sql) ?? []);
    }
}

/// <summary>Keeps the messages logged at warning level or above.</summary>
internal sealed class ListLogger<T> : ILogger<T>
{
    public List<string> Warnings { get; } = [];

    public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;

    public bool IsEnabled(LogLevel logLevel) => true;

    public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
    {
        if (logLevel >= LogLevel.Warning) Warnings.Add(formatter(state, exception));
    }
}
