// Bridge to DuckDB-WASM, the engine that reads the QC results cache (adapted from catalog-browser's duckdb-bridge.js).
// The runtime is vendored by scripts/vendor-duckdb.mjs into lib/duckdb and loaded lazily, on the first query.
// The SQL (from Qc.Core's CacheSql) names the Parquet parts by absolute http(s) address; DuckDB reads them with HTTP
// requests, using range requests where the host allows them (the host must allow CORS, as S3 does when configured).
// Everything crosses to .NET as JSON text: { ok: true, columns, rows } or { ok: false, error }.
// Values are JSON null, numbers, strings or booleans; timestamps are ISO 8601 strings in UTC, and integers too large
// for a double are strings.
(function () {
    const base = new URL('.', document.baseURI);
    let loading = null;
    /** How far the engine's download has got. */
    const engine = { loaded: 0, total: 0, ready: false };

    /** Is the vendored runtime there? (A missing file makes some servers answer with index.html, hence the type check.) */
    async function available() {
        try {
            const response = await fetch(new URL('lib/duckdb/duckdb.js', base), { method: 'HEAD' });
            return response.ok && /javascript/.test(response.headers.get('content-type') || '');
        } catch (e) {
            return false;
        }
    }

    function load() {
        loading ??= (async () => {
            const duckdb = await import(new URL('lib/duckdb/duckdb.js', base).href);
            const worker = new Worker(new URL('lib/duckdb/duckdb-browser-eh.worker.js', base).href);
            const db = new duckdb.AsyncDuckDB(new duckdb.VoidLogger(), worker);
            await db.instantiate(new URL('lib/duckdb/duckdb-eh.wasm', base).href, null, p => {
                engine.loaded = p.bytesLoaded || 0;
                engine.total = p.bytesTotal || 0;
            });
            // Cache parts are small, so a host without range requests (a plain local static server) may be read whole.
            await db.open({ filesystem: { reliableHeadRequests: true, allowFullHTTPReads: true, forceFullHTTPReads: false } });
            const conn = await db.connect();
            // keep footers between queries (settings differ between versions)
            for (const setting of ['SET enable_http_metadata_cache = true', 'SET parquet_metadata_cache = true']) {
                try { await conn.query(setting); } catch (e) { /* not in this version */ }
            }
            engine.ready = true;
            return { db, conn };
        })();
        loading.catch(() => { loading = null; });
        return loading;
    }

    const fail = e => JSON.stringify({ ok: false, error: String((e && e.message) || e) });

    // Arrow type ids (apache-arrow's Type enum)
    const TIMESTAMP = 10, DATE = 8;

    /** A cell as a JSON value. */
    function plain(value, typeId) {
        if (value === null || value === undefined) return null;
        if (typeof value === 'bigint') {
            return value >= BigInt(Number.MIN_SAFE_INTEGER) && value <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(value) : value.toString();
        }
        if (value instanceof Date) return value.toISOString();
        // apache-arrow returns timestamps and dates as milliseconds since the epoch
        if ((typeId === TIMESTAMP || typeId === DATE) && typeof value === 'number') return new Date(value).toISOString();
        if (typeof value === 'number') return Number.isFinite(value) ? value : null;
        if (typeof value === 'boolean' || typeof value === 'string') return value;
        return String(value);
    }

    /** Runs `sql` (one or more statements) and answers with the rows of the last one. */
    async function query(sql) {
        try {
            const { conn } = await load();
            const table = await conn.query(sql);
            const fields = table.schema.fields;
            const columns = fields.map(f => f.name);
            const rows = table.toArray().map(row => fields.map(f => plain(row[f.name], f.type.typeId)));
            return JSON.stringify({ ok: true, columns, rows });
        } catch (e) {
            return fail(e);
        }
    }

    /** Starts the engine (downloading it the first time); `progress` reports how far it got. */
    async function warm() {
        try {
            await load();
            return JSON.stringify({ ok: true });
        } catch (e) {
            return fail(e);
        }
    }

    const progress = () => JSON.stringify(engine);

    window.qcDuckDb = { available, warm, progress, query };
})();
