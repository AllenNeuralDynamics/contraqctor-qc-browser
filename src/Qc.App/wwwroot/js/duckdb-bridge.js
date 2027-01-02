// Bridge to DuckDB-WASM, the engine that reads the QC results cache (adapted from catalog-browser's duckdb-bridge.js).
// The runtime is vendored by scripts/vendor-duckdb.mjs into lib/duckdb and loaded lazily, on the first query.
// Before the views are defined, localParts downloads the cache's Parquet parts whole, six at a time, from this thread,
// keeps them in the browser's Cache Storage (parts are immutable and uniquely named, so a kept part never goes stale)
// and registers them with DuckDB, so DuckDB reads them from memory instead of with one synchronous HTTP request after
// another (HEAD, footer, columns: hundreds of round trips for a cache of many parts). The SQL (from Qc.Core's
// CacheSql) names a registered part by its local name, and any other part by its absolute http(s) address, which
// DuckDB then reads with HTTP requests, using range requests where the host allows them (the host must allow CORS, as
// S3 does when configured).
// Everything crosses to .NET as JSON text: { ok: true, columns, rows } or { ok: false, error }.
// Values are JSON null, numbers, strings, booleans or arrays of these (list columns); timestamps are ISO 8601 strings
// in UTC, and integers too large for a double are strings.
(function () {
    const base = new URL('.', document.baseURI);
    let loading = null;

    function load() {
        loading ??= (async () => {
            const duckdb = await import(new URL('lib/duckdb/duckdb.js', base).href);
            const worker = new Worker(new URL('lib/duckdb/duckdb-browser-eh.worker.js', base).href);
            const db = new duckdb.AsyncDuckDB(new duckdb.VoidLogger(), worker);
            await db.instantiate(new URL('lib/duckdb/duckdb-eh.wasm', base).href);
            // Cache parts are small, so a host without range requests (a plain local static server) may be read whole.
            await db.open({ filesystem: { reliableHeadRequests: true, allowFullHTTPReads: true, forceFullHTTPReads: false } });
            const conn = await db.connect();
            // keep footers between queries (settings differ between versions)
            for (const setting of ['SET enable_http_metadata_cache = true', 'SET parquet_metadata_cache = true']) {
                try { await conn.query(setting); } catch (e) { /* not in this version */ }
            }
            return { db, conn };
        })();
        loading.catch(() => { loading = null; });
        return loading;
    }

    const fail = e => JSON.stringify({ ok: false, error: String((e && e.message) || e) });

    // Arrow type ids (apache-arrow's Type enum)
    const TIMESTAMP = 10, DATE = 8, LIST = 12;

    /** A cell as a JSON value. */
    function plain(value, type) {
        const typeId = type && type.typeId;
        if (value === null || value === undefined) return null;
        // a list column's cell is an Arrow vector of its items
        if (typeId === LIST && typeof value[Symbol.iterator] === 'function') {
            const item = type.children && type.children[0] && type.children[0].type;
            return Array.from(value, v => plain(v, item));
        }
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
            const rows = table.toArray().map(row => fields.map(f => plain(row[f.name], f.type)));
            return JSON.stringify({ ok: true, columns, rows });
        } catch (e) {
            return fail(e);
        }
    }

    // ---- cache parts held locally ----

    const STORE = 'qc-cache-parts-v1';
    const CONCURRENCY = 6;
    /** Parts registered with DuckDB in this page: absolute address -> local name. */
    const registered = new Map();

    // The address as a plain path, so names keep the order of the addresses (the views prefer the first part by name)
    // and hold nothing DuckDB would read as a protocol or a glob.
    const localName = url => {
        const u = new URL(url);
        return ('qc-parts/' + u.host + u.pathname).replace(/[^A-Za-z0-9._\/-]/g, '_');
    };

    async function openStore() {
        try { return 'caches' in self ? await caches.open(STORE) : null; } catch (e) { return null; }
    }

    /** The bytes of a part: from the store, else downloaded (and stored); { missing } on 404; null when it cannot be had. */
    async function download(url, store) {
        if (store) {
            try {
                const kept = await store.match(url);
                if (kept) return { bytes: new Uint8Array(await kept.arrayBuffer()) };
            } catch (e) { /* read it again */ }
        }
        let response;
        try {
            response = await fetch(url, { mode: 'cors', credentials: 'omit' });
        } catch (e) {
            return null; // no CORS for fetch, or offline: DuckDB reads it over HTTP
        }
        if (response.status === 404) return { missing: true };
        if (!response.ok) return null;
        const buffer = await response.arrayBuffer();
        if (store) {
            // a copy: registering the part hands its buffer to the worker
            store.put(url, new Response(buffer.slice(0), { headers: { 'content-type': 'application/octet-stream' } })).catch(() => { });
        }
        return { bytes: new Uint8Array(buffer) };
    }

    /** Removes the stored parts of the cache at `scope` that are not in `keep`. */
    async function evict(store, scope, keep) {
        try {
            for (const request of await store.keys()) {
                if (request.url.startsWith(scope) && !keep.has(request.url)) await store.delete(request);
            }
        } catch (e) { /* tried again on the next load */ }
    }

    /**
     * Makes the parts at `urls` (the cache folder `scope` lists them all) local: answers
     * { ok, names: { url: local name }, missing: [url] }; a part neither named nor missing is read over HTTP.
     * When `scope` is supplied, its parts registered or stored before that are not in `urls` any more are dropped.
     */
    async function localParts(urls, scope) {
        try {
            // the parts download while the engine starts (on a first load it is itself a large download)
            const engine = load();
            engine.catch(() => { });
            const store = await openStore();
            const names = {}, missing = [];
            const todo = urls.filter(url => {
                if (!registered.has(url)) return true;
                names[url] = registered.get(url);
                return false;
            });
            let next = 0;
            const worker = async () => {
                while (next < todo.length) {
                    const url = todo[next++];
                    const got = await download(url, store);
                    if (!got) continue;
                    if (got.missing) { missing.push(url); continue; }
                    const name = localName(url);
                    const { db } = await engine;
                    await db.registerFileBuffer(name, got.bytes);
                    registered.set(url, name);
                    names[url] = name;
                }
            };
            await Promise.all(Array.from({ length: Math.min(CONCURRENCY, todo.length) }, worker));
            const { db } = await engine;

            if (scope) {
                const keep = new Set(urls);
                for (const [url, name] of [...registered]) {
                    if (url.startsWith(scope) && !keep.has(url)) {
                        registered.delete(url);
                        db.dropFile(name).catch(() => { });
                    }
                }
                if (store) evict(store, scope, keep);
            }
            return JSON.stringify({ ok: true, names, missing });
        } catch (e) {
            return JSON.stringify({ ok: false, error: String((e && e.message) || e), names: {}, missing: [] });
        }
    }

    /** Starts the engine, so it loads while other work (reading the manifest) goes on; a failure shows on the first query. */
    async function warmUp() {
        try { await load(); } catch (e) { /* reported by the query */ }
    }

    window.qcDuckDb = { query, localParts, warmUp };
})();
