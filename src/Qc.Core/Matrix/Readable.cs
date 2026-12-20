using System.Text;

namespace Qc.Core.Matrix;

/// <summary>
/// Names as people read them: a test without its <c>test_</c> prefix and with spaces for underscores, a stream group in
/// words, each in sentence case. Only for display; the raw names stay in keys, links, search and copy.
/// </summary>
public static class Readable
{
    /// <summary>A test name read aloud: <c>test_frame_rate</c> is "Frame rate".</summary>
    public static string Check(string test)
    {
        var name = test.StartsWith("test_", StringComparison.Ordinal) && test.Length > 5 ? test[5..] : test;
        return Sentence(Words(name));
    }

    /// <summary>The test of a result key read aloud: <c>Suite.test_frame_rate @ cameras[*]</c> is "Frame rate".</summary>
    public static string CheckOfKey(string key) => Check(MatrixDisplay.SplitKey(key).Test);

    /// <summary>The stream of a result key (the text after <c>" @ "</c>), as written; empty when the key has none.</summary>
    public static string StreamOfKey(string key)
    {
        var at = key.IndexOf(" @ ", StringComparison.Ordinal);
        return at < 0 ? "" : key[(at + 3)..];
    }

    /// <summary>
    /// A group or stream name read aloud: <c>HarpBehavior</c> is "Harp behavior", <c>behavior.harp_treadmill</c> is
    /// "Harp treadmill" (the last segment of a path), <c>behavior_videos[*]</c> is "Behavior videos".
    /// </summary>
    public static string Group(string name)
    {
        var trimmed = name.Trim().Trim('(', ')');
        var last = trimmed.Split('.', '/').LastOrDefault(s => s.Length > 0) ?? trimmed;
        last = last.Replace("[*]", "", StringComparison.Ordinal);
        return Sentence(Words(last));
    }

    // splits at underscores, dashes, spaces and case changes (HarpBehavior, QCData), keeping acronyms whole
    private static List<string> Words(string text)
    {
        var words = new List<string>();
        var word = new StringBuilder();
        void Flush()
        {
            if (word.Length > 0) words.Add(word.ToString());
            word.Clear();
        }

        for (var i = 0; i < text.Length; i++)
        {
            var c = text[i];
            if (c is '_' or '-' or ' ')
            {
                Flush();
                continue;
            }
            if (char.IsUpper(c) && word.Length > 0)
            {
                var prev = text[i - 1];
                var nextLower = i + 1 < text.Length && char.IsLower(text[i + 1]);
                if (char.IsLower(prev) || char.IsDigit(prev) || (char.IsUpper(prev) && nextLower)) Flush();
            }
            word.Append(c);
        }
        Flush();
        return words;
    }

    /// <summary>
    /// Words always written in capitals, however the name spells them: <c>VrForaging</c> is "VR foraging",
    /// <c>test_fw_version</c> is "FW version". Harp is a name, not an acronym, so <c>HARP</c> reads "Harp".
    /// </summary>
    public static readonly IReadOnlySet<string> Acronyms = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
    {
        "VR", "FW", "FPS", "ADC", "ID", "IO", "USB",
    };

    // the first word capitalised, the others lower case unless they are acronyms (listed, or two or more capitals)
    private static string Sentence(List<string> words)
    {
        if (words.Count == 0) return "";
        var parts = words.Select((w, i) =>
        {
            if (Acronyms.Contains(w)) return w.ToUpperInvariant();
            if (w.Equals("harp", StringComparison.OrdinalIgnoreCase)) return "Harp";
            var acronym = w.Length > 1 && w.All(ch => !char.IsLetter(ch) || char.IsUpper(ch));
            if (acronym) return w;
            var lower = w.ToLowerInvariant();
            return i == 0 ? char.ToUpperInvariant(lower[0]) + lower[1..] : lower;
        });
        return string.Join(" ", parts);
    }
}
