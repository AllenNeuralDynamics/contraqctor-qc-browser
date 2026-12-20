using Qc.Core.Agent;

namespace Qc.Core.Tests;

public class MiniMarkdownTests
{
    [Theory]
    [InlineData("plain text", "<p>plain text</p>")]
    [InlineData("**bold** and `code`", "<p><strong>bold</strong> and <code>code</code></p>")]
    [InlineData("first\nsecond", "<p>first<br>second</p>")]
    [InlineData("one\n\ntwo", "<p>one</p><p>two</p>")]
    [InlineData("- a\n- b", "<ul><li>a</li><li>b</li></ul>")]
    [InlineData("* a\n* b **x**", "<ul><li>a</li><li>b <strong>x</strong></li></ul>")]
    [InlineData("text\n- a\n- b\nafter", "<p>text</p><ul><li>a</li><li>b</li></ul><p>after</p>")]
    [InlineData("", "")]
    public void Renders_the_small_subset(string markdown, string html) => Assert.Equal(html, MiniMarkdown.ToHtml(markdown));

    [Theory]
    [InlineData("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;")]
    [InlineData("<img src=x onerror=alert(1)>", "&lt;img src=x onerror=alert(1)&gt;")]
    [InlineData("a & b < c", "a &amp; b &lt; c")]
    [InlineData("\"quoted\" 'single'", "&quot;quoted&quot; &#39;single&#39;")]
    public void Never_lets_raw_html_through(string markdown, string escapedInside) =>
        Assert.Equal($"<p>{escapedInside}</p>", MiniMarkdown.ToHtml(markdown));

    [Fact]
    public void Code_is_escaped_and_not_formatted_further()
    {
        Assert.Equal("<p><code>a &lt;b&gt; **not bold**</code></p>", MiniMarkdown.ToHtml("`a <b> **not bold**`"));
    }

    [Fact]
    public void Unclosed_markers_stay_literal()
    {
        Assert.Equal("<p>a **b and `c</p>", MiniMarkdown.ToHtml("a **b and `c"));
    }

    [Fact]
    public void Links_and_images_are_shown_as_text_never_as_elements()
    {
        var html = MiniMarkdown.ToHtml("[click](javascript:alert(1)) ![x](http://evil/x.png)");
        Assert.DoesNotContain("<a", html);
        Assert.DoesNotContain("<img", html);
        Assert.DoesNotContain("href", html);
    }

    [Fact]
    public void Fenced_code_blocks_become_preformatted_text()
    {
        Assert.Equal("<pre><code>x = 1\nprint(&lt;x&gt;)</code></pre>", MiniMarkdown.ToHtml("```python\nx = 1\nprint(<x>)\n```"));
        Assert.Equal("<p>before</p><pre><code>a</code></pre><p>after</p>", MiniMarkdown.ToHtml("before\n```\na\n```\nafter"));
    }

    [Fact]
    public void Random_input_always_yields_balanced_safe_html()
    {
        var rng = new Random(3);
        const string alphabet = "ab *`-<>&\"'\n[]()!#";
        for (var n = 0; n < 3000; n++)
        {
            var text = new string(Enumerable.Range(0, rng.Next(0, 40)).Select(_ => alphabet[rng.Next(alphabet.Length)]).ToArray());
            var html = MiniMarkdown.ToHtml(text);
            // only the tags the renderer emits, and never a raw angle bracket from the input
            var stripped = System.Text.RegularExpressions.Regex.Replace(html, "</?(p|br|strong|code|ul|li|pre)>", "");
            Assert.DoesNotContain('<', stripped);
            Assert.DoesNotContain('>', stripped);
        }
    }
}
