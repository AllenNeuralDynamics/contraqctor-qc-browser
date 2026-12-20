using Qc.Core.Matrix;

namespace Qc.Core.Tests;

public class ReadableTests
{
    [Theory]
    [InlineData("test_frame_rate", "Frame rate")]
    [InlineData("test_registers_are_monotonicity", "Registers are monotonicity")]
    [InlineData("test_fw_version_matches_reader", "Fw version matches reader")]
    [InlineData("run_qc", "Run qc")]
    [InlineData("test_", "Test")]
    [InlineData("test_QC_events", "QC events")]
    public void ACheckDropsTheTestPrefixAndReadsInSentenceCase(string test, string shown)
    {
        Assert.Equal(shown, Readable.Check(test));
    }

    [Fact]
    public void AKeyIsReadByItsTest()
    {
        Assert.Equal("Frame rate", Readable.CheckOfKey("CameraQc.test_frame_rate @ cameras[*]"));
        Assert.Equal("cameras[*]", Readable.StreamOfKey("CameraQc.test_frame_rate @ cameras[*]"));
        Assert.Equal("", Readable.StreamOfKey("run_qc"));
    }

    [Theory]
    [InlineData("HarpBehavior", "Harp behavior")]
    [InlineData("FaceCamera", "Face camera")]
    [InlineData("behavior.harp_treadmill", "Harp treadmill")]
    [InlineData("behavior_videos[*]", "Behavior videos")]
    [InlineData("events", "Events")]
    [InlineData("(no stream)", "No stream")]
    [InlineData("QCData", "QC data")]
    public void AGroupReadsAsWords(string name, string shown)
    {
        Assert.Equal(shown, Readable.Group(name));
    }
}
