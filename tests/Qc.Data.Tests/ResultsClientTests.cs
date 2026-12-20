using System.Net;
using Qc.Core.Results;
using Qc.Data.Results;

namespace Qc.Data.Tests;

public class ResultsClientTests
{
    private const string Root = "https://data.example.org/qc/";

    private static string ResultsWithKeys(params string?[] keys)
    {
        var entries = keys.Select((key, i) =>
        {
            var keyMember = key is null ? "" : $", \"key\": \"{key}\"";
            return $$"""{"suite": "pkg.Qc", "test": "test_{{i}}", "status": "passed"{{keyMember}}}""";
        });
        return $$"""
            {"format_version": 1, "created": "2026-12-19T10:00:00Z", "contraqctor_version": "0.6.1",
             "summary": {"passed": {{keys.Length}}, "failed": 0, "warning": 0, "skipped": 0, "error": 0},
             "results": [{{string.Join(", ", entries)}}]}
            """;
    }

    [Fact]
    public async Task GetReadsTheResultsOfAnAsset()
    {
        var http = new FakeHandler().Respond(Root + "asset_1/contraqctor_qc/results.json", ResultsWithKeys("Qc.test_0", "Qc.test_1"));
        var client = new ResultsClient(new HttpClient(http), new Uri(Root));

        var file = await client.GetAsync("asset_1");

        Assert.Equal("0.6.1", file.ContraqctorVersion);
        Assert.Equal(["Qc.test_0", "Qc.test_1"], file.Results.Select(r => r.Key));
    }

    [Fact]
    public async Task GetUsesAbsoluteUrisFromTheRootNotTheBaseAddress()
    {
        var http = new FakeHandler().Respond(Root + "asset_1/contraqctor_qc/results.json", ResultsWithKeys("k"));
        var client = new ResultsClient(new HttpClient(http) { BaseAddress = new Uri("https://app.example.org/browser/") }, new Uri(Root));

        await client.GetAsync("asset_1");

        Assert.Equal(Root + "asset_1/contraqctor_qc/results.json", Assert.Single(http.Requests).AbsoluteUri);
    }

    [Fact]
    public async Task GetDropsEntriesWithoutAKeyAndWarns()
    {
        var http = new FakeHandler().Respond(Root + "asset_1/contraqctor_qc/results.json", ResultsWithKeys("Qc.test_0", null, "", "Qc.test_3"));
        var logger = new ListLogger<ResultsClient>();
        var client = new ResultsClient(new HttpClient(http), new Uri(Root), logger);

        var file = await client.GetAsync("asset_1");

        Assert.Equal(["Qc.test_0", "Qc.test_3"], file.Results.Select(r => r.Key));
        var warning = Assert.Single(logger.Warnings);
        Assert.Contains("2", warning);
        Assert.Contains("asset_1", warning);
        Assert.Contains("test_1", warning);
    }

    [Fact]
    public async Task GetDoesNotWarnWhenEveryEntryHasAKey()
    {
        var http = new FakeHandler().Respond(Root + "asset_1/contraqctor_qc/results.json", ResultsWithKeys("a", "b"));
        var logger = new ListLogger<ResultsClient>();

        await new ResultsClient(new HttpClient(http), new Uri(Root), logger).GetAsync("asset_1");

        Assert.Empty(logger.Warnings);
    }

    [Fact]
    public async Task GetReportsAMissingResultsFileWithItsUrl()
    {
        var client = new ResultsClient(new HttpClient(new FakeHandler()), new Uri(Root));

        var error = await Assert.ThrowsAsync<HttpRequestException>(() => client.GetAsync("asset_1"));

        Assert.Equal(HttpStatusCode.NotFound, error.StatusCode);
        Assert.Contains(Root + "asset_1/contraqctor_qc/results.json", error.Message);
    }

    [Fact]
    public void ArtifactUriJoinsRootAssetFolderAndPath()
    {
        var client = new ResultsClient(new HttpClient(), new Uri(Root));
        var artifact = new Artifact { Name = "asset", Path = "assets/Behavior.test_event_plot.asset.png" };

        Assert.Equal(
            new Uri("https://data.example.org/qc/asset_1/contraqctor_qc/assets/Behavior.test_event_plot.asset.png"),
            client.ArtifactUri("asset_1", artifact));
    }

    [Fact]
    public void ArtifactUriEscapesSegmentsAndAddsTheMissingSlash()
    {
        var client = new ResultsClient(new HttpClient(), new Uri("http://localhost:8000"));
        var artifact = new Artifact { Path = "assets/a plot#1.png" };

        Assert.Equal(
            "http://localhost:8000/my%20asset/contraqctor_qc/assets/a%20plot%231.png",
            client.ArtifactUri("my asset", artifact).AbsoluteUri);
    }

    [Theory]
    [InlineData("../../secret.json")]
    [InlineData("assets//a.png")]
    [InlineData("")]
    public void ArtifactUriRejectsPathsLeavingTheResultsFolder(string path)
    {
        var client = new ResultsClient(new HttpClient(), new Uri(Root));

        Assert.Throws<InvalidDataException>(() => client.ArtifactUri("asset_1", new Artifact { Path = path }));
    }

    [Fact]
    public async Task ReadArtifactReturnsAtMostOneByteMoreThanTheLimit()
    {
        var url = Root + "asset_1/contraqctor_qc/assets/log.txt";
        var http = new FakeHandler().Respond(url, new string('x', 50));
        var client = new ResultsClient(new HttpClient(http), new Uri(Root));
        var artifact = new Artifact { Path = "assets/log.txt", MediaType = "text/plain" };

        Assert.Equal(11, (await client.ReadArtifactAsync("asset_1", artifact, limit: 10)).Length);
        Assert.Equal(50, (await client.ReadArtifactAsync("asset_1", artifact, limit: 100)).Length);
    }

    [Fact]
    public async Task ReadArtifactReportsAMissingFileWithItsUrl()
    {
        var client = new ResultsClient(new HttpClient(new FakeHandler()), new Uri(Root));

        var error = await Assert.ThrowsAsync<HttpRequestException>(
            () => client.ReadArtifactAsync("asset_1", new Artifact { Path = "assets/gone.csv" }, limit: 10));

        Assert.Contains(Root + "asset_1/contraqctor_qc/assets/gone.csv", error.Message);
        Assert.Contains("404", error.Message);
    }
}
