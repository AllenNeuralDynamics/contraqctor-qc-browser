using System.Globalization;
using System.Text;

namespace Qc.Core.Agent;

/// <summary>The outcome of <see cref="ReadOnlySql.Check"/>: the statement to run, or why it may not run.</summary>
public sealed record SqlCheck(string? Statement, string? Problem)
{
    public bool Ok => Statement is not null;
}

/// <summary>
/// Decides whether SQL the agent wrote may run against the QC cache. Only one <c>SELECT</c> or <c>WITH</c> query over
/// the cache's views is allowed: no other statement, no statement keyword anywhere (<c>COPY</c>, <c>ATTACH</c>,
/// <c>INSTALL</c>, <c>LOAD</c>, <c>PRAGMA</c>, <c>SET</c>, <c>CREATE</c>, <c>INSERT</c>, <c>UPDATE</c>, <c>DELETE</c>,
/// <c>DROP</c>, <c>ALTER</c>, <c>EXPORT</c> and a few more), and no reading of files (the <c>read_*</c> functions, or a
/// quoted file name after <c>FROM</c> or <c>JOIN</c>). Text inside string literals and quoted names is data, so a filter
/// such as <c>message ILIKE '%drop%'</c> is fine. What cannot be read with certainty (an unterminated string or comment,
/// <c>$</c> parameters or dollar-quoted strings) is refused.
/// </summary>
public static class ReadOnlySql
{
    /// <summary>The most rows a query returns to the agent.</summary>
    public const int MaxRows = 200;

    private static readonly HashSet<string> Keywords = new(StringComparer.OrdinalIgnoreCase)
    {
        "COPY", "ATTACH", "DETACH", "INSTALL", "LOAD", "PRAGMA", "SET", "RESET", "CREATE", "INSERT", "UPDATE", "DELETE",
        "DROP", "ALTER", "EXPORT", "IMPORT", "CALL", "USE", "CHECKPOINT", "VACUUM", "TRUNCATE",
    };

    // table functions that read files or run SQL text, besides every read_* function
    private static readonly HashSet<string> FileFunctions = new(StringComparer.OrdinalIgnoreCase)
    {
        "parquet_scan", "parquet_metadata", "parquet_schema", "parquet_file_metadata", "parquet_kv_metadata",
        "glob", "sniff_csv", "query", "query_table", "iceberg_scan", "delta_scan", "getenv",
    };

    private enum Kind { Word, QuotedName, String, Symbol }

    private readonly record struct Token(Kind Kind, string Text, int At);

    /// <summary>
    /// Checks <paramref name="sql"/>. When it may run, <see cref="SqlCheck.Statement"/> is the query without its
    /// comments and trailing <c>;</c>, ready for <see cref="Wrap"/>.
    /// </summary>
    public static SqlCheck Check(string sql)
    {
        var (clean, tokens, problem) = Scan(sql ?? "");
        if (problem is not null) return Reject(problem);

        var statement = clean.Trim();
        while (statement.EndsWith(';')) statement = statement[..^1].TrimEnd();
        if (statement.Length == 0) return Reject("the query is empty.");

        // anything after a ';' that is not the end of the text is a second statement
        var start = clean.Length - clean.TrimStart().Length;
        if (tokens.Any(t => t is { Kind: Kind.Symbol, Text: ";" } && t.At < start + statement.Length))
            return Reject("only one statement is allowed (nothing may follow a `;`).");

        if (tokens.Count == 0) return Reject("it must be a single SELECT or WITH query.");
        var first = tokens[0];
        if (first.Kind != Kind.Word || !(first.Text.Equals("SELECT", StringComparison.OrdinalIgnoreCase) || first.Text.Equals("WITH", StringComparison.OrdinalIgnoreCase)))
            return Reject("it must be a single SELECT or WITH query.");

        for (var i = 0; i < tokens.Count; i++)
        {
            var token = tokens[i];
            if (token.Kind == Kind.Word && Keywords.Contains(token.Text))
                return Reject($"`{token.Text.ToUpperInvariant()}` is not allowed; queries are read-only.");

            var next = i + 1 < tokens.Count ? tokens[i + 1] : default;
            if (token.Kind is Kind.Word or Kind.QuotedName && next is { Kind: Kind.Symbol, Text: "(" }
                && (token.Text.StartsWith("read_", StringComparison.OrdinalIgnoreCase) || FileFunctions.Contains(token.Text)))
                return Reject($"`{token.Text}` reads files or runs other SQL; query the views sessions, results and metrics instead.");

            if (token.Kind == Kind.Word && next.Kind == Kind.String
                && (token.Text.Equals("FROM", StringComparison.OrdinalIgnoreCase) || token.Text.Equals("JOIN", StringComparison.OrdinalIgnoreCase)))
                return Reject("reading a file by name is not allowed; query the views sessions, results and metrics instead.");
        }

        return new SqlCheck(statement, null);
    }

