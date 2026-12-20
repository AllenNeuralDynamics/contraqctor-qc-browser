using Qc.Core.Cache;
using Qc.Core.View;

namespace Qc.Core.Tests;

public class SessionSearchTests
{
    private static FacetValue V(string value, int count = 1, string? id = null) => new(value, count, id);

    private static readonly SessionFacets Facets = new(
        [V("rig-a", 2), V("rig-b"), V("box-rig"), V("Rig-C")],
        [V("100001", 2), V("100002")],
        [V("Ada Example", 2), V("Bo Sample"), V("Cy Placeholder")],
        [V("rig-a_100001_2026-01-05", 1, "rig-a_100001_2026-01-05"), V("100001_20260105T093000Z", 1, "rig-a_100001_2026-01-05")],
        ["1.0.0"]);

    [Theory]
    [InlineData("rig:a", SearchField.Rig, "a")]
    [InlineData("RIG: a ", SearchField.Rig, "a")]
    [InlineData("subject:1000", SearchField.Subject, "1000")]
    [InlineData("experimenter:ada", SearchField.Experimenter, "ada")]
    [InlineData("exp:ada", SearchField.Experimenter, "ada")]
    [InlineData("session:", SearchField.Session, "")]
    [InlineData("  ada ", null, "ada")]
    [InlineData("rigs:a", null, "rigs:a")]
    public void APrefixNarrowsToOneField(string text, SearchField? field, string term)
    {
        Assert.Equal(new SearchInput(field, term), SessionSearch.Parse(text));
    }

    [Fact]
    public void PrefixMatchesComeBeforeSubstringMatchesIgnoringCase()
    {
        var ranked = SessionSearch.Rank(Facets.Rigs, "rig");

        Assert.Equal(["rig-a", "rig-b", "Rig-C", "box-rig"], ranked.Select(v => v.Value));
    }

    [Fact]
    public void EachGroupShowsAtMostEightMatches()
    {
        var many = Enumerable.Range(1, 36).Select(i => V($"rig-{i:00}")).ToList();

        var ranked = SessionSearch.Rank(many, "rig");

        Assert.Equal(SessionSearch.PerGroup, ranked.Count);
        Assert.Equal("rig-01", ranked[0].Value);
        Assert.Equal(["rig-36"], SessionSearch.Rank(many, "36").Select(v => v.Value));
    }

    [Fact]
    public void SuggestionsAreGroupedByFieldWithTheirCountsLeavingOutChosenValues()
    {
        var groups = SessionSearch.Suggest(Facets, "100001", MatrixQuery.Default);

        Assert.Equal([SearchField.Subject, SearchField.Session], groups.Select(g => g.Field));
        Assert.Equal(2, groups[0].Values.Single().Count);
        Assert.Equal(["100001_20260105T093000Z", "rig-a_100001_2026-01-05"], groups[1].Values.Select(v => v.Value));

        var chosen = SessionSearch.Suggest(Facets, "100001", MatrixQuery.Default with { Subjects = ["100001"] });
        Assert.Equal([SearchField.Session], chosen.Select(g => g.Field));
    }

    [Fact]
    public void APrefixShowsOnlyItsFieldAndAnEmptyBoxShowsNothing()
    {
        Assert.Empty(SessionSearch.Suggest(Facets, "", MatrixQuery.Default));
        var groups = SessionSearch.Suggest(Facets, "exp:", MatrixQuery.Default);
        Assert.Equal(SearchField.Experimenter, Assert.Single(groups).Field);
        Assert.Equal(3, groups[0].Values.Count);
        Assert.Equal(["Bo Sample"], SessionSearch.Suggest(Facets, "exp:bo", MatrixQuery.Default).Single().Values.Select(v => v.Value));
    }

    [Fact]
    public void ASessionMustBeTypedExactly()
    {
        Assert.Equal("rig-a_100001_2026-01-05", SessionSearch.ExactSession(Facets, " rig-a_100001_2026-01-05 ")?.SessionId);
        Assert.Null(SessionSearch.ExactSession(Facets, "rig-a_100001"));
        Assert.Null(SessionSearch.ExactSession(Facets, "RIG-A_100001_2026-01-05"));
    }

    [Fact]
    public void ChipsAreAddedRemovedAndLabelledByField()
    {
        var query = SessionSearch.Add(MatrixQuery.Default, SearchField.Rig, "rig-a");
        query = SessionSearch.Add(query, SearchField.Rig, "rig-b");
        query = SessionSearch.Add(query, SearchField.Experimenter, "Ada Example");
        query = SessionSearch.Add(query, SearchField.Rig, "rig-a");

        Assert.Equal(["rig: rig-a", "rig: rig-b", "experimenter: Ada Example"], SessionSearch.Chips(query).Select(c => c.Label));

        query = SessionSearch.RemoveLast(query);
        Assert.Empty(query.Experimenters);
        query = SessionSearch.Remove(query, SearchField.Rig, "rig-a");
        Assert.Equal(["rig-b"], query.Rigs);
        Assert.Same(MatrixQuery.Default, SessionSearch.RemoveLast(MatrixQuery.Default));
    }
}
