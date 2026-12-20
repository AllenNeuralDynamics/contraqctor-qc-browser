namespace Qc.Data.Tests;

public class DataRootOptionsTests
{
    private const string Base = "https://org.github.io/contraqctor-qc-browser/";
    private const string Configured = "https://bucket.s3.amazonaws.com/vr-foraging/contraqctor-qc/";

    [Fact]
    public void UsesTheConfiguredRootWithoutAQueryParameter()
    {
        var options = DataRootOptions.Resolve(Base + "session/x?rig=a", Base, Configured);

        Assert.Equal(new Uri(Configured), options.Root);
    }

    [Fact]
    public void TheRootQueryParameterWins()
    {
        var options = DataRootOptions.Resolve(Base + "?rig=a&root=http%3A%2F%2Flocalhost%3A8000%2F#top", Base, Configured);

        Assert.Equal("http://localhost:8000/", options.Root.AbsoluteUri);
    }

    [Fact]
    public void AnUnescapedRootQueryParameterWorksToo()
    {
        var options = DataRootOptions.Resolve(Base + "?root=http://localhost:8000/qc", Base, Configured);

        Assert.Equal("http://localhost:8000/qc/", options.Root.AbsoluteUri);
    }

    [Theory]
    [InlineData("https://bucket.s3.amazonaws.com/qc", "https://bucket.s3.amazonaws.com/qc/")]
    [InlineData("https://bucket.s3.amazonaws.com/qc/", "https://bucket.s3.amazonaws.com/qc/")]
    [InlineData("http://localhost:8000", "http://localhost:8000/")]
    [InlineData("data", Base + "data/")]
    public void AppendsATrailingSlashAndResolvesRelativeRoots(string configured, string expected)
    {
        Assert.Equal(expected, DataRootOptions.Resolve(Base, Base, configured).Root.AbsoluteUri);
    }

    [Theory]
    [InlineData("?root=")]
    [InlineData("?root=ftp%3A%2F%2Fhost%2Fqc%2F")]
    [InlineData("?other=1")]
    public void IgnoresAnEmptyOrUnsupportedQueryParameter(string query)
    {
        Assert.Equal(new Uri(Configured), DataRootOptions.Resolve(Base + query, Base, Configured).Root);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("file:///c:/data/")]
    public void FailsWithoutAUsableRoot(string? configured)
    {
        var error = Assert.Throws<InvalidOperationException>(() => DataRootOptions.Resolve(Base, Base, configured));
        Assert.Contains("DataRoot", error.Message);
    }
}
