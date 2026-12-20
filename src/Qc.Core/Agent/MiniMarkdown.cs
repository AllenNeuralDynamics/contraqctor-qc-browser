using System.Text;

namespace Qc.Core.Agent;

/// <summary>
/// A tiny, safe Markdown renderer for assistant replies: paragraphs, line breaks, bullet lists, fenced code,
/// <c>**bold**</c> and <c>`code`</c>. Everything is HTML-escaped first and only the tags below are ever produced, so
/// model output (which may echo anything it read) can never inject markup. Links and images stay plain text.
/// </summary>
public static class MiniMarkdown
{
    public static string ToHtml(string markdown)
    {
        var lines = markdown.Replace("\r\n", "\n").Split('\n');
        var html = new StringBuilder();
        var paragraph = new List<string>();
        var inList = false;

        void FlushParagraph()
        {
            if (paragraph.Count == 0) return;
            html.Append("<p>").Append(string.Join("<br>", paragraph.Select(Inline))).Append("</p>");
            paragraph.Clear();
        }

        void CloseList()
        {
            if (!inList) return;
            html.Append("</ul>");
            inList = false;
        }

        for (var i = 0; i < lines.Length; i++)
        {
            var line = lines[i];

            if (line.TrimStart().StartsWith("```", StringComparison.Ordinal))
            {
                FlushParagraph();
                CloseList();
                var code = new List<string>();
                i++;
                while (i < lines.Length && !lines[i].TrimStart().StartsWith("```", StringComparison.Ordinal)) code.Add(lines[i++]);
                html.Append("<pre><code>").Append(Escape(string.Join("\n", code))).Append("</code></pre>");
                continue;
            }

            if (line.Trim().Length == 0)
            {
                FlushParagraph();
                CloseList();
                continue;
            }

            var trimmed = line.TrimStart();
            if (trimmed.StartsWith("- ", StringComparison.Ordinal) || trimmed.StartsWith("* ", StringComparison.Ordinal))
            {
                FlushParagraph();
                if (!inList)
                {
                    html.Append("<ul>");
                    inList = true;
                }
                html.Append("<li>").Append(Inline(trimmed[2..])).Append("</li>");
                continue;
            }

            CloseList();
            paragraph.Add(line);
        }

        FlushParagraph();
        CloseList();
        return html.ToString();
    }

    /// <summary>Inline formatting on text that is escaped as it is emitted.</summary>
    private static string Inline(string text)
    {
        var sb = new StringBuilder();
        var i = 0;
        while (i < text.Length)
        {
            if (text[i] == '`')
            {
                var end = text.IndexOf('`', i + 1);
                if (end > i)
                {
                    sb.Append("<code>").Append(Escape(text[(i + 1)..end])).Append("</code>");
                    i = end + 1;
                    continue;
                }
            }
            else if (text[i] == '*' && i + 1 < text.Length && text[i + 1] == '*')
            {
                var end = text.IndexOf("**", i + 2, StringComparison.Ordinal);
                if (end > i + 2)
                {
                    sb.Append("<strong>").Append(Inline(text[(i + 2)..end])).Append("</strong>");
                    i = end + 2;
                    continue;
                }
            }

            sb.Append(Escape(text[i].ToString()));
            i++;
        }
        return sb.ToString();
    }

    private static string Escape(string text) => text
        .Replace("&", "&amp;")
        .Replace("<", "&lt;")
        .Replace(">", "&gt;")
        .Replace("\"", "&quot;")
        .Replace("'", "&#39;");
}
