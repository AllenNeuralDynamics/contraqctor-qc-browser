namespace Qc.Core.Matrix;

/// <summary>Outcome of a QC test, as written in <c>results.json</c>.</summary>
public enum QcStatus
{
    Passed,
    Failed,
    Warning,
    Skipped,
    Error,
}

/// <summary>Helpers to roll up <see cref="QcStatus"/> values.</summary>
public static class QcStatuses
{
    /// <summary>Severity rank: higher is worse (error, failed, warning, passed, skipped).</summary>
    public static int Severity(QcStatus status) => status switch
    {
        QcStatus.Error => 4,
        QcStatus.Failed => 3,
        QcStatus.Warning => 2,
        QcStatus.Passed => 1,
        QcStatus.Skipped => 0,
        _ => throw new ArgumentOutOfRangeException(nameof(status), status, null),
    };

    /// <summary>True for statuses that count as failing (failed and error).</summary>
    public static bool IsFailing(QcStatus status) => status is QcStatus.Failed or QcStatus.Error;

    /// <summary>Worst status, in the order error, failed, warning, passed, skipped.</summary>
    /// <exception cref="ArgumentException">The sequence is empty.</exception>
    public static QcStatus Worst(IEnumerable<QcStatus> statuses)
    {
        QcStatus? worst = null;
        foreach (var status in statuses)
        {
            if (worst is null || Severity(status) > Severity(worst.Value))
            {
                worst = status;
            }
        }
        return worst ?? throw new ArgumentException("Cannot take the worst of no statuses.", nameof(statuses));
    }
}
