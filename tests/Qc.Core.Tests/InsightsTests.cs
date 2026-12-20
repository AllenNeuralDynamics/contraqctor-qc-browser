using Qc.Core.Charts;
using Qc.Core.Cache;
using Qc.Core.Insights;
using Qc.Core.Matrix;
using Qc.Core.View;

namespace Qc.Core.Tests;

public class InsightsTests
{
    private static readonly DateOnly W1 = new(2026, 9, 7), W2 = new(2026, 9, 14), W3 = new(2026, 9, 21);

    // ---- rig health ----------------------------------------------------------------------------------------------

    [Fact]
    public void RigHealthSortsByTheNewestWeekWorstFirstAndLeavesGapsEmpty()
    {
        var health = RigHealth.Build(
        [
            new("rig-b", W1, 2, 0), new("rig-b", W3, 4, 1),
            new("rig-a", W3, 2, 2),
            new("rig-c", W2, 3, 3),
            new("rig-d", W3, 1, 0),
            new("rig-e", W3, 4, 1),
        ], byDay: false);

        Assert.Equal([W1, W2, W3], health.Columns);
        Assert.Equal(["rig-a", "rig-b", "rig-e", "rig-d", "rig-c"], health.Rows.Select(r => r.Rig));
        var b = health.Rows[1];
        Assert.Equal(new RigCell(2, 0), b.Cells[0]);
        Assert.Null(b.Cells[1]);
        Assert.Equal(0.25, b.Cells[2]!.Rate);
        Assert.Equal(new DateOnly(2026, 9, 27), health.End(W3));
    }

    [Fact]
    public void RigHealthByDayShowsEveryDayOfTheFilter()
    {
        var from = new DateOnly(2026, 9, 1);
        var health = RigHealth.Build([new("rig-a", new DateOnly(2026, 9, 3), 1, 1)], byDay: true, from, from.AddDays(6));
        Assert.Equal(7, health.Columns.Count);
        Assert.Equal(from, health.Columns[0]);
        Assert.Equal(new DateOnly(2026, 9, 3), health.End(new DateOnly(2026, 9, 3)));
        Assert.True(RigHealth.UseDays(from, from.AddDays(30)));
        Assert.False(RigHealth.UseDays(from, from.AddDays(31)));
        Assert.False(RigHealth.UseDays(null, from));
        Assert.Empty(RigHealth.Build([], byDay: false).Columns);
    }

    // ---- cell -> filter links ------------------------------------------------------------------------------------

    private static readonly MatrixQuery Base = MatrixQuery.Default with
    {
        Range = DateRange.LastMonth, Subjects = ["300001"], Experimenters = ["Ada Example"], Page = 3, Expanded = ["K"],
    };

    [Fact]
    public void ARigCellOpensTheMatrixAtThatRigAndWeekWithOnlyFailingRows()
    {
        var query = InsightLinks.RigCell(Base, "rig-07", W2, W2.AddDays(6));
        Assert.Equal(
            "?from=2026-09-14&to=2026-09-20&rig=rig-07&subject=300001&experimenter=Ada%20Example&failing=1&expand=K",
            query.ToQueryString());
    }

    [Fact]
    public void ACoFailCellOpensTheSessionsWhereBothFailedAsChips()
    {
        var ids = Enumerable.Range(0, 70).Select(i => $"s{i:00}").ToList();
        var query = InsightLinks.CoFail(Base, ids);
        Assert.Equal(InsightCaps.LinkSessions, query.Sessions.Count);
        Assert.Equal("s00", query.Sessions[0]);
        Assert.True(query.OnlyFailing);
        Assert.Equal(0, query.Page);
        Assert.Equal(DateRange.LastMonth, query.Range);
        Assert.StartsWith("?range=30d&subject=300001&experimenter=Ada%20Example&session=s00&session=s01", query.ToQueryString());
    }

    [Fact]
    public void AReleasePointFiltersByContractOnlyWhenGroupedByContract()
    {
        Assert.Equal("?from=2026-09-07&to=2026-09-13&contract=2.0.0&failing=1",
            InsightLinks.VersionWeek(MatrixQuery.Default, VersionField.Contract, "2.0.0", W1).ToQueryString());
        Assert.Equal("?from=2026-09-07&to=2026-09-13&failing=1",
            InsightLinks.VersionWeek(MatrixQuery.Default, VersionField.Contraqctor, "0.6.1", W1).ToQueryString());
        Assert.Equal("?from=2026-09-07&to=2026-09-13&failing=1",
            InsightLinks.VersionWeek(MatrixQuery.Default, VersionField.Contract, "unknown", W1).ToQueryString());
        Assert.Equal("?rig=rig-02", InsightLinks.Rig(MatrixQuery.Default with { Rigs = ["rig-01"] }, "rig-02").ToQueryString());
    }

