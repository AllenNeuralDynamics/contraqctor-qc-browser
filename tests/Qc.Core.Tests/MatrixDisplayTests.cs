using Qc.Core.Matrix;

namespace Qc.Core.Tests;

public class MatrixDisplayTests
{
    private const string Camera = "CameraQc.test_frames @ Behavior.Cameras[*]";
    private const string Clock = "HarpQc.test_clock @ Behavior.Harp";
    private const string Drift = "HarpQc.test_drift @ Behavior.Harp";
    private const string Log = "LogQc.test_log @ ungrouped";

    private static readonly SessionColumn[] Columns =
    [
        new("s1", "r1", "asset_1", new DateTimeOffset(2026, 1, 5, 23, 30, 0, TimeSpan.Zero), "rig-a", "100"),
        new("s2", "r2", "asset_2", null, null, "100"),
    ];

    private static readonly ResultCellInput[] Inputs =
    [
        new("s1", Camera, "Behavior.Cameras", "FaceCamera", QcStatus.Passed, "fine"),
        new("s1", Camera, "Behavior.Cameras", "SideCamera", QcStatus.Failed, "dropped frames"),
        new("s2", Camera, "Behavior.Cameras", "FaceCamera", QcStatus.Passed, null),
        new("s1", Clock, "Behavior.Harp", "", QcStatus.Warning, "late"),
        new("s2", Clock, "Behavior.Harp", "", QcStatus.Error, "crashed"),
        new("s1", Drift, "Behavior.Harp", "", QcStatus.Passed, null),
        new("s2", Log, null, "", QcStatus.Skipped, null),
    ];

    private static Matrix.Matrix Build() => MatrixBuilder.Build(Columns, Inputs, expandInstances: true);

    private static string[] Labels(IReadOnlyList<VisibleGroup> groups) =>
        groups.SelectMany(g => g.Rows.Select(r => r.Row.Instance is null ? r.Row.Key : r.Row.Key + "/" + r.Row.Instance)).ToArray();

    [Fact]
    public void HidesInstanceRowsOfKeysThatAreNotExpanded()
    {
        var groups = MatrixDisplay.Visible(Build(), expanded: [], onlyFailing: false);

        Assert.Equal(["Behavior.Cameras", "Behavior.Harp", MatrixBuilder.NoStreamGroup], groups.Select(g => g.Group.StreamPath));
        Assert.Equal([Camera, Clock, Drift, Log], Labels(groups));
        var camera = groups[0].Rows.Single();
        Assert.True(camera.HasInstances);
        Assert.False(camera.Expanded);
        Assert.False(groups[1].Rows[0].HasInstances);
    }

    [Fact]
    public void ShowsInstanceRowsAfterAnExpandedKey()
    {
        var groups = MatrixDisplay.Visible(Build(), expanded: [Camera], onlyFailing: false);

        Assert.Equal([Camera, Camera + "/FaceCamera", Camera + "/SideCamera", Clock, Drift, Log], Labels(groups));
        Assert.True(groups[0].Rows[0].Expanded);
    }

    [Fact]
    public void OnlyFailingKeepsRowsWithAFailedOrErrorCell()
    {
        var groups = MatrixDisplay.Visible(Build(), expanded: [Camera], onlyFailing: true);

        Assert.Equal([Camera, Camera + "/SideCamera", Clock], Labels(groups));
    }

    [Fact]
    public void AGroupSummarisesEachSessionByItsWorstCheck()
    {
        var groups = MatrixDisplay.Visible(Build(), expanded: [], onlyFailing: false);

        Assert.Equal([QcStatus.Warning, QcStatus.Error], groups[1].Cells);
        Assert.Equal([null, QcStatus.Skipped], groups[2].Cells);
        Assert.Equal(2, groups[1].Checks);
    }

    [Fact]
    public void AGroupKeepsItsCountsWhenOnlyFailingRowsAreShown()
    {
        var harp = MatrixDisplay.Visible(Build(), expanded: [], onlyFailing: true).Single(g => g.Group.StreamPath == "Behavior.Harp");

        Assert.Equal(2, harp.Checks);
        Assert.Single(harp.Rows);
    }

    [Theory]
    [InlineData("CameraQc.test_frames @ Behavior.Cameras[*]", "CameraQc.test_frames")]
    [InlineData("entry.run_qc @ pipeline", "entry.run_qc")]
    [InlineData("no stream label", "no stream label")]
    public void TheShortKeyDropsTheStreamLabel(string key, string expected)
    {
        Assert.Equal(expected, MatrixDisplay.ShortKey(key));
    }

