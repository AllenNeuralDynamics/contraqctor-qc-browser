using System.Text;
using Qc.Core.Matrix;
using Qc.Core.Results;

namespace Qc.Core.Tests;

public class ResultDisplayTests
{
    private static ResultsFile Parse(string results) =>
        ResultsJson.Parse($$"""{"format_version": 1, "created": "2026-01-05T00:00:00Z", "results": [{{results}}]}""");

    private static ResultEntry Entry(string body) => Parse(body).Results.Single();

    [Fact]
    public void GroupsResultsByGroupThenSuiteInTheOrderTheyRan()
    {
        var file = Parse("""
            {"group": "Behavior", "suite": "a.EventsQc", "test": "t1", "status": "passed", "key": "k1"},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t2", "status": "failed", "key": "k2"},
            {"group": "Behavior", "suite": "a.SessionQc", "test": "t3", "status": "passed", "key": "k3"},
            {"group": "Behavior", "suite": "a.EventsQc", "test": "t4", "status": "error", "key": "k4"},
            {"group": null, "suite": "a.Other", "test": "t5", "status": "skipped", "key": "k5"}
            """);

        var sections = ResultDisplay.Sections(file.Results);

        Assert.Equal(["Behavior", "Cameras", ResultDisplay.NoGroup], sections.Select(s => s.Group));
        Assert.Equal(["a.EventsQc", "a.SessionQc"], sections[0].Suites.Select(s => s.Suite));
        Assert.Equal(["t1", "t4"], sections[0].Suites[0].Results.Select(r => r.Test));
        Assert.Equal(new Summary { Passed = 2, Error = 1 }, sections[0].Summary);
    }

    [Fact]
    public void HidingPassedLeavesOutPassedAndSkippedResultsAndEmptySuitesButKeepsGroupCounts()
    {
        var file = Parse("""
            {"group": "Behavior", "suite": "a.EventsQc", "test": "t1", "status": "passed", "key": "k1"},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t2", "status": "failed", "key": "k2"},
            {"group": "Behavior", "suite": "a.SessionQc", "test": "t3", "status": "passed", "key": "k3"},
            {"group": "Behavior", "suite": "a.EventsQc", "test": "t4", "status": "warning", "key": "k4"},
            {"group": null, "suite": "a.Other", "test": "t5", "status": "skipped", "key": "k5"}
            """);
        var sections = ResultDisplay.Sections(file.Results);

        var shown = ResultDisplay.WithoutPassed(sections);

        Assert.Equal(["Behavior", "Cameras"], shown.Select(s => s.Group));
        Assert.Equal(["a.EventsQc"], shown[0].Suites.Select(s => s.Suite));
        Assert.Equal(["t4"], shown[0].Suites[0].Results.Select(r => r.Test));
        Assert.Equal(new Summary { Passed = 2, Warning = 1 }, shown[0].Summary);
        Assert.Equal((2, 1), ResultDisplay.Hidden(file.Results));
    }

    [Fact]
    public void HidingPassedStillShowsTheResultAskedForByKey()
    {
        var file = Parse("""
            {"group": "Behavior", "suite": "a.EventsQc", "test": "t1", "status": "passed", "key": "k1"},
            {"group": "Behavior", "suite": "a.EventsQc", "test": "t2", "status": "passed", "key": "k2"}
            """);

        var shown = ResultDisplay.WithoutPassed(ResultDisplay.Sections(file.Results), keep: "k2");

        Assert.Equal(["t2"], shown.Single().Suites.Single().Results.Select(r => r.Test));
        Assert.Equal((1, 0), ResultDisplay.Hidden(file.Results, keep: "k2"));
        Assert.Empty(ResultDisplay.WithoutPassed(ResultDisplay.Sections(file.Results)));
    }

    [Theory]
    [InlineData(QcStatus.Failed, false, 1, true)]
    [InlineData(QcStatus.Warning, false, 1, true)]
    [InlineData(QcStatus.Error, false, 2, false)]
    [InlineData(QcStatus.Passed, false, 1, false)]
    [InlineData(QcStatus.Skipped, false, 0, false)]
    [InlineData(QcStatus.Passed, true, 3, true)]
    public void ARowStartsOpenWhenAskedForOrWhenItIsTheOnlyProblem(QcStatus status, bool highlighted, int problemRows, bool open)
    {
        Assert.Equal(open, ResultDisplay.OpenByDefault(status, highlighted, problemRows));
    }