    // ---- checks that fail together -------------------------------------------------------------------------------

    [Fact]
    public void ClusteringPutsKeysThatFailTogetherNextToEachOther()
    {
        // A fails most; C always fails with A; B and D fail together, apart from A and C
        var pairs = new List<CoFailPair>
        {
            new("A", "A", 10), new("B", "B", 6), new("C", "C", 5), new("D", "D", 6),
            new("A", "C", 5), new("C", "A", 5),
            new("B", "D", 5), new("D", "B", 5),
            new("A", "B", 1), new("B", "A", 1),
        };
        var matrix = CoFailMatrix.Build(pairs);
        Assert.Equal(["A", "C", "B", "D"], matrix.Keys);
        Assert.Equal([10, 5, 6, 6], matrix.Failing);
        Assert.Equal(1.0, matrix.Share(1, 0)); // C -> A: every C failure has A failing
        Assert.Equal(0.5, matrix.Share(0, 1)); // A -> C: half
        Assert.Equal(0, matrix.Share(0, 3));

        // the same input in any order gives the same order
        var again = CoFailMatrix.Build(pairs.AsEnumerable().Reverse().ToList());
        Assert.Equal(matrix.Keys, again.Keys);
    }

    [Fact]
    public void ClusteringBreaksTiesByFailuresThenPosition()
    {
        var both = new int[3, 3];
        both[0, 0] = 2; both[1, 1] = 2; both[2, 2] = 3;
        Assert.Equal([2, 0, 1], CoFailMatrix.Order(both));
        Assert.Empty(CoFailMatrix.Order(new int[0, 0]));
    }

    [Fact]
    public void KeysAreAbbreviated()
    {
        Assert.Equal("frame_rate @ cameras[*]", CoFailMatrix.Abbreviate("CameraQc.test_frame_rate @ cameras[*]"));
        Assert.Equal("check", CoFailMatrix.Abbreviate("Suite.check"));
    }

    // ---- releases ------------------------------------------------------------------------------------------------

    [Fact]
    public void RegressionsAreTheKeysWhoseFailingShareRoseMostAgainstThePreviousVersion()
    {
        var shares = new List<KeyShare>
        {
            new("1.0", "K1", 10, 1), new("1.0", "K2", 10, 5), new("1.0", "K3", 10, 0), new("1.0", "K4", 10, 0),
            new("2.0", "K1", 20, 10), new("2.0", "K2", 20, 2), new("2.0", "K3", 20, 2), new("2.0", "K4", 20, 2), new("2.0", "NEW", 5, 5),
            new("3.0", "K1", 0, 0),
        };
        var regressions = Releases.Regressions(["1.0", "2.0", "3.0"], shares, top: 2);

        Assert.Empty(regressions["1.0"]);
        // K1 rose 0.4; K3 and K4 rose 0.1 (tie: by key); K2 fell; NEW did not run in 1.0
        Assert.Equal(["K1", "K3"], regressions["2.0"].Select(r => r.Key));
        Assert.Equal(0.1, regressions["2.0"][0].Before, 9);
        Assert.Equal(0.5, regressions["2.0"][0].After, 9);
        Assert.Equal(0.4, regressions["2.0"][0].Rise, 9);
        Assert.Empty(regressions["3.0"]);
    }

    [Fact]
    public void VersionsAreChronologicalAndCappedToTheNewest()
    {
        var versions = new List<VersionSummary>
        {
            new("b", 1, 0, new DateOnly(2026, 2, 1), null), new("unknown", 1, 1, null, null),
            new("a", 1, 0, new DateOnly(2026, 1, 1), null), new("c", 1, 0, new DateOnly(2026, 3, 1), null),
        };
        Assert.Equal(["a", "b", "c", "unknown"], Releases.Chronological(versions).Select(v => v.Version));
        Assert.Equal(["c", "unknown"], Releases.Shown(versions, 2).Select(v => v.Version));
    }

    // ---- compare -------------------------------------------------------------------------------------------------

    private static readonly string[] Three = ["r", "x", "y"];

