using Qc.Core.View;

namespace Qc.Core.Tests;

public class MatrixQueryTests
{
    private static readonly TimeZoneInfo Pacific = TimeZoneInfo.CreateCustomTimeZone("test-8", TimeSpan.FromHours(-8), "test-8", "test-8");

    private static readonly DateOnly Today = new(2026, 3, 15);

    [Fact]
    public void ExperimentersSessionsAndThePresetMakeTheRoundTrip()
    {
        var query = MatrixQuery.AllTime with
        {
            Rigs = ["rig-a"],
            Experimenters = ["Ada Example", "Bo O'Sample"],
            Sessions = ["rig-a_100001_2026-01-05"],
            Range = DateRange.Last3Days,
        };

        var text = query.ToQueryString();

        Assert.Equal("?range=3d&rig=rig-a&experimenter=Ada%20Example&experimenter=Bo%20O%27Sample&session=rig-a_100001_2026-01-05", text);
        var back = MatrixQuery.Parse(text);
        Assert.Equal(DateRange.Last3Days, back.Range);
        Assert.Equal(["Ada Example", "Bo O'Sample"], back.Experimenters);
        Assert.Equal(["rig-a_100001_2026-01-05"], back.Sessions);
        Assert.True(back.SameSessions(query));
        Assert.False(back.SameSessions(query with { Sessions = [] }));
        Assert.False(back.SameSessions(query with { Range = DateRange.All }));
        Assert.False(back.SameSessions(query with { Experimenters = ["Ada Example"] }));
    }

    [Theory]
    [InlineData("today", DateRange.Today)]
    [InlineData("3d", DateRange.Last3Days)]
    [InlineData("7d", DateRange.LastWeek)]
    [InlineData("30d", DateRange.LastMonth)]
    public void EachPresetIsKeptAsThePresetNotAsDates(string token, DateRange range)
    {
        var query = MatrixQuery.Parse("range=" + token);

        Assert.Equal(range, query.Range);
        Assert.Null(query.From);
        Assert.Null(query.To);
        // the default range is not written
        Assert.Equal(range == MatrixQuery.Default.Range ? "" : "?range=" + token, query.ToQueryString());
    }

    [Fact]
    public void AnAddressWithoutDatesShowsTheLastWeek()
    {
        var query = MatrixQuery.Parse("?root=http%3A%2F%2Fx%2F&rig=a");

        Assert.Equal(DateRange.LastWeek, query.Range);
        Assert.Equal(DateRange.LastWeek, MatrixQuery.Parse("").Range);
        Assert.Equal((Today.AddDays(-6), Today), query.Days(Today));
        Assert.Equal("?rig=a", query.ToQueryString());
    }

    [Fact]
    public void AllTimeIsWrittenSinceItIsNotTheDefault()
    {
        Assert.Equal("?range=all", MatrixQuery.AllTime.ToQueryString());
        var back = MatrixQuery.Parse("range=all&rig=a");
        Assert.Equal(DateRange.All, back.Range);
        Assert.Equal((null, null), back.Days(Today));
        Assert.Null(back.ToFilter(TimeZoneInfo.Utc, Today).From);
        Assert.Equal("?range=all&rig=a", back.ToQueryString());
    }

    [Fact]
    public void DatesWithoutAPresetAreACustomRange()
    {
        var query = MatrixQuery.Parse("to=2026-02-01");

        Assert.Equal(DateRange.All, query.Range);
        Assert.Equal(new DateOnly(2026, 2, 1), query.To);
        Assert.Equal("?to=2026-02-01", query.ToQueryString());
    }

    [Fact]
    public void APresetWinsOverDatesGivenWithItAndAnUnknownPresetIsIgnored()
    {
        Assert.Equal("?range=today", MatrixQuery.Parse("from=2026-01-01&to=2026-01-02&range=today").ToQueryString());
        Assert.Equal("?from=2026-01-01", MatrixQuery.Parse("from=2026-01-01&range=2w").ToQueryString());
    }

