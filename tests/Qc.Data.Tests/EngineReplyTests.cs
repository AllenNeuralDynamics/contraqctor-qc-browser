using Qc.Data.Cache;

namespace Qc.Data.Tests;

public class EngineReplyTests
{
    [Fact]
    public void ParsesRowsByColumnName()
    {
        var rows = EngineReply.Parse("""
            {"ok": true, "columns": ["s", "i", "d", "b", "n", "big"],
             "rows": [["a", 3, 2.5, true, null, "9007199254740993"], ["b", -1, 1e3, false, null, null]]}
            """);

        Assert.Equal(2, rows.Count);
        Assert.Equal("a", rows[0]["s"]);
        Assert.Equal(3L, rows[0]["i"]);
        Assert.Equal(2.5, rows[0]["d"]);
        Assert.Equal(true, rows[0]["b"]);
        Assert.Null(rows[0]["n"]);
        Assert.Equal("9007199254740993", rows[0]["big"]);
        Assert.Equal(-1L, rows[1]["i"]);
        Assert.Equal(1000.0, rows[1]["d"]);
    }

    [Fact]
    public void AListColumnBecomesAList()
    {
        var rows = EngineReply.Parse("""{"ok": true, "columns": ["e"], "rows": [[["Ada Example", "Bo Sample"]], [null]]}""");

        Assert.Equal(new List<object?> { "Ada Example", "Bo Sample" }, rows[0]["e"]);
        Assert.Null(rows[1]["e"]);
    }

    [Fact]
    public void AnEmptyResultHasNoRows()
    {
        Assert.Empty(EngineReply.Parse("""{"ok": true, "columns": [], "rows": []}"""));
    }

    [Fact]
    public void AnErrorBecomesAQueryEngineException()
    {
        var error = Assert.Throws<QueryEngineException>(() => EngineReply.Parse("""{"ok": false, "error": "Catalog Error: no table x"}"""));

        Assert.Equal("Catalog Error: no table x", error.Message);
    }

    [Fact]
    public void ANetworkErrorSaysWhatIsLikelyBehindIt()
    {
        var error = Assert.Throws<QueryEngineException>(() => EngineReply.Parse("""{"ok": false, "error": "NetworkError when attempting to fetch resource."}"""));

        Assert.Contains("CORS", error.Message);
    }
}
