using Qc.Core.Agent;
using Qc.Core.View;

namespace Qc.Core.Tests;

public class AgentPromptTests
{
    [Fact]
    public void TheSystemPromptIsTheSameEveryTime() => Assert.Equal(AgentPrompt.System(), AgentPrompt.System());

    [Theory]
    [InlineData("sessions")]
    [InlineData("results")]
    [InlineData("metrics")]
    [InlineData("session_date")]
    [InlineData("rig_name")]
    [InlineData("artifact_count")]
    [InlineData("stream_path")]
    [InlineData("{SuiteClassName}.{test} @ {stream.path}")]
    [InlineData("[*]")]
    [InlineData("@ ungrouped")]
    [InlineData("error, failed, warning, passed, skipped")]
    [InlineData("/-joined")]
    [InlineData("query_cache")]
    [InlineData("show_view")]
    [InlineData("show_insight(view, filters, sessions)")]
    [InlineData("`cofail`")]
    [InlineData("`compare`")]
    [InlineData("run_python")]
    [InlineData("get_session_results")]
    public void TheSystemPromptDescribesTheCacheAndTheRules(string text) => Assert.Contains(text, AgentPrompt.System());

    [Fact]
    public void EveryCacheColumnIsDescribed()
    {
        var prompt = AgentPrompt.System();
        foreach (var column in new[]
                 {
                     "run_id", "session_id", "asset_name", "location", "created", "contract_name", "contract_version",
                     "contraqctor_version", "passed", "failed", "warning", "skipped", "error", "subject_id", "session_name",
                     "computer_name", "experimenter", "key", "group", "suite", "test", "instance", "status", "message", "name", "value",
                     "unit", "min", "max",
                 })
        {
            Assert.Contains($"`{column}`", prompt);
        }
    }

    [Fact]
    public void TheCacheComesBeforeTheRawResults()
    {
        var prompt = AgentPrompt.System();
        Assert.Contains("Always start with the cache: query_cache first", prompt);
        Assert.Contains("Only then read the raw QC results of specific sessions with get_session_results", prompt);
    }

    [Fact]
    public void NothingIsInferredFromSessionNames()
    {
        var prompt = AgentPrompt.System();
        Assert.Contains("Never infer anything (subject, date, rig, experimenter) from a session id, asset name or session name", prompt);
        Assert.Contains("When they are null, the value is unknown: say so rather than guessing.", prompt);
    }

    [Theory]
    [InlineData("`range`")]
    [InlineData("`experimenters`")]
    [InlineData("`sessions`")]
    [InlineData("`7d`")]
    public void TheNewShowViewFiltersAreDescribed(string text) => Assert.Contains(text, AgentPrompt.System());

    [Fact]
    public void TheViewContextDescribesThePresetExperimentersAndSessions()
    {
        var query = MatrixQuery.Default with { Range = DateRange.LastWeek, Experimenters = ["Ada Example"], Sessions = ["s1"] };
        var text = AgentPrompt.ViewContext(query, new DateOnly(2026, 12, 19));
        Assert.Contains("date range last week (range 7d: 2026-12-13 to 2026-12-19)", text);
        Assert.Contains("experimenters Ada Example", text);
        Assert.Contains("sessions s1", text);
    }

    [Fact]
    public void TheViewContextNamesTheFiltersAndTheDate()
    {
        var query = MatrixQuery.AllTime with { From = new DateOnly(2026, 1, 1), Rigs = ["rig-a", "rig-b"], OnlyFailing = true };
        var text = AgentPrompt.ViewContext(query, new DateOnly(2026, 12, 19));
        Assert.Contains("Today's date: 2026-12-19", text);
        Assert.Contains("from 2026-01-01", text);
        Assert.Contains("rigs rig-a, rig-b", text);
        Assert.Contains("only failing rows", text);

        Assert.Contains("no filters", AgentPrompt.ViewContext(MatrixQuery.AllTime, new DateOnly(2026, 12, 19)));
        Assert.Contains("date range last week", AgentPrompt.ViewContext(MatrixQuery.Default, new DateOnly(2026, 12, 19)));
    }
}
