using Qc.Core.Matrix;

namespace Qc.Core.Insights;

/// <summary>A session on the subject timeline: its date (null when unknown) and its worst status (null without results).</summary>
public sealed record SubjectDot(string SessionId, DateTimeOffset? Date, QcStatus? Worst);

/// <summary>A subject's sessions, oldest first; <paramref name="Subject"/> is null for the sessions of an unknown subject.</summary>
public sealed record SubjectRow(string? Subject, IReadOnlyList<SubjectDot> Sessions);

/// <summary>A page of the subject timeline.</summary>
/// <param name="Subjects">Subjects in the filter (the unknown subject counts as one).</param>
public sealed record SubjectTimeline(IReadOnlyList<SubjectRow> Rows, int Subjects, int Page)
{
    public int Pages => Math.Max(1, (Subjects + InsightCaps.SubjectsPerPage - 1) / InsightCaps.SubjectsPerPage);

    /// <summary>The worst status of the name the cache writes (<c>failed</c>, …); null for none or an unknown one.</summary>
    public static QcStatus? ParseStatus(string? text) =>
        Enum.TryParse<QcStatus>(text, ignoreCase: true, out var status) && Enum.IsDefined(status) ? status : null;
}
