using Qc.Core.Cache;
using Qc.Core.Charts;
using Qc.Core.Matrix;

namespace Qc.Core.Tests;

public class ChartScaleTests
{
    [Fact]
    public void MapsTheEndpointsToTheEdges()
    {
        var scale = Scale.Linear(0, 0.09, 300);

        Assert.Equal(0, scale.Map(0), 9);
        Assert.Equal(300, scale.Map(0.09), 9);
        Assert.Equal(150, scale.Map(0.045), 9);
    }

    [Fact]
    public void GivesFiveNiceTicksOverASmallRange()
    {
        var ticks = Scale.Linear(0, 0.09, 300).Ticks(5);

        Assert.Equal([0, 0.02, 0.04, 0.06, 0.08], ticks);
    }

    [Theory]
    [InlineData(0, 100, 5, new[] { 0.0, 20, 40, 60, 80, 100 })]
    [InlineData(25, 35, 4, new[] { 26.0, 28, 30, 32, 34 })]
    [InlineData(-3, 7, 5, new[] { -2.0, 0, 2, 4, 6 })]
    public void TicksAreRoundStepsInsideTheRange(double min, double max, int count, double[] expected)
    {
        Assert.Equal(expected, Scale.Linear(min, max, 100).Ticks(count));
    }

    [Fact]
    public void ASingleValueIsWidenedSoItMapsToTheMiddle()
    {
        var scale = Scale.Linear(60, 60, 200);

        Assert.True(scale.Min < 60 && scale.Max > 60);
        Assert.Equal(100, scale.Map(60), 9);
        Assert.NotEmpty(scale.Ticks(5));
    }

    [Theory]
    [InlineData(double.NaN, 5)]
    [InlineData(0, double.PositiveInfinity)]
    [InlineData(double.NegativeInfinity, double.NaN)]
    public void BoundsThatAreNotFiniteGiveAFiniteScale(double min, double max)
    {
        var scale = Scale.Linear(min, max, 100);

        Assert.True(double.IsFinite(scale.Min) && double.IsFinite(scale.Max) && scale.Min < scale.Max);
        Assert.True(double.IsFinite(scale.Map(scale.Min)));
        Assert.NotEmpty(scale.Ticks(5));
        Assert.NotEmpty(scale.Nice(5).Ticks(5));
    }

    [Fact]
    public void ASingleValueAtZeroIsWidened()
    {
        var scale = Scale.Linear(0, 0, 100).Nice(5);

        Assert.Equal(50, scale.Map(0), 9);
        Assert.Contains(0.0, scale.Ticks(5));
    }

    [Fact]
    public void DateTicksStayFewAndQuickOverAbsurdSpans()
    {
        var watch = System.Diagnostics.Stopwatch.StartNew();
        var ticks = DateTicks.Between(DateTimeOffset.MinValue, new DateTimeOffset(2026, 1, 1, 0, 0, 0, TimeSpan.Zero), TimeZoneInfo.Utc, 6);
        var all = DateTicks.Between(DateTimeOffset.MinValue, DateTimeOffset.MaxValue, TimeZoneInfo.Utc, 6);

        Assert.InRange(ticks.Count, 1, 6);
        Assert.InRange(all.Count, 1, 6);
        Assert.True(watch.ElapsedMilliseconds < 500, $"took {watch.ElapsedMilliseconds} ms");
    }

    [Fact]
    public void ReversedBoundsAreSwapped()
    {
        var scale = Scale.Linear(10, 0, 100);

        Assert.Equal(0, scale.Map(0), 9);
        Assert.Equal(100, scale.Map(10), 9);
    }

    [Fact]
    public void NiceWidensTheBoundsToTheTickStep()
    {
        var scale = Scale.Linear(2.31, 4.72, 100).Nice(5);

        Assert.Equal(2.0, scale.Min, 9);
        Assert.Equal(5.0, scale.Max, 9);
        Assert.Equal([2.0, 2.5, 3, 3.5, 4, 4.5, 5], scale.Ticks(5));
    }

    [Fact]
    public void DateTicksAreMonthStartsOverLongRanges()
    {
        var from = new DateTimeOffset(2025, 11, 5, 0, 0, 0, TimeSpan.Zero);
        var to = new DateTimeOffset(2026, 5, 7, 0, 0, 0, TimeSpan.Zero);

        var ticks = DateTicks.Between(from, to, TimeZoneInfo.Utc, 6);

        Assert.Equal(["2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05"], ticks.Select(t => t.Label));
        Assert.All(ticks, t => Assert.Equal(1, t.Date.Day));
    }

    [Fact]
    public void DateTicksSkipMonthsToStayFew()
    {
        var ticks = DateTicks.Between(
            new DateTimeOffset(2024, 4, 9, 0, 0, 0, TimeSpan.Zero), new DateTimeOffset(2026, 5, 7, 0, 0, 0, TimeSpan.Zero), TimeZoneInfo.Utc, 6);

        Assert.InRange(ticks.Count, 3, 6);
        Assert.Equal(["2024-07", "2025-01", "2025-07", "2026-01"], ticks.Select(t => t.Label));
    }

