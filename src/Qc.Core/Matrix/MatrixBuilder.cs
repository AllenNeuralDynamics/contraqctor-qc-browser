namespace Qc.Core.Matrix;

/// <summary>A session shown as a matrix column.</summary>
/// <remarks>
/// Rig, subject, date and experimenters come only from the session's metadata columns; null means unknown.
/// They are never derived from the session id, asset name or session name.
/// </remarks>
/// <param name="Experimenters">The session's experimenters, joined by <c>", "</c>; null when unknown.</param>
/// <param name="Location">
/// The session's results folder relative to the data root (the cache's <c>location</c>); null when unknown,
/// in which case the folder is <paramref name="AssetName"/>.
/// </param>
public sealed record SessionColumn(
    string SessionId,
    string RunId,
    string AssetName,
    DateTimeOffset? Date,
    string? RigName,
    string? SubjectId,
    string? Experimenters = null,
    string? Location = null);

/// <summary>One result of one session, as input to the matrix.</summary>
/// <param name="Instance">Dynamic collection instance name; empty when the stream has no instance.</param>
public sealed record ResultCellInput(
    string SessionId,
    string Key,
    string? StreamPath,
    string Instance,
    QcStatus Status,
    string? Message,
    string? Group = null,
    int ArtifactCount = 0);

/// <summary>A matrix cell.</summary>
/// <param name="Status">Worst status over the session's instances; null when the check did not run in that session.</param>
/// <param name="Instances">Number of results rolled into the cell.</param>
/// <param name="Failing">Number of those results that failed or errored.</param>
public sealed record MatrixCell(QcStatus? Status, int Instances, int Failing);

/// <summary>A matrix row: one check (or one instance of a check) across sessions.</summary>
/// <param name="Instance">Instance name; null for the aggregate row of a key.</param>
/// <param name="Cells">One cell per column, in column order.</param>
/// <param name="FailRate">Sessions with a failing cell divided by <paramref name="Coverage"/> (0 when it never ran).</param>
/// <param name="Coverage">Number of sessions where the check ran.</param>
public sealed record MatrixRow(
    string Key,
    string? StreamPath,
    string? Instance,
    IReadOnlyList<MatrixCell> Cells,
    double FailRate,
    int Coverage);

/// <summary>Rows sharing a stream path or a recorded QC group.</summary>
/// <param name="StreamPath">The stream path, QC group, or <see cref="MatrixBuilder.NoStreamGroup"/>.</param>
/// <param name="Worst">Worst status over the group's cells; null when no cell has a status.</param>
/// <param name="FailRate">Sessions with any failing cell in the group divided by sessions where any of its checks ran.</param>
public sealed record MatrixGroup(
    string StreamPath,
    QcStatus? Worst,
    double FailRate,
    IReadOnlyList<MatrixRow> Rows);

/// <summary>The cross-session matrix: rows are checks, columns are sessions.</summary>
public sealed record Matrix(IReadOnlyList<SessionColumn> Columns, IReadOnlyList<MatrixGroup> Groups);

/// <summary>Builds the cross-session <see cref="Matrix"/>.</summary>
public static class MatrixBuilder
{
    /// <summary>Name of the group holding checks without a stream; always the last group.</summary>
    public const string NoStreamGroup = "(no stream)";

    private static readonly MatrixCell Empty = new(null, 0, 0);

    /// <summary>
    /// Builds the matrix. Columns keep the given order; results for sessions not in
    /// <paramref name="columns"/> are ignored. Groups are ordered by label, ignoring case, with
    /// <see cref="NoStreamGroup"/> last; rows within a group are ordered by key (ordinal).
    /// </summary>
    /// <param name="expandInstances">
    /// When true, each key with named instances gets one row per instance name (sorted) right after
    /// its aggregate row.
    /// </param>
    public static Matrix Build(
        IReadOnlyList<SessionColumn> columns,
        IEnumerable<ResultCellInput> results,
        bool expandInstances)
    {
        var columnIndex = new Dictionary<string, int>(StringComparer.Ordinal);
        for (var i = 0; i < columns.Count; i++)
        {
            columnIndex.TryAdd(columns[i].SessionId, i);
        }

        var byKey = results
            .Where(r => columnIndex.ContainsKey(r.SessionId))
            .GroupBy(r => r.Key, StringComparer.Ordinal);

        var rowsByGroup = new Dictionary<string, List<MatrixRow>>(StringComparer.Ordinal);
        foreach (var keyResults in byKey.OrderBy(g => g.Key, StringComparer.Ordinal))
        {
            var streamPath = keyResults.Select(r => r.StreamPath).FirstOrDefault(p => !string.IsNullOrWhiteSpace(p));
            var groupName = streamPath
                ?? keyResults.Select(r => r.Group).FirstOrDefault(g => !string.IsNullOrWhiteSpace(g))
                ?? NoStreamGroup;
            if (!rowsByGroup.TryGetValue(groupName, out var rows))
            {
                rows = [];
                rowsByGroup[groupName] = rows;
            }

            rows.Add(BuildRow(keyResults.Key, streamPath, null, keyResults, columns.Count, columnIndex));

            if (expandInstances)
            {
                var instances = keyResults
                    .Select(r => r.Instance)
                    .Where(i => i.Length > 0)
                    .Distinct(StringComparer.Ordinal)
                    .Order(StringComparer.Ordinal);
                foreach (var instance in instances)
                {
                    var instanceResults = keyResults.Where(r => r.Instance == instance);
                    rows.Add(BuildRow(keyResults.Key, streamPath, instance, instanceResults, columns.Count, columnIndex));
                }
            }
        }

        var groups = rowsByGroup
            .OrderBy(g => g.Key == NoStreamGroup ? 1 : 0)
            .ThenBy(g => g.Key, StringComparer.OrdinalIgnoreCase)
            .Select(g => BuildGroup(g.Key, g.Value, columns.Count))
            .ToList();

        return new Matrix(columns, groups);
    }

    private static MatrixRow BuildRow(
        string key,
        string? streamPath,
        string? instance,
        IEnumerable<ResultCellInput> results,
        int columnCount,
        Dictionary<string, int> columnIndex)
    {
        var cells = new MatrixCell[columnCount];
        Array.Fill(cells, Empty);
        foreach (var session in results.GroupBy(r => columnIndex[r.SessionId]))
        {
            var statuses = session.Select(r => r.Status).ToList();
            cells[session.Key] = new MatrixCell(
                QcStatuses.Worst(statuses),
                statuses.Count,
                statuses.Count(QcStatuses.IsFailing));
        }

        var coverage = cells.Count(c => c.Status is not null);
        var failing = cells.Count(c => c.Failing > 0);
        return new MatrixRow(key, streamPath, instance, cells, Rate(failing, coverage), coverage);
    }

    private static MatrixGroup BuildGroup(string streamPath, List<MatrixRow> rows, int columnCount)
    {
        var statuses = rows.SelectMany(r => r.Cells).Where(c => c.Status is not null).Select(c => c.Status!.Value).ToList();
        var worst = statuses.Count > 0 ? QcStatuses.Worst(statuses) : (QcStatus?)null;

        var ran = 0;
        var failing = 0;
        for (var i = 0; i < columnCount; i++)
        {
            if (rows.Any(r => r.Cells[i].Status is not null)) ran++;
            if (rows.Any(r => r.Cells[i].Failing > 0)) failing++;
        }

        return new MatrixGroup(streamPath, worst, Rate(failing, ran), rows);
    }

    private static double Rate(int failing, int coverage) => coverage == 0 ? 0.0 : (double)failing / coverage;
}
