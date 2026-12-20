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
                     "computer_name", "key", "group", "suite", "test", "instance", "status", "message", "name", "value",
                     "unit", "min", "max",
                 })
        {
            Assert.Contains($"`{column}`", prompt);
        }
    }

    [Fact]
    public void TheViewContextNamesTheFiltersAndTheDate()
    {
        var query = MatrixQuery.Default with { From = new DateOnly(2026, 1, 1), Rigs = ["rig-a", "rig-b"], OnlyFailing = true };
        var text = AgentPrompt.ViewContext(query, new DateOnly(2026, 12, 19));
        Assert.Contains("Today's date: 2026-12-19", text);
        Assert.Contains("from 2026-01-01", text);
        Assert.Contains("rigs rig-a, rig-b", text);
        Assert.Contains("only failing rows", text);

        Assert.Contains("no filters", AgentPrompt.ViewContext(MatrixQuery.Default, new DateOnly(2026, 12, 19)));
    }
}
