// Bridge to Monty (pydantic's Python sandbox, compiled to WebAssembly, in a Web Worker) for the chat's run_python tool.
// Adapted from catalog-browser. The runtime is vendored by scripts/vendor-monty.mjs into lib/monty and loaded lazily,
// only when first used. A classic script on purpose: dynamic import() works from it, and window.qcMonty exists before
// Blazor starts. The Python code gets no host functions: only its named inputs (earlier tool outputs).
(function () {
    const base = new URL('.', document.baseURI);
    let loading = null;

    /** Is the vendored runtime there? (A missing file makes some servers answer with index.html, hence the type check.) */
    async function available() {
        try {
            const response = await fetch(new URL('lib/monty/monty.js', base), { method: 'HEAD' });
            return response.ok && /javascript/.test(response.headers.get('content-type') || '');
        } catch (e) {
            return false;
        }
    }

    function load() {
        loading ??= (async () => {
            const monty = await import(new URL('lib/monty/monty.js', base).href);
            const pool = await monty.Monty.create({ workerUrl: new URL('lib/monty/monty-worker.js', base), maxProcesses: 1 });
            return { pool, CollectString: monty.CollectString };
        })();
        loading.catch(() => { loading = null; });
        return loading;
    }

    /** Python values arrive as Maps, Sets and BigInts; turn them into plain JSON-able values. */
    function plain(value) {
        if (value instanceof Map) return Object.fromEntries([...value].map(([k, v]) => [String(k), plain(v)]));
        if (value instanceof Set) return [...value].map(plain);
        if (Array.isArray(value)) return value.map(plain);
        if (typeof value === 'bigint') return Number(value);
        if (value instanceof Uint8Array) return Array.from(value);
        if (typeof value === 'number' && !Number.isFinite(value)) return String(value);
        return value;
    }

    /**
     * Runs Python with `inputs` (a JSON object: name -> value) as variables. Everything that can fail comes back as
     * { ok: false, error } rather than a rejected promise, so one bad snippet never breaks the chat's run.
     */
    async function run(code, inputsJson, limits) {
        let session = null;
        try {
            const { pool, CollectString } = await load();
            session = await pool.checkout({
                limits: { maxMemory: limits.maxMemory, maxFeedDurationSecs: limits.seconds, maxSuspensions: 20 },
            });
            const printed = new CollectString(64 * 1024);
            const value = await session.feedRun(code, { inputs: JSON.parse(inputsJson), printCallback: printed });
            return JSON.stringify({ ok: true, valueJson: JSON.stringify(plain(value) ?? null), stdout: printed.output });
        } catch (e) {
            const first = String((e && e.message) || e).split('\n').slice(0, 3).join(' ').slice(0, 400);
            return JSON.stringify({ ok: false, error: `${(e && e.constructor && e.constructor.name) || 'Error'}: ${first}`, stdout: '' });
        } finally {
            try { await session?.[Symbol.asyncDispose]?.(); } catch (e) { /* the worker is recycled anyway */ }
        }
    }

    window.qcMonty = { available, run, plain };
})();
