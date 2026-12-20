using Microsoft.AspNetCore.Components;
using Microsoft.AspNetCore.Components.Routing;
using Qc.Core.View;

namespace Qc.App.Services;

/// <summary>
/// The cross-session view (filters, page, expanded and collapsed rows), kept in the page address so a
/// link reproduces it. Address parameters that are not part of the view, such as <c>?root=</c>, are
/// kept on every navigation and every link the app makes.
/// </summary>
public sealed class AppState : IDisposable
{
    private readonly NavigationManager navigation;

    public AppState(NavigationManager navigation)
    {
        this.navigation = navigation;
        navigation.LocationChanged += OnLocationChanged;
    }

    /// <summary>Raised after the address changed.</summary>
    public event Action? Changed;

    /// <summary>The view in the current address.</summary>
    public MatrixQuery Query => MatrixQuery.Parse(new Uri(navigation.Uri).Query);

    /// <summary>True when the address is the cross-session page.</summary>
    public bool AtHome => navigation.ToBaseRelativePath(navigation.Uri).Split('?', '#')[0].Length == 0;

    /// <summary>The browser's time zone: session days and times are shown and filtered in it.</summary>
    public static TimeZoneInfo Zone => TimeZoneInfo.Local;

    /// <summary>Shows <paramref name="query"/> on the cross-session page.</summary>
    /// <param name="replace">Replace the current history entry instead of adding one.</param>
    public void Show(MatrixQuery query, bool replace = false) =>
        navigation.NavigateTo(navigation.BaseUri + query.ToQueryString(Kept()), new NavigationOptions { ReplaceHistoryEntry = replace });

    /// <summary>
    /// A link relative to the app's base address, with <paramref name="parameters"/> and then the kept
    /// address parameters (such as <c>root</c>).
    /// </summary>
    /// <param name="path">The route, for example <c>session/abc</c>; its segments must already be escaped.</param>
    public string Link(string path, params (string Name, string Value)[] parameters)
    {
        var pairs = parameters.Select(p => new KeyValuePair<string, string>(p.Name, p.Value)).Concat(Kept()).ToList();
        return path + (pairs.Count == 0
            ? ""
            : "?" + string.Join("&", pairs.Select(p => Uri.EscapeDataString(p.Key) + "=" + Uri.EscapeDataString(p.Value))));
    }

    /// <summary>
    /// Like <see cref="Link"/>, followed by the cross-session view of the current address (filters, page,
    /// expanded and collapsed rows), so the test and session pages keep to the sessions the matrix shows
    /// and their way back restores it.
    /// </summary>
    public string ViewLink(string path, params (string Name, string Value)[] parameters) =>
        path + Query.ToQueryString(parameters.Select(p => new KeyValuePair<string, string>(p.Name, p.Value)).Concat(Kept()));

    /// <summary>The cross-session page with the view of the current address.</summary>
    public string HomeLink()
    {
        var query = Query.ToQueryString(Kept());
        return query.Length == 0 ? "./" : query;
    }

    private IReadOnlyList<KeyValuePair<string, string>> Kept() =>
        MatrixQuery.OtherParameters(new Uri(navigation.Uri).Query).Where(p => p.Key == "root").ToList();

    private void OnLocationChanged(object? sender, LocationChangedEventArgs e) => Changed?.Invoke();

    public void Dispose() => navigation.LocationChanged -= OnLocationChanged;
}
