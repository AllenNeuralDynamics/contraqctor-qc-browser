using System.Globalization;
using Qc.Core.Matrix;

namespace Qc.App.Components;

/// <summary>
/// What the charts share: number formats, the categorical palette (in fixed order, as MetricChart uses it) and the
/// sequential ramp for failing shares, in classes so a legend can name them.
/// </summary>
public static class Viz
{
    /// <summary>Categorical slots in fixed order; a series past the eighth is never given a generated hue.</summary>
    public static readonly string[] Palette = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];

    /// <summary>The neutral for marks that are not highlighted.</summary>
    public const string Neutral = "#8a8f8b";

    /// <summary>
    /// The classes of a failing share (0 to 1): upper bounds and their step of a one-hue ramp in the failed colour,
    /// lightest first. None failing is a quiet grey, so problems are the only colour on the grid.
    /// </summary>
    public static readonly (double Upper, string Color, string Label)[] Shares =
    [
        (0, "#e4e7e3", "0%"),
        (0.2, "#f2cdc8", "≤ 20%"),
        (0.4, "#e6a198", "≤ 40%"),
        (0.6, "#d87267", "≤ 60%"),
        (0.8, "#c8372d", "≤ 80%"),
        (1, "#8a2219", "≤ 100%"),
    ];

    /// <summary>The ramp step of a share.</summary>
    public static string Share(double rate)
    {
        foreach (var (upper, color, _) in Shares)
        {
            if (rate <= upper + 1e-9) return color;
        }
        return Shares[^1].Color;
    }

    /// <summary>Whether text on a share's colour should be light.</summary>
    public static bool Dark(double rate) => rate > 0.6 + 1e-9;

    /// <summary>
    /// The note on day and week buckets: they are counted in the browser's time zone at its current offset, so near a
    /// daylight-saving change a session close to midnight can fall in the neighbouring day.
    /// </summary>
    public static string ZoneNote(string what) =>
        $"{what} boundaries use your browser's current time zone, UTC{Offset()}.";

    private static string Offset()
    {
        var offset = TimeSpan.FromSeconds(Services.AppState.OffsetSeconds);
        return (offset < TimeSpan.Zero ? "−" : "+") + offset.Duration().ToString(@"hh\:mm", CultureInfo.InvariantCulture);
    }

    public static string F(double v) => v.ToString("0.#", CultureInfo.InvariantCulture);

    public static string Percent(double rate) => rate.ToString("0%", CultureInfo.InvariantCulture);

    public static string Count(int n, string one, string many) => n.ToString("N0", CultureInfo.InvariantCulture) + " " + (n == 1 ? one : many);

    public static string Day(DateOnly day) => day.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);

    public static string Short(DateOnly day) => day.ToString("MM-dd", CultureInfo.InvariantCulture);

    /// <summary>A month's short name, "Oct".</summary>
    public static string Month(DateOnly day) => day.ToString("MMM", CultureInfo.InvariantCulture);

    /// <summary>The status class the matrix uses (<c>s-failed</c>…), <c>s-none</c> for none.</summary>
    public static string StatusClass(QcStatus? status) => "s-" + (status is { } s ? MatrixDisplay.Name(s) : "none");

    /// <summary>A session's local date and time, or unknown.</summary>
    public static string When(DateTimeOffset? date) =>
        date is { } d
            ? TimeZoneInfo.ConvertTime(d, Services.AppState.Zone).ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture)
            : MatrixDisplay.Unknown;
}
