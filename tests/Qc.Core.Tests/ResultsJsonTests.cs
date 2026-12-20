using System.Text.Json;
using Qc.Core.Matrix;
using Qc.Core.Results;

namespace Qc.Core.Tests;

public class ResultsJsonTests
{
    private static string FixturePath(params string[] parts) =>
        Path.Combine([AppContext.BaseDirectory, "fixtures", "results", .. parts]);

    private static ResultsFile ParseExample() =>
        ResultsJson.Parse(File.ReadAllText(FixturePath("example", "contraqctor_qc", "results.json")));

    [Fact]
    public void ParsesExampleHeader()
    {
        var file = ParseExample();

        Assert.Equal(1, file.FormatVersion);
        Assert.Equal("0.6.1", file.ContraqctorVersion);
        Assert.Equal(new DateTimeOffset(2026, 12, 20, 1, 7, 48, TimeSpan.Zero).AddTicks(1_499_300), file.Created);
        Assert.NotNull(file.Contract);
        Assert.Equal("ExampleDataset", file.Contract.Name);
        Assert.Equal("1.0.0", file.Contract.Version);
        Assert.NotNull(file.Session);
        Assert.Equal("000000", file.Session.Value.GetProperty("subject").GetString());
        Assert.NotNull(file.Rig);
        Assert.Equal("example-rig", file.Rig.Value.GetProperty("rig_name").GetString());
    }

    [Fact]
    public void ParsesExampleSummary()
    {
        var summary = ParseExample().Summary;

        Assert.Equal(2, summary.Passed);
        Assert.Equal(1, summary.Failed);
        Assert.Equal(1, summary.Warning);
        Assert.Equal(1, summary.Skipped);
        Assert.Equal(1, summary.Error);
    }

    [Fact]
    public void ParsesExampleStatusesMatchingSummary()
    {
        var file = ParseExample();

        Assert.Equal(6, file.Results.Count);
        Assert.Equal(file.Summary.Passed, file.Results.Count(r => r.Status == QcStatus.Passed));
        Assert.Equal(file.Summary.Failed, file.Results.Count(r => r.Status == QcStatus.Failed));
        Assert.Equal(file.Summary.Warning, file.Results.Count(r => r.Status == QcStatus.Warning));
        Assert.Equal(file.Summary.Skipped, file.Results.Count(r => r.Status == QcStatus.Skipped));
        Assert.Equal(file.Summary.Error, file.Results.Count(r => r.Status == QcStatus.Error));
    }

    [Fact]
    public void ParsesExampleEntryFields()
    {
        var results = ParseExample().Results;

        var drift = results.Single(r => r.Test == "test_clock_drift");
        Assert.Equal("Behavior", drift.Group);
        Assert.Equal("example.qc.EventsQc", drift.Suite);
        Assert.NotNull(drift.Stream);
        Assert.Equal(["events"], drift.Stream.Path);
        Assert.Empty(drift.Stream.Instance);
        Assert.Equal("Clock drift is higher than usual.", drift.Message);
        Assert.Equal(4.2, drift.Metrics["drift_ms"].GetDouble());
        Assert.Null(drift.Data);
        Assert.Null(drift.Error);
        Assert.Equal("EventsQc.test_clock_drift @ events", drift.Key);

        var rate = results.Single(r => r.Test == "test_event_rate");
        var spec = rate.MetricSpecs["rate_hz"];
        Assert.Equal("Hz", spec.Unit);
        Assert.Equal(25.0, spec.Min);
        Assert.Equal(35.0, spec.Max);

        var errored = results.Single(r => r.Status == QcStatus.Error);
        Assert.NotNull(errored.Error);
        Assert.False(string.IsNullOrEmpty(errored.Error.Type));
    }

    [Fact]
    public void ParsesExampleArtifacts()
    {
        var artifact = Assert.Single(ParseExample().Results.SelectMany(r => r.Artifacts));

        Assert.Equal("asset", artifact.Name);
        Assert.Equal("matplotlib-png", artifact.Codec);
        Assert.Equal("image/png", artifact.MediaType);
        Assert.Equal("assets/Behavior.test_event_plot.asset.png", artifact.Path);
        Assert.True(File.Exists(FixturePath("example", "contraqctor_qc", artifact.Path)));
    }

