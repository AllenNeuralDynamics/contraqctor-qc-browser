using System.Globalization;
using System.Text;

namespace Qc.Core.Matrix;

/// <summary>A row as shown.</summary>
/// <param name="HasInstances">The row is a key's aggregate row and the key has instance rows.</param>
/// <param name="Expanded">The row's instance rows are shown.</param>
public sealed record VisibleRow(MatrixRow Row, bool HasInstances, bool Expanded);

/// <summary>A stream group as shown.</summary>
/// <param name="Cells">Per column, the worst status over the group's checks; null when none ran.</param>
/// <param name="Rows">The rows shown, each key's instance rows right after it.</param>
/// <param name="Checks">Number of keys in the group, shown or not.</param>
public sealed record VisibleGroup(MatrixGroup Group, IReadOnlyList<QcStatus?> Cells, IReadOnlyList<VisibleRow> Rows, int Checks);

/// <summary>What the cross-session matrix shows: rows, symbols and cell tips.</summary>
public static class MatrixDisplay
{
    /// <summary>
    /// The groups and rows to show from a matrix built with instance rows. Instance rows are shown only
    /// for keys in <paramref name="expanded"/>. With <paramref name="onlyFailing"/>, only rows with a
    /// failed or error cell are kept, and groups left without rows are dropped.
    /// </summary>
    public static IReadOnlyList<VisibleGroup> Visible(Matrix matrix, IReadOnlyCollection<string> expanded, bool onlyFailing)
    {
        var open = new HashSet<string>(expanded, StringComparer.Ordinal);
        var groups = new List<VisibleGroup>();
        foreach (var group in matrix.Groups)
        {
            var aggregates = group.Rows.Where(r => r.Instance is null).ToList();
            var rows = new List<VisibleRow>();
            foreach (var row in aggregates)
            {
                if (onlyFailing && !IsFailing(row)) continue;
                var instances = group.Rows.Where(r => r.Instance is not null && r.Key == row.Key).ToList();
                var isOpen = instances.Count > 0 && open.Contains(row.Key);
                rows.Add(new VisibleRow(row, instances.Count > 0, isOpen));
                if (!isOpen) continue;
                rows.AddRange(instances.Where(r => !onlyFailing || IsFailing(r)).Select(r => new VisibleRow(r, false, false)));
            }

            if (rows.Count == 0) continue;
            var cells = Enumerable.Range(0, matrix.Columns.Count)
                .Select(i => aggregates.Select(r => r.Cells[i].Status).OfType<QcStatus>().ToList() is { Count: > 0 } statuses
                    ? QcStatuses.Worst(statuses)
                    : (QcStatus?)null)
                .ToList();
            groups.Add(new VisibleGroup(group, cells, rows, aggregates.Count));
        }
        return groups;
    }

    /// <summary>True when a cell of the row failed or errored.</summary>
    public static bool IsFailing(MatrixRow row) => row.Cells.Any(c => c.Failing > 0);

    /// <summary>The key without its stream label (the text after <c>" @ "</c>), which the group already shows.</summary>
    public static string ShortKey(string key)
    {
        var at = key.IndexOf(" @ ", StringComparison.Ordinal);
        return at < 0 ? key : key[..at];
    }

    /// <summary>The short key split at its last dot: the suite (empty when there is none) and the test.</summary>
    public static (string Suite, string Test) SplitKey(string key)
    {
        var shortKey = ShortKey(key);
        var dot = shortKey.LastIndexOf('.');
        return dot < 0 ? ("", shortKey) : (shortKey[..dot], shortKey[(dot + 1)..]);
    }

    /// <summary>The cell symbol of a status; a dash for a check that is not in the session.</summary>
    public static string Symbol(QcStatus? status) => status switch
    {
        QcStatus.Passed => "✓",
        QcStatus.Warning => "!",
        QcStatus.Failed => "✕",
        QcStatus.Error => "‼",
        QcStatus.Skipped => "○",
        _ => "–",
    };

    /// <summary>
    /// The symbol of a matrix cell, where passed is quiet and problems are loud: a small dot for passed, nothing for
    /// skipped or a check that is not in the session, the status symbol for a problem.
    /// </summary>
    public static string CellSymbol(QcStatus? status) => status switch
    {
        QcStatus.Passed => "•",
        QcStatus.Skipped or null => "",
        _ => Symbol(status),
    };

    /// <summary>True for a problem: failed, error or warning.</summary>
    public static bool IsProblem(QcStatus? status) => status is QcStatus.Failed or QcStatus.Error or QcStatus.Warning;

    /// <summary>The lower-case name of a status, as in <c>results.json</c>.</summary>
    public static string Name(QcStatus status) => status.ToString().ToLowerInvariant();

    /// <summary>
    /// The text shown when hovering a cell: its status, the message of each result (named by instance
    /// when there are several), and the session (asset, rig, date and time in <paramref name="zone"/>).
    /// </summary>
    /// <param name="results">The results rolled into the cell.</param>
    public static string Tip(SessionColumn column, MatrixCell cell, IReadOnlyList<ResultCellInput> results, TimeZoneInfo zone)
    {
        var text = new StringBuilder();
        if (cell.Status is not { } status)
        {
            text.Append("not in this session");
        }
        else
        {
            text.Append(Name(status));
            if (cell.Instances > 1)
            {
                text.Append(CultureInfo.InvariantCulture, $", {cell.Instances} instances, {cell.Failing} failing");
            }

            if (results.Count == 1)
            {
                if (!string.IsNullOrWhiteSpace(results[0].Message)) text.Append('\n').Append(results[0].Message!.Trim());
            }
            else
            {
                foreach (var r in results.OrderBy(r => r.Instance, StringComparer.Ordinal))
                {
                    text.Append('\n').Append(r.Instance.Length > 0 ? r.Instance : "(no instance)").Append(": ").Append(Name(r.Status));
                    if (!string.IsNullOrWhiteSpace(r.Message)) text.Append(", ").Append(r.Message.Trim());
                }
            }
        }

        var when = column.Date is { } date
            ? TimeZoneInfo.ConvertTime(date, zone).ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture)
            : "unknown date";
        text.Append('\n').Append(column.AssetName).Append(", rig ").Append(Rig(column)).Append(", ").Append(when);
        return text.ToString();
    }

    /// <summary>
    /// The session's day (<c>MM-dd</c> in <paramref name="zone"/>), or <c>unknown</c> when the session has no
    /// date (QC could not read its metadata).
    /// </summary>
    public static string Day(SessionColumn column, TimeZoneInfo zone) =>
        column.Date is { } date ? TimeZoneInfo.ConvertTime(date, zone).ToString("MM-dd", CultureInfo.InvariantCulture) : "unknown";

    /// <summary>Shown for metadata a session does not have (it is never guessed from the session's names).</summary>
    public const string Unknown = "unknown";

    /// <summary>The session's rig, or <see cref="Unknown"/>.</summary>
    public static string Rig(SessionColumn column) => string.IsNullOrEmpty(column.RigName) ? Unknown : column.RigName;

    /// <summary>The session's subject, or <see cref="Unknown"/>.</summary>
    public static string Subject(SessionColumn column) => string.IsNullOrEmpty(column.SubjectId) ? Unknown : column.SubjectId;

    /// <summary>The session's experimenters (<c>, </c>-joined), or <see cref="Unknown"/>.</summary>
    public static string Experimenters(SessionColumn column) => string.IsNullOrEmpty(column.Experimenters) ? Unknown : column.Experimenters;
}
