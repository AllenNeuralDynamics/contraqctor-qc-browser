using System.Globalization;

namespace Qc.Core.Charts;

/// <summary>A tick on a date axis: a calendar boundary in the display zone, and its label.</summary>
public sealed record DateTick(DateTimeOffset Date, string Label);

/// <summary>Calendar-aligned ticks for a date axis.</summary>
public static class DateTicks
{
    private static readonly int[] MonthSteps = [1, 2, 3, 6, 12, 24, 60, 120, 600];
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
            // the step comes from the span, and the loop walks ticks, not months, so any span is quick
            // the first whole month and the last month in the range, as month indexes (see Index)
            var first = start.Day == 1 && start.TimeOfDay == TimeSpan.Zero ? Index(start) : Index(start) + 1;
            var last = Index(end);
            int Count(int step) => last / step - (first + step - 1) / step + 1;
            var step = MonthSteps.FirstOrDefault(s => Count(s) <= max);
            if (step == 0) step = (int)Math.Ceiling((double)(last - first + 1) / max / 1200) * 1200;
            var ticks = new List<DateTime>();
            for (var i = (first + step - 1) / step * step; i <= MaxIndex && ticks.Count <= max; i += step)
            {
                var month = new DateTime(i / 12, i % 12 + 1, 1);
                if (month > end) break;
                if (month >= start) ticks.Add(month);
            }
            return Make(ticks.Take(max).ToList(), zone, "yyyy-MM");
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

    // Months counted from year 0, so a step of 12k months lands on years that are multiples of k
    // (5-yearly ticks on 2025, 2030; 2-yearly on even years). MaxIndex is 9999-12, the last month a
    // DateTime can hold.
    private const int MaxIndex = (9999 + 1) * 12 - 1;

    private static int Index(DateTime t) => t.Year * 12 + t.Month - 1;

    private static int DayNumber(this DateTime day) => DateOnly.FromDateTime(day).DayNumber;

    private static List<DateTick> Make(List<DateTime> ticks, TimeZoneInfo zone, string format) =>
        ticks.Select(t =>
        {
            var local = DateTime.SpecifyKind(t, DateTimeKind.Unspecified);
            var date = new DateTimeOffset(local, zone.GetUtcOffset(local));
            return new DateTick(date, t.ToString(format, CultureInfo.InvariantCulture));
        }).ToList();
}