    [Fact]
    public void FiveYearTicksFallOnMultiplesOfFive()
    {
        // about 12 years in at most 4 ticks: yearly and 2-yearly are too many, so 5-yearly
        var ticks = DateTicks.Between(
            new DateTimeOffset(2019, 6, 1, 0, 0, 0, TimeSpan.Zero), new DateTimeOffset(2031, 3, 1, 0, 0, 0, TimeSpan.Zero), TimeZoneInfo.Utc, 4);

        Assert.Equal(["2020-01", "2025-01", "2030-01"], ticks.Select(t => t.Label));
    }

    [Fact]
    public void TwoYearTicksFallOnEvenYears()
    {
        // about 5 years in at most 4 ticks: yearly is too many, so 2-yearly
        var ticks = DateTicks.Between(
            new DateTimeOffset(2021, 3, 1, 0, 0, 0, TimeSpan.Zero), new DateTimeOffset(2026, 5, 1, 0, 0, 0, TimeSpan.Zero), TimeZoneInfo.Utc, 4);

        Assert.Equal(["2022-01", "2024-01", "2026-01"], ticks.Select(t => t.Label));
    }

    [Fact]
    public void DateTicksAreDaysOverShortRanges()
    {
        var ticks = DateTicks.Between(
            new DateTimeOffset(2026, 1, 5, 9, 0, 0, TimeSpan.Zero), new DateTimeOffset(2026, 1, 7, 15, 0, 0, TimeSpan.Zero), TimeZoneInfo.Utc, 6);

        Assert.Equal(["01-06", "01-07"], ticks.Select(t => t.Label));
    }

    private static readonly SessionColumn[] Sessions =
    [
        new("s3", "r3", "a3", new DateTimeOffset(2026, 1, 7, 0, 0, 0, TimeSpan.Zero), "rig-b", "1"),
        new("s2", "r2", "a2", new DateTimeOffset(2026, 1, 6, 0, 0, 0, TimeSpan.Zero), "rig-a", "1"),
        new("s1", "r1", "a1", new DateTimeOffset(2026, 1, 5, 0, 0, 0, TimeSpan.Zero), "rig-a", "1"),
        new("s0", "r0", "a0", null, null, "1"),
    ];

    [Fact]
    public void PlotsOneChartPerMetricNameWithItsPointsOldestFirst()
    {
        MetricPoint[] metrics =
        [
            new("s3", "", "rate_hz", 31, "Hz", 25, 35),
            new("s1", "", "rate_hz", 29, "Hz", 20, 30),
            new("s2", "", "rate_hz", 30, "Hz", 25, 35),
            new("s2", "", "n_events", 900, null, null, null),
            new("s1", "", "n_events", null, null, null, null),
        ];

        var plots = MetricPlot.Build(metrics, Sessions);

        Assert.Equal(["n_events", "rate_hz"], plots.Select(p => p.Name));
        var rate = plots[1];
        Assert.Equal(["s1", "s2", "s3"], rate.Points.Select(p => p.SessionId));
        Assert.Equal("Hz", rate.Unit);
        // the range of the newest session
        Assert.Equal(25, rate.Min);
        Assert.Equal(35, rate.Max);
        Assert.Equal(["rig-a", "rig-b"], rate.Rigs);
        Assert.Equal("rig-b", rate.Points[2].Rig);

        var events = plots[0];
        Assert.Single(events.Points);
        Assert.Equal(1, events.Missing);
        Assert.Null(events.Min);
    }

    [Fact]
    public void ValuesThatAreNotFiniteAreMissing()
    {
        MetricPoint[] metrics =
        [
            new("s3", "", "v", double.NaN, null, double.NaN, double.PositiveInfinity),
            new("s2", "", "v", double.PositiveInfinity, null, null, null),
            new("s1", "", "v", 2, null, 1, 3),
        ];

        var plot = Assert.Single(MetricPlot.Build(metrics, Sessions));

        Assert.Equal(["s1"], plot.Points.Select(p => p.SessionId));
        Assert.Equal(2, plot.Missing);
        // a range that is not finite is no range: the next newest session's is used
        Assert.Equal(1, plot.Min);
        Assert.Equal(3, plot.Max);
    }

    [Fact]
    public void KeepsEachInstanceAndCountsUndatedSessions()
    {
        MetricPoint[] metrics =
        [
            new("s1", "SideCamera", "frame_rate_hz", 60, "Hz", 59, 61),
            new("s1", "FaceCamera", "frame_rate_hz", 59.5, "Hz", 59, 61),
            new("s0", "FaceCamera", "frame_rate_hz", 60, "Hz", 59, 61),
            new("gone", "FaceCamera", "frame_rate_hz", 60, "Hz", 59, 61),
        ];

        var plot = Assert.Single(MetricPlot.Build(metrics, Sessions));

        Assert.Equal(["FaceCamera", "SideCamera"], plot.Instances);
        Assert.Equal(2, plot.Points.Count);
        Assert.Equal(1, plot.Undated);
    }
}