    [Fact]
    public void ComparisonGroupsChecksAsTheSessionPageAndMarksCellsThatDifferFromTheReference()
    {
        var results = new List<CompareResult>
        {
            new("r", "K.same @ e", "Behavior", "", QcStatus.Passed), new("x", "K.same @ e", "Behavior", "", QcStatus.Passed),
            new("y", "K.same @ e", "Behavior", "", QcStatus.Passed),
            new("r", "K.rate @ e", "Behavior", "", QcStatus.Passed), new("x", "K.rate @ e", "Behavior", "", QcStatus.Failed),
            new("y", "K.rate @ e", "Behavior", "", QcStatus.Passed),
            new("r", "C.fps @ cams", "VrCameras", "Side", QcStatus.Warning), new("y", "C.fps @ cams", "VrCameras", "Side", QcStatus.Warning),
            new("x", "C.fps @ cams", "VrCameras", "Side", QcStatus.Warning),
            new("x", "S.new", null, "", QcStatus.Skipped),
            new("other", "K.same @ e", "Behavior", "", QcStatus.Error),
        };
        var c = SessionComparison.Build(Three, results, []);

        Assert.Equal(["Behavior", "VrCameras", "(no group)"], c.Groups.Select(g => g.Group));
        Assert.Equal(["Behavior", "VR cameras", "No group"], c.Groups.Select(g => g.Name));
        Assert.Equal(["K.rate @ e", "K.same @ e"], c.Groups[0].Rows.Select(r => r.Key));
        var rate = c.Groups[0].Rows[0];
        Assert.Equal([QcStatus.Passed, QcStatus.Failed, QcStatus.Passed], rate.Statuses);
        Assert.True(rate.Differs);
        Assert.Equal([false, true, false], Enumerable.Range(0, 3).Select(rate.DiffersAt));
        Assert.Equal("Side", c.Groups[1].Rows[0].Instance);
        Assert.False(c.Groups[1].Rows[0].Differs);
        // a check the reference did not run differs where it ran
        var added = c.Groups[2].Rows[0];
        Assert.Equal([null, QcStatus.Skipped, null], added.Statuses);
        Assert.Equal([false, true, false], Enumerable.Range(0, 3).Select(added.DiffersAt));
        Assert.Equal(2, c.ChecksDiffering);
        Assert.Equal(4, c.Checks);
    }

    [Fact]
    public void ComparisonShowsOnlyRowsThatDifferUntilAskedForAll()
    {
        var results = new List<CompareResult>
        {
            new("r", "A.same", "G1", "", QcStatus.Passed), new("x", "A.same", "G1", "", QcStatus.Passed),
            new("r", "B.same", "G2", "", QcStatus.Failed), new("x", "B.same", "G2", "", QcStatus.Failed),
            new("r", "B.diff", "G2", "", QcStatus.Failed), new("x", "B.diff", "G2", "", QcStatus.Passed),
        };
        var c = SessionComparison.Build(["r", "x"], results, []);

        var shown = c.ShownGroups(all: false);
        Assert.Equal(["G2"], shown.Select(g => g.Group));
        Assert.Equal(["B.diff"], shown[0].Rows.Select(r => r.Key));
        Assert.Equal(["G1", "G2"], c.ShownGroups(all: true).Select(g => g.Group));
        Assert.Equal(2, c.ShownGroups(all: true)[1].Rows.Count);
    }

    [Fact]
    public void ChangingTheReferenceComparesWithTheNewOne()
    {
        var results = new List<CompareResult>
        {
            new("r", "K.a", "G", "", QcStatus.Passed), new("x", "K.a", "G", "", QcStatus.Failed), new("y", "K.a", "G", "", QcStatus.Failed),
        };
        Assert.Equal([false, true, true], Enumerable.Range(0, 3).Select(SessionComparison.Build(["r", "x", "y"], results, []).Groups[0].Rows[0].DiffersAt));

        var selection = CompareSelection.Of(["r", "x", "y"]).WithReference("x");
        Assert.Equal(["x", "r", "y"], selection.Sessions);
        var c = SessionComparison.Build(selection.Sessions, results, []);
        Assert.Equal([QcStatus.Failed, QcStatus.Passed, QcStatus.Failed], c.Groups[0].Rows[0].Statuses);
        Assert.Equal([false, true, false], Enumerable.Range(0, 3).Select(c.Groups[0].Rows[0].DiffersAt));
    }

