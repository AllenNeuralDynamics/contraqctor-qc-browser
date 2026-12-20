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
/// <c>DROP</c>, <c>ALTER</c>, <c>EXPORT</c> and a few more), no function that reads files, runs SQL text or exposes the
/// engine (<c>read_*</c>, <c>duckdb_*</c>, <c>pragma_*</c>, <c>getenv</c>, <c>current_setting</c>, …), and nothing but
/// the views, the statement's CTEs, subqueries and value-making table functions where a table goes (an allowlist: DuckDB
/// opens files and URLs named there). Text inside string literals and quoted names is data, so a filter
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
        "glob", "sniff_csv", "query", "query_table", "iceberg_scan", "delta_scan", "getenv", "current_setting", "which_secret",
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
            if (token.Kind is Kind.Word or Kind.QuotedName && next is { Kind: Kind.Symbol, Text: "(" } && IsBlockedFunction(token.Text))
                return Reject($"`{token.Text}` reads files, runs other SQL or exposes the engine; query the views sessions, results and metrics instead.");
        }

        return CheckTables(tokens) is { } tableProblem ? Reject(tableProblem) : new SqlCheck(statement, null);
    }

    private static bool IsBlockedFunction(string name) =>
        FileFunctions.Contains(name)
        || name.StartsWith("read_", StringComparison.OrdinalIgnoreCase)
        || name.StartsWith("duckdb_", StringComparison.OrdinalIgnoreCase)
        || name.StartsWith("pragma_", StringComparison.OrdinalIgnoreCase);

    // ---- table references --------------------------------------------------------------------------------------

    private static readonly HashSet<string> Views = new(StringComparer.OrdinalIgnoreCase) { "sessions", "results", "metrics" };

    // table functions that only make values, never read anything
    private static readonly HashSet<string> ValueTableFunctions = new(StringComparer.OrdinalIgnoreCase) { "unnest", "range", "generate_series" };

    // keywords that end a FROM list (its commas no longer separate tables)
    private static readonly HashSet<string> EndOfFrom = new(StringComparer.OrdinalIgnoreCase)
    {
        "WHERE", "GROUP", "HAVING", "QUALIFY", "WINDOW", "ORDER", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT", "SELECT", "FETCH",
    };

    private static bool Is(Token t, string word) => t.Kind == Kind.Word && t.Text.Equals(word, StringComparison.OrdinalIgnoreCase);

    private static bool IsSymbol(Token t, string symbol) => t.Kind == Kind.Symbol && t.Text == symbol;

    /// <summary>
    /// Every table reference (after FROM, JOIN or TABLE, or after a comma in a FROM list) must name one of the views or a
    /// CTE of the statement, unqualified, or be a subquery or one of the value-making table functions. DuckDB opens
    /// files and URLs named in table position (a string, or a quoted name such as <c>"data.csv"</c>), so nothing else
    /// may stand there.
    /// </summary>
    private static string? CheckTables(List<Token> tokens)
    {
        var ctes = CteNames(tokens);
        if (ctes.FirstOrDefault(n => n.IndexOfAny(['.', '/', ':', '\\']) >= 0) is { } odd)
            return $"`{odd}` cannot name a table (a name with `.`, `/`, `:` or `\\`).";

        // one FROM-list state per parenthesis level
        var inFrom = new Stack<bool>();
        inFrom.Push(false);
        for (var i = 0; i < tokens.Count; i++)
        {
            var t = tokens[i];
            var tablePosition = false;
            if (IsSymbol(t, "("))
            {
                inFrom.Push(false);
                continue;
            }
            if (IsSymbol(t, ")"))
            {
                if (inFrom.Count > 1) inFrom.Pop();
                continue;
            }
            if (Is(t, "FROM"))
            {
                inFrom.Pop();
                inFrom.Push(true);
                tablePosition = true;
            }
            else if (Is(t, "JOIN") || Is(t, "TABLE")) tablePosition = true;
            else if (IsSymbol(t, ",") && inFrom.Peek()) tablePosition = true;
            else if (t.Kind == Kind.Word && EndOfFrom.Contains(t.Text))
            {
                inFrom.Pop();
                inFrom.Push(false);
            }

            if (tablePosition && TableReference(tokens, i + 1, ctes) is { } problem) return problem;
        }
        return null;
    }

    /// <summary>Why the table reference starting at <paramref name="at"/> is not allowed, or null when it is.</summary>
    private static string? TableReference(List<Token> tokens, int at, HashSet<string> ctes)
    {
        Token Get(int k) => k < tokens.Count ? tokens[k] : default;
        while (Is(Get(at), "LATERAL")) at++;
        var t = Get(at);
        var next = Get(at + 1);

        if (IsSymbol(t, "("))
        {
            // a subquery; its own tables are checked like any others
            var inner = at + 1;
            while (IsSymbol(Get(inner), "(")) inner++;
            return Is(Get(inner), "SELECT") || Is(Get(inner), "WITH")
                ? null
                : "only the views sessions, results and metrics, CTEs and (SELECT …) subqueries may be used as a table.";
        }

        if (t.Kind is Kind.Word or Kind.QuotedName)
        {
            if (IsSymbol(next, "("))
            {
                return t.Kind == Kind.Word && ValueTableFunctions.Contains(t.Text)
                    ? null
                    : $"`{t.Text}(…)` cannot be used as a table; query the views sessions, results and metrics.";
            }
            if (IsSymbol(next, "."))
                return $"`{t.Text}.…` cannot be used as a table; use the views sessions, results and metrics without a schema.";
            if (t.Text.IndexOfAny(['.', '/', ':', '\\']) < 0 && (Views.Contains(t.Text) || ctes.Contains(t.Text)))
                return null;
            return $"`{t.Text}` is not a table here; query the views sessions, results and metrics (or a CTE).";
        }

        return t.Kind == Kind.String
            ? "a quoted file name cannot be used as a table; query the views sessions, results and metrics."
            : "only the views sessions, results and metrics, CTEs and (SELECT …) subqueries may be used as a table.";
    }

    /// <summary>
    /// The names the statement's WITH clauses define. Each WITH is followed, at its own parenthesis level, by
    /// <c>name [(columns)] AS [[NOT] MATERIALIZED] ( … )</c>, separated by commas; anything else ends the list.
    /// </summary>
    private static HashSet<string> CteNames(List<Token> tokens)
    {
        Token Get(int k) => k < tokens.Count ? tokens[k] : default;
        var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        for (var i = 0; i < tokens.Count; i++)
        {
            if (!Is(tokens[i], "WITH")) continue;
            var k = i + 1;
            if (Is(Get(k), "RECURSIVE")) k++;
            while (true)
            {
                var name = Get(k);
                if (name.Kind is not (Kind.Word or Kind.QuotedName)) break;
                k++;
                if (IsSymbol(Get(k), "("))
                {
                    // a column list: names and commas only
                    k++;
                    while (Get(k).Kind is Kind.Word or Kind.QuotedName || IsSymbol(Get(k), ",")) k++;
                    if (!IsSymbol(Get(k), ")")) break;
                    k++;
                }
                if (!Is(Get(k), "AS")) break;
                k++;
                if (Is(Get(k), "NOT")) k++;
                if (Is(Get(k), "MATERIALIZED")) k++;
                if (!IsSymbol(Get(k), "(")) break;
                names.Add(name.Text);

                // skip the CTE's body to its closing parenthesis
                var depth = 0;
                for (; k < tokens.Count; k++)
                {
                    if (IsSymbol(tokens[k], "(")) depth++;
                    else if (IsSymbol(tokens[k], ")") && --depth == 0) break;
                }
                k++;
                if (!IsSymbol(Get(k), ",")) break;
                k++;
            }
        }
        return names;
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
            if (char.IsAsciiDigit(c))
            {
                // only what continues a numeric literal: digits and `_`, one `.`, then an exponent with digits.
                // Letters after it start a new word, as DuckDB reads `1FROM` as `1 FROM`.
                var j = i;
                while (j < n && (char.IsAsciiDigit(sql[j]) || sql[j] == '_')) j++;
                if (j < n && sql[j] == '.')
                {
                    j++;
                    while (j < n && (char.IsAsciiDigit(sql[j]) || sql[j] == '_')) j++;
                }
                if (j < n && sql[j] is 'e' or 'E')
                {
                    var k = j + 1;
                    if (k < n && sql[k] is '+' or '-') k++;
                    if (k < n && char.IsAsciiDigit(sql[k]))
                    {
                        j = k;
                        while (j < n && char.IsAsciiDigit(sql[j])) j++;
                    }
                }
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
