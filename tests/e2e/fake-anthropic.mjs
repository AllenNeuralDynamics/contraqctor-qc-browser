// A scripted stand-in for api.anthropic.com (from catalog-browser). It answers the CORS preflight a browser makes, then
// replies to each Messages request with the next scripted response. Tests never need a real key and never reach the real API.

const CORS = {
  'access-control-allow-origin': '*',
  'access-control-allow-headers': '*',
  'access-control-allow-methods': 'POST, OPTIONS',
};

export const text = t => ({ type: 'text', text: t, citations: null });
export const toolUse = (id, name, input) => ({ type: 'tool_use', id, name, input, caller: { type: 'direct' } });

export const message = (stopReason, content, { input = 100, output = 20, cacheRead = 0, cacheWrite = 0 } = {}) => ({
  id: 'msg_fake', type: 'message', role: 'assistant', model: 'claude-sonnet-5-5', content,
  stop_reason: stopReason, stop_sequence: null,
  usage: { input_tokens: input, output_tokens: output, cache_creation_input_tokens: cacheWrite, cache_read_input_tokens: cacheRead },
});

export const apiError = (status, type, msg) => ({ status, body: { type: 'error', error: { type, message: msg } } });

/**
 * @param page    Playwright page
 * @param script  array of replies, each a message object, an apiError(...), or a function(body) returning one.
 *                A reply with `hang: true` never answers (to test Stop).
 */
export async function installFakeAnthropic(page, script) {
  const queue = [...script];
  const calls = [];

  await page.route('https://api.anthropic.com/**', async route => {
    const request = route.request();
    if (request.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: CORS });

    const body = JSON.parse(request.postData() ?? '{}');
    calls.push({ headers: request.headers(), body, url: request.url() });

    let next = queue.shift();
    if (typeof next === 'function') next = next(body);
    if (!next) return route.fulfill({ status: 500, headers: CORS, body: JSON.stringify({ type: 'error', error: { type: 'api_error', message: 'script exhausted' } }) });
    if (next.hang) return; // never answered; the page aborts the request when stopped
    if (next.status) return route.fulfill({ status: next.status, headers: { ...CORS, 'content-type': 'application/json' }, body: JSON.stringify(next.body) });
    return route.fulfill({ status: 200, headers: { ...CORS, 'content-type': 'application/json' }, body: JSON.stringify(next) });
  });

  return { calls };
}