    [Fact]
    public void ComparisonListsMetricsWithTheirChangeFromTheReference()
    {
        var metrics = new List<MetricRow>
        {
            new("r", "K", "", "same", 1, null, null, null), new("x", "K", "", "same", 1, null, null, null), new("y", "K", "", "same", 1, null, null, null),
            new("r", "K", "", "fps", 60, "Hz", 59, 61), new("x", "K", "", "fps", 52, "Hz", 59, 61), new("y", "K", "", "fps", 60.5, "Hz", 59, 61),
            new("x", "K", "", "only_x", 3, null, 0, 1),
            new("r", "K", "", "nan", double.NaN, null, null, null), new("x", "K", "", "nan", double.NaN, null, null, null),
            new("y", "K", "", "nan", double.NaN, null, null, null),
            new("other", "K", "", "same", 9, null, null, null),
        };
        var c = SessionComparison.Build(Three, [], metrics);

        Assert.Equal(["fps", "nan", "only_x", "same"], c.Metrics.Select(m => m.Name));
        var fps = c.Metrics[0];
        Assert.Equal([60, 52, 60.5], fps.Values);
        Assert.Null(fps.Delta(0));
        Assert.Equal(-8, fps.Delta(1));
        Assert.Equal(0.5, fps.Delta(2));
        Assert.True(fps.Inside(fps.Values[0]));
        Assert.False(fps.Inside(fps.Values[1]));
        Assert.Equal("Hz", fps.Unit);
        var onlyX = c.Metrics[2];
        Assert.Null(onlyX.Delta(1));
        Assert.Equal((0d, 1d), (onlyX.Min, onlyX.Max));
        Assert.False(onlyX.Inside(onlyX.Values[1]));
        Assert.False(c.Metrics[1].Differs);
        Assert.Equal(2, c.MetricsDiffering);
        Assert.Equal(["fps", "only_x"], c.ShownMetrics(all: false).Select(m => m.Name));
        Assert.Equal(4, c.ShownMetrics(all: true).Count);
    }

    // ---- compare: the address ------------------------------------------------------------------------------------

    [Fact]
    public void CompareAddressKeepsTheOrderWithTheReferenceFirst()
    {
        var selection = CompareSelection.Parse("?ref=r&s=x&s=y&root=fixtures%2F");
        Assert.Equal(["r", "x", "y"], selection.Sessions);
        Assert.Equal("r", selection.Reference);
        Assert.True(selection.Ready);
        Assert.Equal(
            [new("ref", "r"), new("s", "x"), new KeyValuePair<string, string>("s", "y")],
            selection.Parameters());
    }

    [Theory]
    [InlineData("a=x&b=y", new[] { "x", "y" })]
    [InlineData("?b=y&a=x", new[] { "x", "y" })]
    [InlineData("a=x", new[] { "x" })]
    [InlineData("ref=r&a=x&b=y", new[] { "r", "y" })]
    [InlineData("s=x&s=y", new[] { "x", "y" })]
    [InlineData("ref=r&s=r&s=&s=x", new[] { "r", "x" })]
    [InlineData("ref=a%20b%2Fc&s=d%26e", new[] { "a b/c", "d&e" })]
    [InlineData("", new string[0])]
    public void CompareAddressReadsTheOldTwoSessionLinksAndDropsEmptiesAndRepeats(string query, string[] sessions)
    {
        Assert.Equal(sessions, CompareSelection.Parse(query).Sessions);
    }

    [Fact]
    public void CompareSelectionTakesTwoToEightSessions()
    {
        var one = CompareSelection.Of(["r"]);
        Assert.False(one.Ready);
        var nine = CompareSelection.Of(Enumerable.Range(1, 9).Select(i => $"s{i}"));
        Assert.Equal(CompareSelection.Most, nine.Sessions.Count);
        Assert.True(nine.Full);
        Assert.Equal(nine, nine.Add("s9"));
        Assert.Equal(["r", "x"], one.Add("x").Sessions);
        Assert.Equal(["r", "x"], one.Add("x").Add("r").Sessions);
    }

    [Fact]
    public void RemovingTheReferenceMakesTheNextOneTheReference()
    {
        var selection = CompareSelection.Of(["r", "x", "y"]);
        Assert.Equal(["x", "y"], selection.Remove("r").Sessions);
        Assert.Equal(["r", "y"], selection.Remove("x").Sessions);
        Assert.Equal(selection, selection.WithReference("missing"));
        Assert.Equal(["y", "r", "x"], selection.WithReference("y").Sessions);
    }

    // ---- rig comparison and metric ranges ------------------------------------------------------------------------

