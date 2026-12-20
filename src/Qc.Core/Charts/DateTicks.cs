using System.Globalization;

namespace Qc.Core.Charts;

/// <summary>A tick on a date axis: a calendar boundary in the display zone, and its label.</summary>
public sealed record DateTick(DateTimeOffset Date, string Label);

/// <summary>Calendar-aligned ticks for a date axis.</summary>
public static class DateTicks
{
    private static readonly int[] MonthSteps = [1, 2, 3, 6, 12, 24, 60];
    private static readonly int[] DaySteps = [1, 2, 7, 14];
    private static readonly int[] HourSteps = [1, 2, 3, 6, 12];

    /// <summary>
    /// At most <paramref name="max"/> ticks between <paramref name="from"/> and <paramref name="to"/>: month starts
    /// (<c>yyyy-MM</c>) over two months or more, else day starts (<c>MM-dd</c>) over two days or more, else hours (<c>HH:mm</c>);
    /// all in <paramref name="zone"/>, each step a round number of units.
    /// </summary>
    public static IReadOnlyList<DateTick> Between(DateTimeOffset from, DateTimeOffset to, TimeZoneInfo zone, int max)
    {
        if (from > to) (from, to) = (to, from);
        max = Math.Max(1, max);
        var start = TimeZoneInfo.ConvertTime(from, zone).DateTime;
        var end = TimeZoneInfo.ConvertTime(to, zone).DateTime;

        if ((end - start).TotalDays >= 60)
        {
            foreach (var step in MonthSteps)
            {
                var ticks = new List<DateTime>();
                for (var month = new DateTime(start.Year, start.Month, 1); month <= end; month = month.AddMonths(1))
                {
                    if (month >= start && (month.Year * 12 + month.Month - 1) % step == 0) ticks.Add(month);
                }
                if (ticks.Count <= max) return Make(ticks, zone, "yyyy-MM");
            }
        }

        foreach (var step in (end - start).TotalDays >= 2 ? DaySteps : [])
        {
            var ticks = new List<DateTime>();
            for (var day = start.Date; day <= end; day = day.AddDays(1))
            {
                if (day >= start && day.DayNumber() % step == 0) ticks.Add(day);
            }
            if (ticks.Count <= max) return Make(ticks, zone, "MM-dd");
        }

        foreach (var step in HourSteps)
        {
            var ticks = new List<DateTime>();
            for (var hour = new DateTime(start.Year, start.Month, start.Day, start.Hour, 0, 0); hour <= end; hour = hour.AddHours(1))
            {
                if (hour >= start && hour.Hour % step == 0) ticks.Add(hour);
            }
            if (ticks.Count <= max) return Make(ticks, zone, "HH:mm");
        }
        return [];
    }

    private static int DayNumber(this DateTime day) => DateOnly.FromDateTime(day).DayNumber;

    private static List<DateTick> Make(List<DateTime> ticks, TimeZoneInfo zone, string format) =>
        ticks.Select(t =>
        {
            var local = DateTime.SpecifyKind(t, DateTimeKind.Unspecified);
            var date = new DateTimeOffset(local, zone.GetUtcOffset(local));
            return new DateTick(date, t.ToString(format, CultureInfo.InvariantCulture));
        }).ToList();
}