    [Fact]
    public void OlderAddressesStillWork()
    {
        var query = MatrixQuery.Parse("from=2026-01-05&to=2026-01-07&rig=rig-a&subject=100001");

        Assert.Equal(DateRange.All, query.Range);
        Assert.Equal(new DateOnly(2026, 1, 5), query.From);
        Assert.Equal(["rig-a"], query.Rigs);
        Assert.Equal(["100001"], query.Subjects);
        Assert.Empty(query.Experimenters);
        Assert.Empty(query.Sessions);
        Assert.Equal("?from=2026-01-05&to=2026-01-07&rig=rig-a&subject=100001", query.ToQueryString());
    }

    [Fact]
    public void APresetCountsBackFromTodayInTheFilter()
    {
        var filter = (MatrixQuery.Default with { Range = DateRange.LastWeek, Experimenters = ["Ada"], Sessions = ["s1"] })
            .ToFilter(TimeZoneInfo.Utc, Today);

        Assert.Equal(new DateTimeOffset(2026, 3, 9, 0, 0, 0, TimeSpan.Zero), filter.From);
        Assert.Equal(new DateTimeOffset(2026, 3, 16, 0, 0, 0, TimeSpan.Zero).AddTicks(-1), filter.To);
        Assert.Equal(["Ada"], filter.Experimenters);
        Assert.Equal(["s1"], filter.Sessions);
    }

    [Fact]
    public void AnEmptyAddressIsTheDefaultView()
    {
        var query = MatrixQuery.Parse("");

        Assert.Null(query.From);
        Assert.Null(query.To);
        Assert.Empty(query.Rigs);
        Assert.Empty(query.Subjects);
        Assert.Null(query.Contract);
        Assert.False(query.OnlyFailing);
        Assert.Equal(0, query.Page);
        Assert.Empty(query.Expanded);
        Assert.Empty(query.Collapsed);
        Assert.Equal("", query.ToQueryString());
    }

    [Fact]
    public void ReadsEveryParameter()
    {
        var query = MatrixQuery.Parse(
            "?root=http%3A%2F%2Fx%2F&from=2026-01-05&to=2026-01-07&rig=rig-a&rig=O%27Brien+2&subject=100001&contract=1.0.0"
            + "&failing=1&page=3&expand=CameraQc.test_frame_rate%20%40%20cameras%5B*%5D&collapse=events&collapse=%28no%20stream%29");

        Assert.Equal(new DateOnly(2026, 1, 5), query.From);
        Assert.Equal(new DateOnly(2026, 1, 7), query.To);
        Assert.Equal(["rig-a", "O'Brien 2"], query.Rigs);
        Assert.Equal(["100001"], query.Subjects);
        Assert.Equal("1.0.0", query.Contract);
        Assert.True(query.OnlyFailing);
        Assert.Equal(2, query.Page);
        Assert.Equal(["CameraQc.test_frame_rate @ cameras[*]"], query.Expanded);
        Assert.Equal(["events", "(no stream)"], query.Collapsed);
    }

    [Theory]
    [InlineData("from=yesterday")]
    [InlineData("page=0")]
    [InlineData("page=-2")]
    [InlineData("page=x")]
    [InlineData("failing=no")]
    [InlineData("rig=")]
    [InlineData("contract=")]
    public void IgnoresValuesItCannotRead(string text)
    {
        Assert.Equal("", MatrixQuery.Parse(text).ToQueryString());
    }

    [Fact]
    public void WritesTheAddressBackInAFixedOrderKeepingOtherParametersFirst()
    {
        var query = MatrixQuery.AllTime with
        {
            From = new DateOnly(2026, 1, 5),
            Rigs = ["rig-a", "O'Brien 2"],
            Contract = "1.0.0",
            OnlyFailing = true,
            Page = 1,
            Expanded = ["CameraQc.test_frame_rate @ cameras[*]"],
            Collapsed = ["events"],
        };

        Assert.Equal(
            "?root=http%3A%2F%2Fx%2F&from=2026-01-05&rig=rig-a&rig=O%27Brien%202&contract=1.0.0&failing=1&page=2"
            + "&expand=CameraQc.test_frame_rate%20%40%20cameras%5B%2A%5D&collapse=events",
            query.ToQueryString([new("root", "http://x/")]));
    }

