using Qc.Core.Matrix;

namespace Qc.Core.Tests;

public class MatrixBuilderTests
{
    private const string Camera = "CameraQc.test_frames @ Behavior.Cameras[*]";
    private const string Clock = "HarpQc.test_clock @ Behavior.Harp";
    private const string Ungrouped = "LogQc.test_log @ ungrouped";

    private static readonly SessionColumn[] Columns =
    [
        new("s1", "r1", "asset_1", null, "rig-a", "100"),
        new("s2", "r2", "asset_2", null, "rig-b", "100"),
    ];

    private static readonly ResultCellInput[] Inputs =
    [
        new("s1", Camera, "Behavior.Cameras", "FaceCamera", QcStatus.Passed, null),
        new("s1", Camera, "Behavior.Cameras", "SideCamera", QcStatus.Failed, "dropped frames"),
        new("s2", Camera, "Behavior.Cameras", "FaceCamera", QcStatus.Passed, null),
        new("s1", Clock, "Behavior.Harp", "", QcStatus.Warning, null),
        new("s2", Ungrouped, null, "", QcStatus.Skipped, null),
    ];

    private static MatrixRow Row(Matrix.Matrix matrix, string key, string? instance = null) =>
        matrix.Groups.SelectMany(g => g.Rows).Single(r => r.Key == key && r.Instance == instance);

    [Fact]
    public void AggregatesInstancesPerSession()
    {
        var row = Row(MatrixBuilder.Build(Columns, Inputs, expandInstances: false), Camera);

        Assert.Equal(new MatrixCell(QcStatus.Failed, 2, 1), row.Cells[0]);
        Assert.Equal(new MatrixCell(QcStatus.Passed, 1, 0), row.Cells[1]);
        Assert.Equal("Behavior.Cameras", row.StreamPath);
        Assert.Equal(0.5, row.FailRate);
        Assert.Equal(2, row.Coverage);
    }

    [Fact]
    public void KeysAbsentFromASessionGetNullCells()
    {
        var row = Row(MatrixBuilder.Build(Columns, Inputs, expandInstances: false), Clock);

        Assert.Equal(new MatrixCell(QcStatus.Warning, 1, 0), row.Cells[0]);
        Assert.Equal(new MatrixCell(null, 0, 0), row.Cells[1]);
        Assert.Equal(1, row.Coverage);
        Assert.Equal(0.0, row.FailRate);
    }

    [Fact]
    public void ExpandedInstancesGetSortedRowsUnderTheirAggregate()
    {
        var matrix = MatrixBuilder.Build(Columns, Inputs, expandInstances: true);
        var cameraRows = matrix.Groups.Single(g => g.StreamPath == "Behavior.Cameras").Rows;

        Assert.Equal([null, "FaceCamera", "SideCamera"], cameraRows.Select(r => r.Instance));
        Assert.All(cameraRows, r => Assert.Equal(Camera, r.Key));

        var side = cameraRows[2];
        Assert.Equal(new MatrixCell(QcStatus.Failed, 1, 1), side.Cells[0]);
        Assert.Equal(new MatrixCell(null, 0, 0), side.Cells[1]);
        Assert.Equal(1, side.Coverage);
        Assert.Equal(1.0, side.FailRate);

        var face = cameraRows[1];
        Assert.Equal(2, face.Coverage);
        Assert.Equal(0.0, face.FailRate);
    }

    [Fact]
    public void KeysWithoutInstancesAreNotExpanded()
    {
        var matrix = MatrixBuilder.Build(Columns, Inputs, expandInstances: true);

        Assert.Single(matrix.Groups.Single(g => g.StreamPath == "Behavior.Harp").Rows);
    }

    [Fact]
    public void WithoutExpansionThereAreOnlyAggregateRows()
    {
        var matrix = MatrixBuilder.Build(Columns, Inputs, expandInstances: false);

        Assert.All(matrix.Groups.SelectMany(g => g.Rows), r => Assert.Null(r.Instance));
    }

    [Fact]
    public void GroupsAreSortedWithNoStreamLast()
    {
        var matrix = MatrixBuilder.Build(Columns, Inputs, expandInstances: false);

        Assert.Equal(["Behavior.Cameras", "Behavior.Harp", MatrixBuilder.NoStreamGroup], matrix.Groups.Select(g => g.StreamPath));
        Assert.Equal("(no stream)", MatrixBuilder.NoStreamGroup);
        Assert.Null(Row(matrix, Ungrouped).StreamPath);
    }

    [Fact]
    public void GroupWorstIsWorstOfItsRows()
    {
        var inputs = Inputs.Append(new("s2", "CameraQc.test_sync @ Behavior.Cameras[*]", "Behavior.Cameras", "FaceCamera", QcStatus.Error, null));
        var matrix = MatrixBuilder.Build(Columns, inputs, expandInstances: false);

        Assert.Equal(QcStatus.Error, matrix.Groups.Single(g => g.StreamPath == "Behavior.Cameras").Worst);
        Assert.Equal(QcStatus.Warning, matrix.Groups.Single(g => g.StreamPath == "Behavior.Harp").Worst);
        Assert.Equal(QcStatus.Skipped, matrix.Groups.Single(g => g.StreamPath == MatrixBuilder.NoStreamGroup).Worst);
        // Both sessions have a failing cell in the camera group.
        Assert.Equal(1.0, matrix.Groups.Single(g => g.StreamPath == "Behavior.Cameras").FailRate);
    }

    [Fact]
    public void ColumnsKeepTheGivenOrder()
    {
        var reversed = Columns.Reverse().ToArray();
        var matrix = MatrixBuilder.Build(reversed, Inputs, expandInstances: false);

        Assert.Equal(["s2", "s1"], matrix.Columns.Select(c => c.SessionId));
        Assert.Equal(new MatrixCell(QcStatus.Passed, 1, 0), Row(matrix, Camera).Cells[0]);
    }

    [Fact]
    public void ResultsForUnknownSessionsAreIgnored()
    {
        var inputs = Inputs.Append(new("s9", Clock, "Behavior.Harp", "", QcStatus.Failed, null));
        var row = Row(MatrixBuilder.Build(Columns, inputs, expandInstances: false), Clock);

        Assert.Equal(1, row.Coverage);
        Assert.Equal(2, row.Cells.Count);
    }

    [Fact]
    public void WorstFollowsSeverityOrder()
    {
        Assert.Equal(QcStatus.Error, QcStatuses.Worst([QcStatus.Skipped, QcStatus.Error, QcStatus.Failed]));
        Assert.Equal(QcStatus.Failed, QcStatuses.Worst([QcStatus.Warning, QcStatus.Failed, QcStatus.Passed]));
        Assert.Equal(QcStatus.Warning, QcStatuses.Worst([QcStatus.Passed, QcStatus.Warning]));
        Assert.Equal(QcStatus.Passed, QcStatuses.Worst([QcStatus.Skipped, QcStatus.Passed]));
        Assert.Equal(QcStatus.Skipped, QcStatuses.Worst([QcStatus.Skipped]));
        Assert.Throws<ArgumentException>(() => QcStatuses.Worst([]));
    }
}
