using System.Globalization;
using System.Text;
using Qc.Core.Cache;

namespace Qc.Core.View;

/// <summary>
/// What the cross-session page shows: the session filters, the page, and which rows are expanded or
/// collapsed. It lives in the page address, so a link reproduces the view.
/// </summary>
/// <param name="From">First session day (inclusive); null for no bound. Ignored when <paramref name="Range"/> is a preset.</param>
/// <param name="To">Last session day (inclusive); null for no bound. Ignored when <paramref name="Range"/> is a preset.</param>
/// <param name="Rigs">Rig names to keep; empty keeps every rig.</param>
/// <param name="Subjects">Subject ids to keep; empty keeps every subject.</param>
/// <param name="Experimenters">Experimenters to keep (a session matches when it names any of them); empty keeps every session.</param>
/// <param name="Sessions">Sessions to keep, each a session id, asset name or session name; empty keeps every session.</param>
/// <param name="Range">A date range relative to today; <see cref="DateRange.All"/> uses <paramref name="From"/> and <paramref name="To"/>.</param>
/// <param name="Contract">Contract version to keep; null keeps every version.</param>
/// <param name="OnlyFailing">Show only rows with a failed or error cell.</param>
/// <param name="Page">Page of sessions, 0 for the newest <see cref="PageSize"/>.</param>
/// <param name="Expanded">Keys whose instance rows are shown.</param>
/// <param name="Collapsed">Stream groups whose rows are hidden.</param>
public sealed record MatrixQuery(
    DateOnly? From,
    DateOnly? To,
    IReadOnlyList<string> Rigs,
    IReadOnlyList<string> Subjects,
    IReadOnlyList<string> Experimenters,
    IReadOnlyList<string> Sessions,
    DateRange Range,
    string? Contract,
    bool OnlyFailing,
    int Page,
    IReadOnlyList<string> Expanded,
    IReadOnlyList<string> Collapsed)
{
    /// <summary>Sessions per page.</summary>
    public const int PageSize = 60;

    /// <summary>Highest page number read from an address (1-based); a greater one is read as this one, so the offset cannot overflow.</summary>
    public const int MaxPage = 100_000;

    private static readonly string[] Names = ["range", "from", "to", "rig", "subject", "experimenter", "session", "contract", "failing", "page", "expand", "collapse"];

    /// <summary>
    /// The view an address without filters shows: the last week, nothing else filtered, nothing expanded or
    /// collapsed. Recent sessions are what people open the page for.
    /// </summary>
    public static MatrixQuery Default { get; } = new(null, null, [], [], [], [], DateRange.LastWeek, null, false, 0, [], []);

    /// <summary>Every session: no filter, nothing expanded or collapsed (<c>range=all</c> in the address).</summary>
    public static MatrixQuery AllTime { get; } = Default with { Range = DateRange.All };

    /// <summary>The address value of all time, which is not the default and so has to be written.</summary>
    public const string AllTimeToken = "all";

    /// <summary>Reads the view from an address query (with or without the leading <c>?</c>); values it cannot read are ignored.</summary>
    public static MatrixQuery Parse(string query)
    {
        var q = AllTime;
        var ranged = false;
        List<string> rigs = [], subjects = [], experimenters = [], sessions = [], expanded = [], collapsed = [];
        foreach (var (name, value) in Pairs(query))
        {
            switch (name)
            {
                case "from" when Day(value) is { } day: q = q with { From = day }; break;
                case "to" when Day(value) is { } day: q = q with { To = day }; break;
                case "rig" when value.Length > 0: rigs.Add(value); break;
                case "subject" when value.Length > 0: subjects.Add(value); break;
                case "experimenter" when value.Length > 0: experimenters.Add(value); break;
                case "session" when value.Length > 0: sessions.Add(value); break;
                case "range" when value == AllTimeToken: q = q with { Range = DateRange.All }; ranged = true; break;
                case "range" when DateRanges.Parse(value) is { } range: q = q with { Range = range }; ranged = true; break;
                case "contract" when value.Length > 0: q = q with { Contract = value }; break;
                case "failing" when value == "1": q = q with { OnlyFailing = true }; break;
                case "page" when int.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var page) && page >= 1:
                    q = q with { Page = Math.Min(page, MaxPage) - 1 };
                    break;
                case "expand" when value.Length > 0: expanded.Add(value); break;
                case "collapse" when value.Length > 0: collapsed.Add(value); break;
            }
        }
        // a preset wins over dates given with it; with neither, the default range
        if (q.Range != DateRange.All) q = q with { From = null, To = null };
        else if (!ranged && q.From is null && q.To is null) q = q with { Range = Default.Range };
        return q with
        {
            Rigs = rigs, Subjects = subjects, Experimenters = experimenters, Sessions = sessions, Expanded = expanded, Collapsed = collapsed,
        };
    }

    /// <summary>The parameters of an address query that are not part of the view (for example <c>root</c>), in order.</summary>
    public static IReadOnlyList<KeyValuePair<string, string>> OtherParameters(string query) =>
        Pairs(query).Where(p => !Names.Contains(p.Key)).ToList();

    /// <summary>
    /// The address query for this view (empty, or starting with <c>?</c>), after the <paramref name="keep"/>
    /// parameters. Parameters at their default are left out: the default range is not written, all time is
    /// (<c>range=all</c>), and dates without a preset are read back as a custom range.
    /// </summary>
    public string ToQueryString(IEnumerable<KeyValuePair<string, string>>? keep = null)
    {
        var pairs = new List<KeyValuePair<string, string>>(keep ?? []);
        void Add(string name, string value) => pairs.Add(new(name, value));
        if (Range != Default.Range && DateRanges.Token(Range) is { } range) Add("range", range);
        if (Range == DateRange.All && From is null && To is null) Add("range", AllTimeToken);
        if (From is { } from && Range == DateRange.All) Add("from", from.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture));
        if (To is { } to && Range == DateRange.All) Add("to", to.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture));
        foreach (var rig in Rigs) Add("rig", rig);
        foreach (var subject in Subjects) Add("subject", subject);
        foreach (var experimenter in Experimenters) Add("experimenter", experimenter);
        foreach (var session in Sessions) Add("session", session);
        if (Contract is { } contract) Add("contract", contract);
        if (OnlyFailing) Add("failing", "1");
        if (Page > 0) Add("page", (Page + 1).ToString(CultureInfo.InvariantCulture));
        foreach (var key in Expanded) Add("expand", key);
        foreach (var group in Collapsed) Add("collapse", group);
        if (pairs.Count == 0) return "";

        var text = new StringBuilder();
        foreach (var (name, value) in pairs)
        {
            text.Append(text.Length == 0 ? '?' : '&').Append(Uri.EscapeDataString(name)).Append('=').Append(Uri.EscapeDataString(value));
        }
        return text.ToString();
    }

    /// <summary>The first and last day shown (inclusive, null for no bound): the preset's days, else <see cref="From"/> and <see cref="To"/>.</summary>
    public (DateOnly? From, DateOnly? To) Days(DateOnly today) =>
        DateRanges.Days(Range, today) is { } days ? (days.From, days.To) : (From, To);

    /// <summary>
    /// The session filter of this view. It asks for one session more than a page, so the caller knows
    /// whether there are older sessions. Days are whole days in <paramref name="zone"/>, and a preset counts back
    /// from <paramref name="today"/> (the user's local date).
    /// </summary>
    public SessionFilter ToFilter(TimeZoneInfo zone, DateOnly today)
    {
        var (from, to) = Days(today);
        return new(
            from is { } f ? StartOf(f, zone) : null,
            to is { } t ? StartOf(t.AddDays(1), zone).AddTicks(-1) : null,
            Rigs,
            Subjects,
            Experimenters,
            Sessions,
            Contract,
            PageSize + 1,
            Page * PageSize);
    }

    /// <summary>True when both views show the same sessions (they differ at most in which rows are shown).</summary>
    public bool SameSessions(MatrixQuery other) =>
        From == other.From && To == other.To && Range == other.Range && Contract == other.Contract && Page == other.Page
        && Rigs.SequenceEqual(other.Rigs, StringComparer.Ordinal) && Subjects.SequenceEqual(other.Subjects, StringComparer.Ordinal)
        && Experimenters.SequenceEqual(other.Experimenters, StringComparer.Ordinal) && Sessions.SequenceEqual(other.Sessions, StringComparer.Ordinal);

    /// <summary>True when any session filter is set (dates, a preset, chips or the contract version).</summary>
    public bool HasSessionFilters =>
        From is not null || To is not null || Range != DateRange.All || Rigs.Count > 0 || Subjects.Count > 0
        || Experimenters.Count > 0 || Sessions.Count > 0 || Contract is not null;

    /// <summary>The list with <paramref name="value"/> removed when it holds it, else added at the end.</summary>
    public static IReadOnlyList<string> Toggle(IReadOnlyList<string> values, string value) =>
        values.Contains(value, StringComparer.Ordinal)
            ? values.Where(v => v != value).ToList()
            : [.. values, value];

    private static DateTimeOffset StartOf(DateOnly day, TimeZoneInfo zone)
    {
        var local = day.ToDateTime(TimeOnly.MinValue, DateTimeKind.Unspecified);
        return new DateTimeOffset(local, zone.GetUtcOffset(local)).ToUniversalTime();
    }

    private static DateOnly? Day(string value) =>
        DateOnly.TryParseExact(value, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var day) ? day : null;

    private static IEnumerable<KeyValuePair<string, string>> Pairs(string query)
    {
        foreach (var pair in query.TrimStart('?').Split('&', StringSplitOptions.RemoveEmptyEntries))
        {
            var eq = pair.IndexOf('=');
            var name = Unescape(eq < 0 ? pair : pair[..eq]);
            var value = eq < 0 ? "" : Unescape(pair[(eq + 1)..]);
            yield return new(name, value.Trim());
        }
    }

    private static string Unescape(string text) => Uri.UnescapeDataString(text.Replace('+', ' '));
}