    [Fact]
    public void ResultsOfOneCheckWithTheSameMessageAreOneRowWithTheirInstances()
    {
        var file = Parse("""
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t1", "status": "error", "message": "no video", "key": "k1", "stream": {"path": ["cameras"], "instance": ["Face"]}},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t1", "status": "error", "message": "no video", "key": "k1", "stream": {"path": ["cameras"], "instance": ["Side"]}},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t1", "status": "error", "message": "other", "key": "k1", "stream": {"path": ["cameras"], "instance": ["Top"]}},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t2", "status": "passed", "message": "no video", "key": "k2", "stream": {"path": ["cameras"], "instance": ["Face"]}},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t1", "status": "failed", "message": "no video", "key": "k1", "stream": {"path": ["cameras"], "instance": ["Back"]}},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t3", "status": "failed", "message": "same", "key": "k3"},
            {"group": "Cameras", "suite": "a.CameraQc", "test": "t3", "status": "failed", "message": "same", "key": "k3"}
            """);

        var rows = ResultDisplay.Rows(ResultDisplay.Sections(file.Results).Single());

        Assert.Equal([2, 1, 1, 1, 1, 1], rows.Select(r => r.Count));
        Assert.Equal(["Face", "Side"], rows[0].Instances);
        Assert.Equal("Top", rows[1].Instances.Single());
        // another status is another row; results without an instance are never merged
        Assert.Equal(QcStatus.Failed, rows[3].First.Status);
        Assert.Equal(["k3", "k3"], rows.Skip(4).Select(r => r.First.Key));
    }

    [Fact]
    public void ProblemsOfDifferentChecksWithTheIdenticalMessageAreOneBlock()
    {
        var file = Parse("""
            {"group": "FaceCamera", "suite": "a.Video", "test": "t1", "status": "error", "message": "No video file", "key": "k1"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t2", "status": "failed", "message": "shape", "key": "k2"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t3", "status": "error", "message": " No video file ", "key": "k3"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t4", "status": "failed", "message": "No video file", "key": "k4"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t5", "status": "passed", "message": "ok", "key": "k5"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t6", "status": "passed", "message": "ok", "key": "k6"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t7", "status": "error", "message": "No video file", "key": "k7", "stream": {"path": ["c"], "instance": ["A"]}},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t7", "status": "error", "message": "No video file", "key": "k7", "stream": {"path": ["c"], "instance": ["B"]}},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t8", "status": "error", "message": "", "key": "k8"},
            {"group": "FaceCamera", "suite": "a.Video", "test": "t9", "status": "error", "message": "", "key": "k9"}
            """);

        var blocks = ResultDisplay.Blocks(ResultDisplay.Sections(file.Results).Single());

        // the three errors with one message are one block, where the first ran; the same-check instances stay one row (×2)
        Assert.Equal(["k1", "k3", "k7"], blocks[0].Rows.Select(r => r.First.Key));
        Assert.True(blocks[0].Merged);
        Assert.Equal(2, blocks[0].Rows[2].Count);
        // another status, passed results and empty messages are never merged
        Assert.Equal(["k2", "k4", "k5", "k6", "k8", "k9"], blocks.Skip(1).Select(b => b.First.First.Key));
        Assert.All(blocks.Skip(1), b => Assert.False(b.Merged));
    }

    [Fact]
    public void MetricRowsJoinValuesWithTheirSpecs()
    {
        var entry = Entry("""
            {"suite": "s", "test": "t", "status": "failed", "key": "k",
             "metrics": {"rate_hz": 40.5, "n": 900, "ok": true, "none": null},
             "metric_specs": {"rate_hz": {"unit": "Hz", "min": 25, "max": 35}, "spec_only": {"unit": "s"}}}
            """);

        var rows = ResultDisplay.MetricRows(entry);

        Assert.Equal(
        [
            new MetricRow("rate_hz", "40.5", "Hz", 25, 35, OutOfRange: true),
            new MetricRow("n", "900", null, null, null, OutOfRange: false),
            new MetricRow("ok", "true", null, null, null, OutOfRange: false),
            new MetricRow("none", "–", null, null, null, OutOfRange: false),
            new MetricRow("spec_only", "–", "s", null, null, OutOfRange: false),
        ], rows);
    }

