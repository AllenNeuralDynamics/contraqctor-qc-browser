namespace Qc.Core.View;

/// <summary>
/// A date range relative to today, kept in the address as a preset (<c>range=7d</c>) rather than as dates, so a
/// bookmarked "last week" stays the last week.
/// </summary>
public enum DateRange
{
    /// <summary>No preset: the custom days of the view, or no date bound when it has none.</summary>
    All,
    Today,
    Last3Days,
    LastWeek,
    LastMonth,
}

public static class DateRanges
{
    /// <summary>The presets in the order the filter bar shows them, all time last.</summary>
    public static IReadOnlyList<DateRange> Shown { get; } =
        [DateRange.Today, DateRange.Last3Days, DateRange.LastWeek, DateRange.LastMonth, DateRange.All];

    /// <summary>The address value of a preset (<c>today</c>, <c>3d</c>, <c>7d</c>, <c>30d</c>); null for all time.</summary>
    public static string? Token(DateRange range) => range switch
    {
        DateRange.Today => "today",
        DateRange.Last3Days => "3d",
        DateRange.LastWeek => "7d",
        DateRange.LastMonth => "30d",
        _ => null,
    };

    /// <summary>The preset of an address value; null when it is not one (all time has no value).</summary>
    public static DateRange? Parse(string token) => token switch
    {
        "today" => DateRange.Today,
        "3d" => DateRange.Last3Days,
        "7d" => DateRange.LastWeek,
        "30d" => DateRange.LastMonth,
        _ => null,
    };

    /// <summary>The label of a preset in sentence case, as its button shows it ("Last week").</summary>
    public static string Title(DateRange range)
    {
        var label = Label(range);
        return char.ToUpperInvariant(label[0]) + label[1..];
    }

    public static string Label(DateRange range) => range switch
    {
        DateRange.Today => "today",
        DateRange.Last3Days => "last 3 days",
        DateRange.LastWeek => "last week",
        DateRange.LastMonth => "last month",
        _ => "all time",
    };

    /// <summary>
    /// The first and last day (inclusive) of a preset: today to today, today − 2, − 6 or − 29 days to today.
    /// Null for all time.
    /// </summary>
    public static (DateOnly From, DateOnly To)? Days(DateRange range, DateOnly today) => range switch
    {
        DateRange.Today => (today, today),
        DateRange.Last3Days => (today.AddDays(-2), today),
        DateRange.LastWeek => (today.AddDays(-6), today),
        DateRange.LastMonth => (today.AddDays(-29), today),
        _ => null,
    };

    /// <summary>The preset whose days are exactly <paramref name="from"/> to <paramref name="to"/>, all time when both are null; else null.</summary>
    public static DateRange? Match(DateOnly? from, DateOnly? to, DateOnly today)
    {
        if (from is null && to is null) return DateRange.All;
        foreach (var range in Shown)
        {
            if (Days(range, today) is { } days && days.From == from && days.To == to) return range;
        }
        return null;
    }
}