    private static SpreadBox Box(string rig, double median) => new(rig, 3, median - 1, median - 0.5, median, median + 0.5, median + 1);

    [Fact]
    public void RigSpreadSortsByMedianAndCutsToTheRigsFurthestFromTheOverallMedian()
    {
        var few = RigSpread.Build("m", Box("all", 10), [Box("b", 12), Box("a", 9), Box("c", 9)], []);
        Assert.Equal(["a", "c", "b"], few.Rigs.Select(r => r.Rig));
        Assert.False(few.Cut);

        var rigs = Enumerable.Range(1, 40).Select(i => Box($"rig-{i:00}", 10 + (i % 2 == 0 ? i : -i) * 0.1)).ToList();
        var cut = RigSpread.Build("m", Box("all", 10), rigs, ["rig-01"]);
        Assert.True(cut.Cut);
        Assert.Equal(40, cut.TotalRigs);
        Assert.Equal(16, cut.Rigs.Count);
        Assert.Contains(cut.Rigs, r => r.Rig == "rig-01");
        Assert.Contains(cut.Rigs, r => r.Rig == "rig-40");
        Assert.DoesNotContain(cut.Rigs, r => r.Rig == "rig-02");
        Assert.Equal(cut.Rigs.OrderBy(r => r.Median).Select(r => r.Rig), cut.Rigs.Select(r => r.Rig));
    }

    [Fact]
    public void AMetricPlotNotesARangeThatVariesAndFlagsValuesOutsideIt()
    {
        var day = new DateTimeOffset(2026, 9, 7, 9, 0, 0, TimeSpan.Zero);
        SessionColumn Column(string id, int d) => new(id, id + "@1", id, day.AddDays(d), "rig-01", "s");
        var sessions = new List<SessionColumn> { Column("new", 2), Column("old", 1) };
        var plot = MetricPlot.Build(
        [
            new MetricPoint("old", "", "rate", 24, "Hz", 25, 35),
            new MetricPoint("new", "", "rate", 30, "Hz", 26, 34),
        ], sessions)[0];

        Assert.True(plot.RangeVaries);
        Assert.Equal(26, plot.Min);
        Assert.True(plot.Outside(24));
        Assert.True(plot.Outside(35));
        Assert.False(plot.Outside(30));

        var steady = MetricPlot.Build([new MetricPoint("old", "", "x", 1, null, null, null)], sessions)[0];
        Assert.False(steady.RangeVaries);
        Assert.False(steady.Outside(100));
    }

    [Fact]
    public void APointOutsideTheNewestRangeButInsideItsOwnIsToldApartFromAFailure()
    {
        var day = new DateTimeOffset(2026, 9, 7, 9, 0, 0, TimeSpan.Zero);
        SessionColumn Column(string id, int d) => new(id, id + "@1", id, day.AddDays(d), "rig-01", "s");
        var sessions = new List<SessionColumn> { Column("new", 3), Column("old", 2), Column("bad", 1) };
        var plot = MetricPlot.Build(
        [
            new MetricPoint("bad", "", "rate", 36, "Hz", 25, 35),
            new MetricPoint("old", "", "rate", 34.5, "Hz", 25, 35),
            new MetricPoint("new", "", "rate", 30, "Hz", 26, 34),
        ], sessions)[0];

        var byId = plot.Points.ToDictionary(p => p.SessionId);
        Assert.Equal((25.0, 35.0), (byId["old"].Min, byId["old"].Max));
        // outside the newest 26 – 34, inside its own 25 – 35: an older spec, not a failure
        Assert.True(plot.Outside(byId["old"].Value));
        Assert.True(plot.InsideItsOwnRange(byId["old"]));
        // outside both: a real failure
        Assert.False(plot.InsideItsOwnRange(byId["bad"]));
        // inside the newest range: neither
        Assert.False(plot.InsideItsOwnRange(byId["new"]));
        // a point without a recorded range of its own is judged by the newest only
        Assert.False(plot.InsideItsOwnRange(byId["old"] with { Min = null, Max = null }));
    }

    [Fact]
    public void SubjectStatusesParseTheCacheNames()
    {
        Assert.Equal(QcStatus.Error, SubjectTimeline.ParseStatus("error"));
        Assert.Null(SubjectTimeline.ParseStatus(null));
        Assert.Null(SubjectTimeline.ParseStatus("7"));
        Assert.Equal(3, new SubjectTimeline([], 101, 0).Pages);
        Assert.Equal(1, new SubjectTimeline([], 0, 0).Pages);
    }
}