    [Theory]
    [InlineData("image/png", ArtifactKind.Image)]
    [InlineData("IMAGE/SVG+XML", ArtifactKind.Image)]
    [InlineData("video/mp4", ArtifactKind.Video)]
    [InlineData("text/html; charset=utf-8", ArtifactKind.Html)]
    [InlineData("text/plain", ArtifactKind.Text)]
    [InlineData("application/json", ArtifactKind.Text)]
    [InlineData("text/csv", ArtifactKind.Csv)]
    [InlineData("application/octet-stream", ArtifactKind.Download)]
    [InlineData("", ArtifactKind.Download)]
    public void ArtifactsAreShownByMediaType(string mediaType, ArtifactKind kind)
    {
        Assert.Equal(kind, ResultDisplay.Kind(mediaType));
    }

    [Fact]
    public void TableColumnsAreTheKeysInOrderOfFirstAppearance()
    {
        var entry = Entry("""
            {"suite": "s", "test": "t", "status": "passed", "key": "k",
             "tables": {"errors": [{"register": 1, "count": 3}, {"register": "<b>x</b>", "note": null, "more": [1, 2]}]}}
            """);
        var table = entry.Tables["errors"];

        Assert.Equal(["register", "count", "note", "more"], ResultDisplay.Columns(table));
        Assert.Equal("<b>x</b>", ResultDisplay.Cell(table[1]["register"]));
        Assert.Equal("", ResultDisplay.Cell(table[1]["note"]));
        Assert.Equal("[1,2]", ResultDisplay.Cell(table[1]["more"]));
        Assert.Equal("3", ResultDisplay.Cell(table[0]["count"]));
    }

    [Fact]
    public void TextIsCappedAtTheLimitAndJsonIsIndentedWhenComplete()
    {
        var big = Encoding.UTF8.GetBytes(new string('a', 300));
        var capped = ResultDisplay.Text(big, "text/plain", limit: 200);
        Assert.Equal(200, capped.Text.Length);
        Assert.True(capped.Truncated);

        var json = ResultDisplay.Text(Encoding.UTF8.GetBytes("""{"a":[1,2]}"""), "application/json", limit: 200);
        Assert.False(json.Truncated);
        Assert.Equal("{\n  \"a\": [\n    1,\n    2\n  ]\n}", json.Text.ReplaceLineEndings("\n"));

        var broken = ResultDisplay.Text(Encoding.UTF8.GetBytes("{not json"), "application/json", limit: 200);
        Assert.Equal("{not json", broken.Text);
    }

    [Fact]
    public void CsvIsParsedWithQuotesAndCappedInRows()
    {
        var csv = ResultDisplay.Csv("name,note\r\na,\"x, \"\"y\"\"\"\nb,\"two\nlines\"\nc,3\n", maxRows: 2);

        Assert.Equal(["name", "note"], csv.Header);
        Assert.Equal([["a", "x, \"y\""], ["b", "two\nlines"]], csv.Rows);
        Assert.True(csv.Truncated);

        var all = ResultDisplay.Csv("h\n1\n2", maxRows: 500);
        Assert.Equal([["1"], ["2"]], all.Rows);
        Assert.False(all.Truncated);
    }

    [Fact]
    public void HeaderReadsTheSessionAndRigMetadata()
    {
        var file = ResultsJson.Parse("""
            {"format_version": 1, "created": "2026-01-05T00:00:00Z",
             "contract": {"name": "Ds", "version": "1.1.0"},
             "session": {"subject": "100001", "session_name": "100001_x", "date": "2026-01-05T10:15:00Z"},
             "rig": {"rig_name": "rig-a"}, "results": []}
            """);

        var header = ResultDisplay.Header(file);

        Assert.Equal("100001", header.Subject);
        Assert.Equal("100001_x", header.SessionName);
        Assert.Equal("rig-a", header.Rig);
        Assert.Equal(new DateTimeOffset(2026, 1, 5, 10, 15, 0, TimeSpan.Zero), header.Date);
        Assert.Equal("Ds 1.1.0", header.Contract);

        var bare = ResultDisplay.Header(ResultsJson.Parse("""{"format_version": 1, "created": "2026-01-05T00:00:00Z", "session": {"date": 3}}"""));
        Assert.Null(bare.Subject);
        Assert.Null(bare.Rig);
        Assert.Null(bare.Date);
        Assert.Null(bare.Contract);
    }
}
