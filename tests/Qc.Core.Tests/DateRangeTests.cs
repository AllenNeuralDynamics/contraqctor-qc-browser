using Qc.Core.View;

namespace Qc.Core.Tests;

public class DateRangeTests
{
    private static readonly DateOnly Today = new(2026, 3, 1);

    [Theory]
    [InlineData(DateRange.Today, "2026-03-01")]
    [InlineData(DateRange.Last3Days, "2026-02-27")]
    [InlineData(DateRange.LastWeek, "2026-02-23")]
    [InlineData(DateRange.LastMonth, "2026-01-31")]
    public void EachPresetRunsFromSomeDaysBackToToday(DateRange range, string from)
    {
        var days = DateRanges.Days(range, Today);

        Assert.NotNull(days);
        Assert.Equal(DateOnly.Parse(from, System.Globalization.CultureInfo.InvariantCulture), days.Value.From);
        Assert.Equal(Today, days.Value.To);
    }

    [Fact]
    public void AllTimeHasNoDays()
    {
        Assert.Null(DateRanges.Days(DateRange.All, Today));
    }

    [Fact]
    public void DatesThatArePresetDaysMatchThePreset()
    {
        Assert.Equal(DateRange.LastWeek, DateRanges.Match(new DateOnly(2026, 2, 23), Today, Today));
        Assert.Equal(DateRange.Today, DateRanges.Match(Today, Today, Today));
        Assert.Equal(DateRange.All, DateRanges.Match(null, null, Today));
        Assert.Null(DateRanges.Match(new DateOnly(2026, 2, 22), Today, Today));
        Assert.Null(DateRanges.Match(new DateOnly(2026, 2, 23), null, Today));
    }

    [Fact]
    public void TokensAndLabels()
    {
        Assert.Equal(["today", "3d", "7d", "30d", null], DateRanges.Shown.Select(DateRanges.Token));
        Assert.Equal(["today", "last 3 days", "last week", "last month", "all time"], DateRanges.Shown.Select(DateRanges.Label));
        Assert.Equal(["Today", "Last 3 days", "Last week", "Last month", "All time"], DateRanges.Shown.Select(DateRanges.Title));
        foreach (var range in DateRanges.Shown.Where(r => r != DateRange.All))
            Assert.Equal(range, DateRanges.Parse(DateRanges.Token(range)!));
        Assert.Null(DateRanges.Parse("1y"));
    }
}