    private const string Minimal = """
        {
          "format_version": 2,
          "brand_new_field": {"anything": [1, 2, 3]},
          "created": "2026-05-07T19:32:56Z",
          "contraqctor_version": "9.9.9",
          "contract": null,
          "session": null,
          "rig": null,
          "summary": {"passed": 0, "failed": 1, "warning": 0, "skipped": 0, "error": 0},
          "results": [
            {
              "group": null,
              "suite": "pkg.mod.CameraQc",
              "test": "test_frames",
              "stream": {"path": ["Behavior", "Cameras"], "instance": ["FaceCamera"]},
              "status": "FAILED",
              "message": null,
              "description": null,
              "another_unknown": true,
              "metrics": {"dropped": 3, "ok": false, "missing": null},
              "tables": {"gaps": [{"start": 1.5, "label": "a"}]},
              "data": {"nested": [1, "two"]},
              "key": "Stored key, not derived @ anywhere"
            }
          ]
        }
        """;

    [Fact]
    public void ParsesFutureFormatVersionAndIgnoresUnknownFields()
    {
        var file = ResultsJson.Parse(Minimal);

        Assert.Equal(2, file.FormatVersion);
        Assert.Null(file.Contract);
        Assert.Null(file.Session);
        Assert.Null(file.Rig);
        var entry = Assert.Single(file.Results);
        Assert.Equal(QcStatus.Failed, entry.Status);
        Assert.Null(entry.Group);
        Assert.Equal(["FaceCamera"], entry.Stream!.Instance);
        Assert.Equal("Stored key, not derived @ anywhere", entry.Key);
        Assert.Equal(JsonValueKind.False, entry.Metrics["ok"].ValueKind);
        Assert.Equal(JsonValueKind.Null, entry.Metrics["missing"].ValueKind);
        Assert.Equal(1.5, entry.Tables["gaps"][0]["start"].GetDouble());
        Assert.NotNull(entry.Data);
        Assert.Equal(JsonValueKind.Object, entry.Data.Value.ValueKind);
        Assert.Empty(entry.MetricSpecs);
        Assert.Empty(entry.Artifacts);
    }

    [Theory]
    [InlineData("passed", QcStatus.Passed)]
    [InlineData("Failed", QcStatus.Failed)]
    [InlineData("WARNING", QcStatus.Warning)]
    [InlineData("skipped", QcStatus.Skipped)]
    [InlineData("error", QcStatus.Error)]
    public void MapsStatusCaseInsensitively(string text, QcStatus expected)
    {
        var json = Minimal.Replace("\"FAILED\"", $"\"{text}\"");

        Assert.Equal(expected, ResultsJson.Parse(json).Results[0].Status);
    }

    [Fact]
    public void ReadsKeysFromTheFixture()
    {
        var keys = ParseExample().Results.Select(r => r.Key);

        Assert.Equal(
        [
            "EventsQc.test_clock_drift @ events",
            "EventsQc.test_event_plot @ events",
            "EventsQc.test_event_rate @ events",
            "EventsQc.test_parse_events @ events",
            "EventsQc.test_register_errors @ events",
            "EventsQc.test_video_sync @ events",
        ], keys);
    }

    [Fact]
    public void KeyIsReadVerbatimEvenWhenItDisagreesWithTheStream()
    {
        var json = Minimal
            .Replace("\"stream\": {\"path\": [\"Behavior\", \"Cameras\"], \"instance\": [\"FaceCamera\"]}", "\"stream\": null")
            .Replace("Stored key, not derived @ anywhere", "CameraQc.test_frames @ Behavior.Cameras[*]");

        Assert.Equal("CameraQc.test_frames @ Behavior.Cameras[*]", ResultsJson.Parse(json).Results[0].Key);
    }
}