    [Fact]
    public void RoundTripsThroughTheAddress()
    {
        var query = MatrixQuery.AllTime with
        {
            To = new DateOnly(2026, 2, 1),
            Subjects = ["a&b=c", "d+e"],
            Expanded = ["k @ s"],
        };

        var back = MatrixQuery.Parse(query.ToQueryString());

        Assert.Equal(query.To, back.To);
        Assert.Equal(query.Subjects, back.Subjects);
        Assert.Equal(query.Expanded, back.Expanded);
    }

    [Fact]
    public void OtherParametersAreReadFromTheAddress()
    {
        Assert.Equal(
            [new KeyValuePair<string, string>("root", "http://x/")],
            MatrixQuery.OtherParameters("?root=http%3A%2F%2Fx%2F&rig=a&page=2"));
    }

    [Fact]
    public void TheFilterAsksForOneSessionMoreThanAPageToKnowIfThereAreOlderOnes()
    {
        var filter = (MatrixQuery.AllTime with { Page = 2 }).ToFilter(TimeZoneInfo.Utc, Today);

        Assert.Equal(MatrixQuery.PageSize + 1, filter.Limit);
        Assert.Equal(2 * MatrixQuery.PageSize, filter.Offset);
        Assert.Null(filter.From);
        Assert.Null(filter.To);
    }

    [Theory]
    [InlineData("page=2147483647")]
    [InlineData("page=100001")]
    public void CapsThePageSoTheOffsetCannotOverflow(string text)
    {
        var query = MatrixQuery.Parse(text);
        var filter = query.ToFilter(TimeZoneInfo.Utc, Today);

        Assert.Equal(MatrixQuery.MaxPage - 1, query.Page);
        Assert.Equal((MatrixQuery.MaxPage - 1) * MatrixQuery.PageSize, filter.Offset);
        Assert.True(filter.Offset > 0);
    }

    [Fact]
    public void TheFilterBoundsAreWholeDaysInTheGivenZone()
    {
        var query = MatrixQuery.AllTime with
        {
            From = new DateOnly(2026, 1, 5),
            To = new DateOnly(2026, 1, 7),
            Rigs = ["rig-a"],
            Subjects = ["100001"],
            Contract = "1.0.0",
        };

        var filter = query.ToFilter(Pacific, Today);

        Assert.Equal(new DateTimeOffset(2026, 1, 5, 8, 0, 0, TimeSpan.Zero), filter.From);
        Assert.Equal(new DateTimeOffset(2026, 1, 8, 8, 0, 0, TimeSpan.Zero).AddTicks(-1), filter.To);
        Assert.Equal(["rig-a"], filter.Rigs);
        Assert.Equal(["100001"], filter.Subjects);
        Assert.Equal("1.0.0", filter.ContractVersion);
    }

    [Fact]
    public void SameSessionsIgnoresWhatOnlyChangesTheRows()
    {
        var query = MatrixQuery.Default with { Rigs = ["rig-a"] };

        Assert.True(query.SameSessions(query with { Rigs = ["rig-a"], OnlyFailing = true, Expanded = ["k"], Collapsed = ["g"] }));
        Assert.False(query.SameSessions(query with { Rigs = ["rig-b"] }));
        Assert.False(query.SameSessions(query with { Page = 1 }));
        Assert.False(query.SameSessions(query with { Contract = "2" }));
    }

    [Fact]
    public void TogglingAListValueAddsOrRemovesIt()
    {
        Assert.Equal(["a", "b"], MatrixQuery.Toggle(["a"], "b"));
        Assert.Equal(["b"], MatrixQuery.Toggle(["a", "b"], "a"));
    }
}
