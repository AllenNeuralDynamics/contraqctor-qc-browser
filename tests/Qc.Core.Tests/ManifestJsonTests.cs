using System.Text.Json;
using Qc.Core.Cache;

namespace Qc.Core.Tests;

public class ManifestJsonTests
{
    [Fact]
    public void ParsesTablesAndUpdatedAndIgnoresRetiredAndUnknownKeys()
    {
        var manifest = ManifestJson.Parse("""
            {
              "format_version": 1,
              "tables": {
                "sessions": ["sessions/part-1.parquet", "sessions/part-2.parquet"],
                "results": ["results/part-1.parquet"],
                "metrics": [],
                "future_table": ["future/part-1.parquet"]
              },
              "updated": "2026-12-19T10:11:12.123456+00:00",
              "retired": [{"path": "sessions/part-0.parquet", "retired": "2026-12-18T00:00:00+00:00"}],
              "something_new": {"a": 1}
            }
            """);

        Assert.Equal(1, manifest.FormatVersion);
        Assert.Equal(["sessions/part-1.parquet", "sessions/part-2.parquet"], manifest.Tables["sessions"]);
        Assert.Equal(["results/part-1.parquet"], manifest.Tables["results"]);
        Assert.Empty(manifest.Tables["metrics"]);
        Assert.Equal(new DateTimeOffset(2026, 12, 19, 10, 11, 12, TimeSpan.Zero).AddTicks(1_234_560), manifest.Updated);
        Assert.DoesNotContain(manifest.Tables.Values.SelectMany(p => p), p => p.Contains("part-0", StringComparison.Ordinal));
    }

    [Fact]
    public void MissingTablesAndNullUpdatedAreEmpty()
    {
        var manifest = ManifestJson.Parse("""{"format_version": 1, "updated": null}""");

        Assert.Empty(manifest.Tables["sessions"]);
        Assert.Empty(manifest.Tables["results"]);
        Assert.Empty(manifest.Tables["metrics"]);
        Assert.Null(manifest.Updated);
    }

    [Fact]
    public void KeepsAnUnknownFormatVersion()
    {
        Assert.Equal(2, ManifestJson.Parse("""{"format_version": 2, "tables": {}}""").FormatVersion);
    }

    [Theory]
    [InlineData("[]")]
    [InlineData("""{"tables": {}}""")]
    [InlineData("""{"format_version": "1"}""")]
    [InlineData("""{"format_version": 1, "tables": {"sessions": [1]}}""")]
    [InlineData("not json")]
    public void RejectsMalformedManifests(string json)
    {
        Assert.ThrowsAny<JsonException>(() => ManifestJson.Parse(json));
    }
}