    [Theory]
    [InlineData("CameraQc.test_frames @ Behavior.Cameras[*]", "CameraQc", "test_frames")]
    [InlineData("pkg.mod.Suite.test_x @ s", "pkg.mod.Suite", "test_x")]
    [InlineData("run_qc @ pipeline", "", "run_qc")]
    public void SplitsTheShortKeyIntoSuiteAndTest(string key, string suite, string test)
    {
        Assert.Equal((suite, test), MatrixDisplay.SplitKey(key));
    }

    [Theory]
    [InlineData(QcStatus.Passed, "✓")]
    [InlineData(QcStatus.Warning, "!")]
    [InlineData(QcStatus.Failed, "✕")]
    [InlineData(QcStatus.Error, "‼")]
    [InlineData(QcStatus.Skipped, "•")]
    [InlineData(null, "–")]
    public void EachStatusHasItsSymbol(QcStatus? status, string symbol)
    {
        Assert.Equal(symbol, MatrixDisplay.Symbol(status));
    }

    [Theory]
    [InlineData(QcStatus.Passed, "✓", false)]
    [InlineData(QcStatus.Skipped, "•", false)]
    [InlineData(null, "", false)]
    [InlineData(QcStatus.Warning, "!", true)]
    [InlineData(QcStatus.Failed, "✕", true)]
    [InlineData(QcStatus.Error, "‼", true)]
    public void ACellShowsEveryStatusAndNothingWhenNotRun(QcStatus? status, string symbol, bool problem)
    {
        Assert.Equal(symbol, MatrixDisplay.CellSymbol(status));
        Assert.Equal(problem, MatrixDisplay.IsProblem(status));
    }

    [Fact]
    public void TheTipOfASingleResultGivesItsStatusMessageAndSession()
    {
        var tip = MatrixDisplay.Tip(Columns[0], new MatrixCell(QcStatus.Warning, 1, 0), [Inputs[3]], TimeZoneInfo.Utc);

        Assert.Equal("warning\nlate\nasset_1, rig rig-a, 2026-01-05 23:30", tip);
    }

    [Fact]
    public void TheTipOfSeveralInstancesListsEachOne()
    {
        var tip = MatrixDisplay.Tip(Columns[0], new MatrixCell(QcStatus.Failed, 2, 1), [Inputs[1], Inputs[0]], TimeZoneInfo.Utc);

        Assert.Equal(
            "failed, 2 instances, 1 failing\nFaceCamera: passed, fine\nSideCamera: failed, dropped frames\nasset_1, rig rig-a, 2026-01-05 23:30",
            tip);
    }

    [Fact]
    public void TheTipOfAMissingCheckSaysItIsNotInTheSession()
    {
        var tip = MatrixDisplay.Tip(Columns[1], new MatrixCell(null, 0, 0), [], TimeZoneInfo.Utc);

        Assert.Equal("not in this session\nasset_2, rig unknown, unknown date", tip);
    }

    [Fact]
    public void TheTipShowsTheDateInTheGivenZone()
    {
        var zone = TimeZoneInfo.CreateCustomTimeZone("test+2", TimeSpan.FromHours(2), "test+2", "test+2");

        var tip = MatrixDisplay.Tip(Columns[0], new MatrixCell(QcStatus.Passed, 1, 0), [Inputs[5]], zone);

        Assert.Equal("passed\nasset_1, rig rig-a, 2026-01-06 01:30", tip);
    }

    [Fact]
    public void ASessionWithoutMetadataShowsUnknownForItsDayRigSubjectAndExperimenter()
    {
        // Columns[1] has no session date, rig, subject or experimenter: its metadata could not be read
        Assert.Equal("unknown", MatrixDisplay.Day(Columns[1], TimeZoneInfo.Utc));
        Assert.Equal("unknown", MatrixDisplay.Rig(Columns[1]));
        Assert.Equal("unknown", MatrixDisplay.Subject(Columns[1] with { SubjectId = null }));
        Assert.Equal("unknown", MatrixDisplay.Experimenters(Columns[1]));
        Assert.Equal("Ada Example", MatrixDisplay.Experimenters(Columns[1] with { Experimenters = "Ada Example" }));
        Assert.Equal("01-05", MatrixDisplay.Day(Columns[0], TimeZoneInfo.Utc));
        Assert.Equal("rig-a", MatrixDisplay.Rig(Columns[0]));
    }
}
