namespace Qc.Data;

/// <summary>Where the QC data lives: the folder holding <c>cache/</c> and one folder per asset.</summary>
/// <param name="Root">Absolute http(s) address, always ending in <c>/</c>.</param>
public sealed record DataRootOptions(Uri Root)
{
    /// <summary>Name of the address query parameter that overrides the configured root.</summary>
    public const string QueryParameter = "root";

    /// <summary>
    /// The data root: <c>?root=</c> in the page address when it is a usable http(s) address, else
    /// <paramref name="configured"/> (<c>DataRoot</c> in <c>appsettings.json</c>). A relative value is
    /// resolved against the app's base address, and a missing trailing <c>/</c> is added.
    /// </summary>
    /// <param name="pageUri">The page's address, with its query.</param>
    /// <param name="baseAddress">The app's base address.</param>
    /// <param name="configured">The configured root, if any.</param>
    /// <exception cref="InvalidOperationException">Neither gives a usable http(s) address.</exception>
    public static DataRootOptions Resolve(string pageUri, string baseAddress, string? configured)
    {
        var baseUri = new Uri(baseAddress, UriKind.Absolute);
        if (QueryValue(pageUri, QueryParameter) is { } fromQuery && TryRoot(fromQuery, baseUri, out var root))
        {
            return new DataRootOptions(root);
        }

        if (configured is not null && TryRoot(configured, baseUri, out root))
        {
            return new DataRootOptions(root);
        }

        throw new InvalidOperationException(
            $"No data root: set DataRoot in wwwroot/appsettings.json, or add ?root=<http(s) address> to the page address (DataRoot is '{configured}').");
    }

    private static bool TryRoot(string value, Uri baseUri, out Uri root)
    {
        root = baseUri;
        if (string.IsNullOrWhiteSpace(value) || !Uri.TryCreate(baseUri, value.Trim(), out var uri)
            || (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps))
        {
            return false;
        }

        root = uri.AbsoluteUri.EndsWith('/') ? uri : new Uri(uri.AbsoluteUri + "/");
        return true;
    }

    private static string? QueryValue(string pageUri, string name)
    {
        var query = new Uri(pageUri, UriKind.Absolute).Query;
        foreach (var pair in query.TrimStart('?').Split('&', StringSplitOptions.RemoveEmptyEntries))
        {
            var eq = pair.IndexOf('=');
            var key = eq < 0 ? pair : pair[..eq];
            if (Uri.UnescapeDataString(key) == name)
            {
                return eq < 0 ? "" : Uri.UnescapeDataString(pair[(eq + 1)..]);
            }
        }
        return null;
    }
}