    /// <summary>The query that runs: <paramref name="statement"/> capped at one row more than <see cref="MaxRows"/>, so a cut can be told.</summary>
    public static string Wrap(string statement) =>
        string.Create(CultureInfo.InvariantCulture, $"SELECT * FROM (\n{statement}\n) LIMIT {MaxRows + 1}");

    private static SqlCheck Reject(string problem) => new(null, problem);

    /// <summary>The text with comments replaced by a space, and its tokens (positions are in that text).</summary>
    private static (string Clean, List<Token> Tokens, string? Problem) Scan(string sql)
    {
        var clean = new StringBuilder(sql.Length);
        var tokens = new List<Token>();
        var i = 0;
        var n = sql.Length;
        char At(int k) => k < n ? sql[k] : '\0';

        while (i < n)
        {
            var c = sql[i];
            if (c == '-' && At(i + 1) == '-')
            {
                while (i < n && sql[i] != '\n') i++;
                clean.Append(' ');
                continue;
            }
            if (c == '/' && At(i + 1) == '*')
            {
                var depth = 1;
                i += 2;
                while (i < n && depth > 0)
                {
                    if (sql[i] == '/' && At(i + 1) == '*') { depth++; i += 2; }
                    else if (sql[i] == '*' && At(i + 1) == '/') { depth--; i += 2; }
                    else i++;
                }
                if (depth > 0) return ("", tokens, "a /* comment is not closed.");
                clean.Append(' ');
                continue;
            }
            if (c is '\'' or '"')
            {
                var startAt = clean.Length;
                var text = new StringBuilder();
                var j = i + 1;
                var closed = false;
                while (j < n)
                {
                    if (sql[j] == c)
                    {
                        if (At(j + 1) == c) { text.Append(c); j += 2; continue; }
                        closed = true;
                        break;
                    }
                    text.Append(sql[j++]);
                }
                if (!closed) return ("", tokens, c == '\'' ? "a string is not closed." : "a quoted name is not closed.");
                clean.Append(sql, i, j + 1 - i);
                tokens.Add(new Token(c == '\'' ? Kind.String : Kind.QuotedName, text.ToString(), startAt));
                i = j + 1;
                continue;
            }
            if (c == '$') return ("", tokens, "`$` (parameters or dollar-quoted strings) is not allowed.");
            if (char.IsLetter(c) || c == '_')
            {
                var j = i;
                while (j < n && (char.IsLetterOrDigit(sql[j]) || sql[j] == '_')) j++;
                tokens.Add(new Token(Kind.Word, sql[i..j], clean.Length));
                clean.Append(sql, i, j - i);
                i = j;
                continue;
            }
            if (char.IsDigit(c))
            {
                var j = i;
                while (j < n && (char.IsLetterOrDigit(sql[j]) || sql[j] is '_' or '.')) j++;
                clean.Append(sql, i, j - i);
                i = j;
                continue;
            }
            if (!char.IsWhiteSpace(c)) tokens.Add(new Token(Kind.Symbol, c.ToString(), clean.Length));
            clean.Append(c);
            i++;
        }

        return (clean.ToString(), tokens, null);
    }
}
