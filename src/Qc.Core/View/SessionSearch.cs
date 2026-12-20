using Qc.Core.Cache;

namespace Qc.Core.View;

/// <summary>A field the session search filters on.</summary>
public enum SearchField
{
    Rig,
    Subject,
    Experimenter,
    Session,
}

/// <summary>What was typed in the search box: an optional field prefix (<c>rig:</c>, <c>exp:</c>, …) and the text after it.</summary>
public sealed record SearchInput(SearchField? Field, string Term);

/// <summary>The suggestions of one field: at most <see cref="SessionSearch.PerGroup"/> values.</summary>
public sealed record SuggestionGroup(SearchField Field, IReadOnlyList<FacetValue> Values);

/// <summary>A filter chip: one value of one field.</summary>
public sealed record SearchChip(SearchField Field, string Value)
{
    /// <summary>The chip's text, for example <c>rig: rig-a</c>.</summary>
    public string Label => $"{SessionSearch.Name(Field)}: {Value}";
}

/// <summary>
/// The session search box of the filter bar (the chip pattern of catalog-browser's search page). Typing suggests
/// values of the facets, grouped by field; each picked value becomes a chip. Values of one field are OR'd, different
/// fields AND'd. Sessions are matched by their exact session id, asset name or session name: nothing is ever read
/// out of those names.
/// </summary>
public static class SessionSearch
{
    /// <summary>Most suggestions per field.</summary>
    public const int PerGroup = 8;

    /// <summary>The fields in the order their groups are shown.</summary>
    public static IReadOnlyList<SearchField> Fields { get; } = [SearchField.Rig, SearchField.Subject, SearchField.Experimenter, SearchField.Session];

    private static readonly (string Prefix, SearchField Field)[] Prefixes =
    [
        ("rig:", SearchField.Rig),
        ("subject:", SearchField.Subject),
        ("experimenter:", SearchField.Experimenter),
        ("exp:", SearchField.Experimenter),
        ("session:", SearchField.Session),
    ];

    /// <summary>The field's name in chips, prefixes and the address: <c>rig</c>, <c>subject</c>, <c>experimenter</c>, <c>session</c>.</summary>
    public static string Name(SearchField field) => field switch
    {
        SearchField.Rig => "rig",
        SearchField.Subject => "subject",
        SearchField.Experimenter => "experimenter",
        _ => "session",
    };

    /// <summary>The heading of the field's suggestions: Rig, Subject, Experimenter, Session.</summary>
    public static string Heading(SearchField field) => field switch
    {
        SearchField.Rig => "Rig",
        SearchField.Subject => "Subject",
        SearchField.Experimenter => "Experimenter",
        _ => "Session",
    };

    /// <summary>Splits off a field prefix (case-insensitive, <c>exp:</c> for experimenter); the term is trimmed.</summary>
    public static SearchInput Parse(string text)
    {
        var trimmed = text.TrimStart();
        foreach (var (prefix, field) in Prefixes)
        {
            if (trimmed.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                return new SearchInput(field, trimmed[prefix.Length..].Trim());
        }
        return new SearchInput(null, trimmed.Trim());
    }

    /// <summary>
    /// The values matching <paramref name="term"/> (case-insensitive): those starting with it first, then those
    /// holding it, each in name order; at most <paramref name="max"/>. An empty term matches every value.
    /// </summary>
    public static IReadOnlyList<FacetValue> Rank(IEnumerable<FacetValue> values, string term, int max = PerGroup)
    {
        var prefix = new List<FacetValue>();
        var inside = new List<FacetValue>();
        foreach (var v in values)
        {
            if (v.Value.StartsWith(term, StringComparison.OrdinalIgnoreCase)) prefix.Add(v);
            else if (v.Value.Contains(term, StringComparison.OrdinalIgnoreCase)) inside.Add(v);
        }
        static IEnumerable<FacetValue> Sorted(List<FacetValue> list) =>
            list.OrderBy(v => v.Value, StringComparer.OrdinalIgnoreCase).ThenBy(v => v.Value, StringComparer.Ordinal);
        return Sorted(prefix).Concat(Sorted(inside)).Take(max).ToList();
    }

    /// <summary>
    /// The suggestions for what was typed, one group per field with matches, leaving out values already chosen.
    /// Without a prefix, nothing is suggested until something is typed; with one, the field's first values are.
    /// </summary>
    public static IReadOnlyList<SuggestionGroup> Suggest(SessionFacets facets, string text, MatrixQuery query)
    {
        var input = Parse(text);
        if (input.Field is null && input.Term.Length == 0) return [];
        var groups = new List<SuggestionGroup>();
        foreach (var field in input.Field is { } only ? [only] : Fields)
        {
            var chosen = Chosen(query, field);
            var values = Rank(Values(facets, field).Where(v => !chosen.Contains(v.Value, StringComparer.Ordinal)), input.Term);
            if (values.Count > 0) groups.Add(new SuggestionGroup(field, values));
        }
        return groups;
    }

    /// <summary>The session (session id, asset name or session name) that is exactly <paramref name="text"/>; null when none is.</summary>
    public static FacetValue? ExactSession(SessionFacets facets, string text)
    {
        var term = text.Trim();
        return term.Length == 0 ? null : facets.Sessions.FirstOrDefault(v => string.Equals(v.Value, term, StringComparison.Ordinal));
    }

    public static IReadOnlyList<FacetValue> Values(SessionFacets facets, SearchField field) => field switch
    {
        SearchField.Rig => facets.Rigs,
        SearchField.Subject => facets.Subjects,
        SearchField.Experimenter => facets.Experimenters,
        _ => facets.Sessions,
    };

    /// <summary>The values of <paramref name="field"/> the view filters on.</summary>
    public static IReadOnlyList<string> Chosen(MatrixQuery query, SearchField field) => field switch
    {
        SearchField.Rig => query.Rigs,
        SearchField.Subject => query.Subjects,
        SearchField.Experimenter => query.Experimenters,
        _ => query.Sessions,
    };

    /// <summary>The chips of the view, field by field in the order of <see cref="Fields"/>.</summary>
    public static IReadOnlyList<SearchChip> Chips(MatrixQuery query) =>
        Fields.SelectMany(f => Chosen(query, f).Select(v => new SearchChip(f, v))).ToList();

    /// <summary>The view with <paramref name="value"/> added to <paramref name="field"/> (unchanged when it is there).</summary>
    public static MatrixQuery Add(MatrixQuery query, SearchField field, string value) =>
        Chosen(query, field).Contains(value, StringComparer.Ordinal) ? query : With(query, field, [.. Chosen(query, field), value]);

    /// <summary>The view without <paramref name="value"/> in <paramref name="field"/>.</summary>
    public static MatrixQuery Remove(MatrixQuery query, SearchField field, string value) =>
        With(query, field, Chosen(query, field).Where(v => !string.Equals(v, value, StringComparison.Ordinal)).ToList());

    /// <summary>The view without its last chip (the last of <see cref="Chips"/>); unchanged when there is none.</summary>
    public static MatrixQuery RemoveLast(MatrixQuery query) =>
        Chips(query) is { Count: > 0 } chips ? Remove(query, chips[^1].Field, chips[^1].Value) : query;

    private static MatrixQuery With(MatrixQuery query, SearchField field, IReadOnlyList<string> values) => field switch
    {
        SearchField.Rig => query with { Rigs = values },
        SearchField.Subject => query with { Subjects = values },
        SearchField.Experimenter => query with { Experimenters = values },
        _ => query with { Sessions = values },
    };
}
