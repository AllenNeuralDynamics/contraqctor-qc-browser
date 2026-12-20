namespace Qc.Core;

/// <summary>Builds addresses of files inside a folder from <c>/</c>-separated relative paths.</summary>
public static class RelativePath
{
    /// <summary>
    /// The address of <paramref name="relative"/> inside <paramref name="folder"/>. Each segment is
    /// escaped, so the result always stays inside the folder.
    /// </summary>
    /// <param name="folder">An absolute address ending in <c>/</c>.</param>
    /// <param name="relative">A <c>/</c>-separated path.</param>
    /// <exception cref="InvalidDataException">
    /// The path is empty, or has an empty, <c>.</c> or <c>..</c> segment.
    /// </exception>
    public static Uri Resolve(Uri folder, string relative)
    {
        var segments = relative.Split('/');
        if (segments.Any(s => s.Length == 0 || s == "." || s == ".."))
        {
            throw new InvalidDataException($"'{relative}' is not a relative path inside {folder}.");
        }

        return new Uri(folder, string.Join('/', segments.Select(Uri.EscapeDataString)));
    }

    /// <summary>Returns <paramref name="folder"/> with a trailing <c>/</c>.</summary>
    /// <exception cref="ArgumentException">The address is not absolute.</exception>
    public static Uri AsFolder(Uri folder)
    {
        if (!folder.IsAbsoluteUri)
        {
            throw new ArgumentException($"'{folder}' is not an absolute address.", nameof(folder));
        }

        return folder.AbsoluteUri.EndsWith('/') ? folder : new Uri(folder.AbsoluteUri + "/");
    }
}
