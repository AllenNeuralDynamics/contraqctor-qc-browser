import { describe, it, before, after, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { launch, openApp, appUrl, columns, waitForColumns, FIXTURES } from '../helpers.mjs';
import { installFakeAnthropic, message, text, toolUse, apiError } from '../fake-anthropic.mjs';

const KEY = 'sk-ant-api03-FAKE-test-key-1234567890';
const ROOT = `?root=${FIXTURES}&range=all`;

// the ~25 MB Python runtime is vendored by scripts/vendor-monty.mjs and not committed
const vendored = await fetch(new URL('lib/monty/monty.js', appUrl()), { method: 'HEAD' })
  .then(r => r.ok && /javascript/.test(r.headers.get('content-type') ?? ''))
  .catch(() => false);

describe('the chat', () => {
  let browser, app;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });
  beforeEach(async () => { app = await openApp(browser, ROOT); });
  afterEach(async () => {
    assert.deepEqual(app.problems, [], 'unexpected console errors');
    await app.context.close();
  });

  const openPanel = async () => { await app.page.click('.agent-btn'); await app.page.waitForSelector('.agent'); };
  const saveKey = async ({ model, remember } = {}) => {
    await app.page.fill('.agent-settings input[type=password]', KEY);
    if (model) await app.page.check(`.agent-settings label:has-text("${model}") input[type=radio]`);
    if (remember) await app.page.check('.agent-settings label.remember input[type=checkbox]');
    await app.page.click('.agent-settings button:text("save")');
    await app.page.waitForSelector('.agent textarea');
  };
  const ask = async question => {
    await app.page.fill('.agent textarea', question);
    await app.page.press('.agent textarea', 'Enter');
  };
  // the run is over: every tool card has finished and the send button is back
  const settled = (tools, timeout = 60000) => app.page.waitForFunction(n => {
    const cards = [...document.querySelectorAll('.agent details.tool')];
    return cards.length >= n && cards.every(c => !/Running…/.test(c.textContent)) && document.querySelector('.agent .btn.send');
  }, tools, { timeout });
  const resultOf = async index => {
    const tool = app.page.locator('.agent details.tool').nth(index);
    await tool.locator('summary').click();
    return tool.textContent();
  };
  const storage = () => app.page.evaluate(() => ({
    key: localStorage.getItem('contraqctor-qc.agent.key'),
    model: localStorage.getItem('contraqctor-qc.agent.model'),
    sessionKey: sessionStorage.getItem('contraqctor-qc.agent.key'),
  }));

  // ---- settings ------------------------------------------------------------------------------------------------

  it('asks for a key first, and offers sonnet and haiku only', async () => {
    await openPanel();
    await app.page.waitForSelector('.agent-settings');
    assert.equal((await app.page.$$('.agent textarea')).length, 0, 'no chat until there is a key');
    assert.match(await app.page.textContent('.agent > footer'), /Add your Anthropic API key/);
    const labels = await app.page.$$eval('.agent-settings .models label', ls => ls.map(l => l.textContent.replace(/\s+/g, ' ').trim()));
    assert.equal(labels.length, 2);
    assert.match(labels[0], /Sonnet 5\.5/);
    assert.match(labels[1], /Haiku 5\.5/);
    assert.doesNotMatch(await app.page.textContent('.agent-settings'), /opus/i);
    assert.match(await app.page.textContent('.agent-settings'), /only to api\.anthropic\.com/);
  });

  it('a saved model that is no longer offered (opus) falls back to sonnet', async () => {
    await app.page.evaluate(() => localStorage.setItem('contraqctor-qc.agent.model', 'claude-opus-5-5'));
    await app.page.reload();
    await app.page.waitForSelector('table.matrix', { timeout: 90000 });
    await openPanel();
    await app.page.waitForSelector('.agent-settings');
    assert.equal(await app.page.isChecked('.agent-settings label:has-text("sonnet") input[type=radio]'), true);
    await saveKey();
    assert.match(await app.page.textContent('.agent > header .model'), /Sonnet 5\.5/);
  });

  it('keeps the key in sessionStorage by default, the model in localStorage, and forgets the key', async () => {
    await openPanel();
    const remember = app.page.locator('.agent-settings label.remember');
    assert.equal(await remember.locator('input[type=checkbox]').isChecked(), false, 'remembering is opt-in');
    assert.match(await remember.textContent(), /Remember on this device/);
    assert.match(await remember.textContent(), /Other sites on allenneuraldynamics\.github\.io can read/);
    await saveKey({ model: 'haiku' });
    let s = await storage();
    assert.equal(s.sessionKey, KEY);
    assert.equal(s.key, null, 'not in localStorage unless remembered');
    assert.equal(s.model, 'claude-haiku-5-5');
    assert.match(await app.page.textContent('.agent > header .model'), /Haiku 5\.5/);

    // a reload in the same tab keeps it
    await app.page.reload();
    await app.page.waitForSelector('table.matrix');
    await openPanel();
    await app.page.waitForSelector('.agent textarea');

    await app.page.click('.agent .ibtn[aria-label="chat settings"]');
    await app.page.click('.agent-settings button:text("Forget the key")');
    s = await storage();
    assert.equal(s.sessionKey, null);
    assert.equal(s.key, null);
    await app.page.waitForFunction(() => !document.querySelector('.agent textarea'));
  });

  it('keeps the key in localStorage only when asked to remember it, and forgetting clears both stores', async () => {
    await openPanel();
    await saveKey({ remember: true });
    let s = await storage();
    assert.equal(s.key, KEY);
    assert.equal(s.sessionKey, null);

    // a new tab (no sessionStorage) still has it, and the box stays ticked
    const other = await app.context.newPage();
    await other.goto(app.page.url());
    await other.waitForSelector('table.matrix');
    await other.click('.agent-btn');
    await other.waitForSelector('.agent textarea');
    await other.click('.agent .ibtn[aria-label="chat settings"]');
    assert.equal(await other.locator('.agent-settings label.remember input[type=checkbox]').isChecked(), true);
    await other.close();

    await app.page.click('.agent .ibtn[aria-label="chat settings"]');
    await app.page.evaluate(() => sessionStorage.setItem('contraqctor-qc.agent.key', 'stale'));
    await app.page.click('.agent-settings button:text("Forget the key")');
    s = await storage();
    assert.equal(s.key, null);
    assert.equal(s.sessionKey, null);
  });

  // ---- a conversation ------------------------------------------------------------------------------------------

  it('answers a question with a query_cache call over the real cache', async () => {
    const api = await installFakeAnthropic(app.page, [
      message('tool_use', [text('Counting.'), toolUse('t1', 'query_cache', { sql: 'SELECT count(*) AS n, count(DISTINCT rig_name) AS rigs FROM sessions' })], { input: 200, output: 30 }),
      message('end_turn', [text('There are **3** sessions on 2 rigs.')], { input: 50, output: 12, cacheRead: 280 }),
    ]);
    await openPanel();
    await saveKey();
    await ask('how many sessions?');
    await settled(1);

    assert.equal(await app.page.textContent('.agent .msg.user'), 'how many sessions?');
    assert.match(await app.page.locator('.agent .msg.assistant').last().innerHTML(), /There are <strong>3<\/strong> sessions on 2 rigs\./);
    const tool = app.page.locator('.agent details.tool');
    assert.equal(await tool.count(), 1);
    assert.match(await tool.locator('summary').textContent(), /query_cache[\s\S]*Done/);
    const detail = await resultOf(0);
    assert.match(detail, /"rows":\[\{"n":3,"rigs":2\}\]/);
    assert.match(detail, /"saved_as":"r1"/);
    assert.match(await app.page.textContent('.agent .usage'), /2 steps, 250 tokens in, 42 out, 280 cached/);

    // what was sent
    assert.equal(api.calls.length, 2);
    const [first, second] = api.calls;
    assert.equal(first.url, 'https://api.anthropic.com/v1/messages');
    assert.equal(first.headers['x-api-key'], KEY);
    assert.equal(first.headers['anthropic-dangerous-direct-browser-access'], 'true');
    assert.equal(first.body.model, 'claude-sonnet-5-5');
    assert.equal(first.body.output_config.effort, 'low');
    assert.deepEqual(first.body.tools.map(t => t.name).slice(0, 4), ['query_cache', 'get_session_results', 'show_view', 'show_insight']);
    assert.ok(first.body.tools.every(t => t.strict === true));
    assert.equal(first.body.system[0].cache_control.type, 'ephemeral');
    assert.match(first.body.messages.at(-1).content, /Today's date: \d{4}-\d\d-\d\d[\s\S]*how many sessions\?$/);
    const toolResult = second.body.messages.at(-1).content.find(b => b.type === 'tool_result');
    assert.equal(toolResult.tool_use_id, 't1');
    assert.match(toolResult.content, /"n":3/);
  });

  it('refuses a query that is not read-only and shows the tool as failed', async () => {
    const api = await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'query_cache', { sql: 'DROP TABLE sessions' }), toolUse('b', 'query_cache', { sql: 'SELECT 1; SELECT 2' })]),
      message('end_turn', [text('I can only read.')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('drop it');
    await settled(2);
    const tools = app.page.locator('.agent details.tool');
    assert.match(await tools.nth(0).getAttribute('class'), /failed/);
    assert.match(await tools.nth(1).getAttribute('class'), /failed/);
    const results = api.calls[1].body.messages.at(-1).content;
    assert.ok(results.every(r => r.is_error === true));
    assert.match(results[0].content, /not allowed/);
    // the cache is untouched
    assert.equal(await app.page.locator('table.matrix thead th.col').count(), 3);
  });

  it('reads one session\'s results without tracebacks', async () => {
    const api = await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'get_session_results', { asset_name: 'rig-b_100001_2026-01-07', include_tracebacks: false })]),
      message('end_turn', [text('One test raised an error.')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('what went wrong on 01-07?');
    await settled(1);
    const content = api.calls[1].body.messages.at(-1).content[0].content;
    assert.match(content, /"status":"error"/);
    assert.doesNotMatch(content, /"traceback"/);
  });

  it('sets the matrix filters with show_view', async () => {
    await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'show_view', { filters: { range: '', from: '', to: '', rigs: ['rig-a'], subjects: [], experimenters: [], sessions: [], contract: '', only_failing: false } })]),
      message('end_turn', [text('Showing rig-a.')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('only rig-a');
    await settled(1);
    await waitForColumns(app.page, 2);
    assert.deepEqual(await columns(app.page), ['01-06 100002', '01-05 100001']);
    assert.match(app.page.url(), /[?&]rig=rig-a(&|$)/);
    assert.match(app.page.url(), /root=/, 'the data root is kept');
    // the panel stays open with the conversation
    assert.match(await app.page.textContent('.agent'), /Showing rig-a\./);
  });

  it('opens an insight with show_insight: sessions compared with a reference', async () => {
    await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'show_insight', {
        view: 'compare',
        filters: { range: '', from: '', to: '', rigs: [], subjects: [], experimenters: [], sessions: [], contract: '', only_failing: false },
        sessions: ['rig-a_100001_2026-01-05', 'rig-a_100002_2026-01-06'],
      })]),
      message('end_turn', [text('Comparing the two rig-a sessions.')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('how do the two rig-a sessions differ?');
    await settled(1);
    await app.page.waitForSelector('.compare-page table.compare-grid', { timeout: 90000 });
    assert.match(app.page.url(), /\/compare\?ref=rig-a_100001_2026-01-05&s=rig-a_100002_2026-01-06&root=/);
    assert.match(await resultOf(0), /"view":"compare\?ref=rig-a_100001_2026-01-05&s=rig-a_100002_2026-01-06"/);
  });

  it('keeps the conversation across questions', async () => {
    const api = await installFakeAnthropic(app.page, [
      message('end_turn', [text('First answer.')]),
      message('end_turn', [text('Second answer.')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('one');
    await app.page.waitForSelector('.agent .msg.assistant');
    await ask('two');
    await app.page.waitForFunction(() => document.querySelectorAll('.agent .msg.assistant').length === 2);
    assert.deepEqual(api.calls[1].body.messages.map(m => m.role), ['user', 'assistant', 'user']);
    assert.match(JSON.stringify(api.calls[1].body.messages[1]), /First answer/);
  });

  // ---- failures ------------------------------------------------------------------------------------------------

  it('explains a rejected key and points at the settings', async () => {
    await installFakeAnthropic(app.page, [apiError(401, 'authentication_error', 'invalid x-api-key')]);
    await openPanel();
    await saveKey();
    await ask('hello');
    await app.page.waitForSelector('.agent .error');
    const error = await app.page.textContent('.agent .error');
    assert.match(error, /rejected the API key/);
    assert.ok(!error.includes(KEY));
    await app.page.click('.agent .error button:text("open settings")');
    await app.page.waitForSelector('.agent-settings');
  });

  it('stops a run on request and lets you ask again', async () => {
    await installFakeAnthropic(app.page, [{ hang: true }, message('end_turn', [text('Back again.')])]);
    await openPanel();
    await saveKey();
    await ask('slow one');
    await app.page.waitForSelector('.agent .btn.stop');
    await app.page.click('.agent .btn.stop');
    await app.page.waitForSelector('.agent .note:text("stopped")');
    await app.page.waitForSelector('.agent .btn.send');
    await ask('again');
    await app.page.waitForFunction(() => [...document.querySelectorAll('.agent .msg.assistant')].at(-1)?.textContent.includes('Back again'));
  });

  it('sends the key only to api.anthropic.com and never shows it', async () => {
    const seen = [];
    app.page.on('request', r => {
      const h = r.headers();
      if (Object.values(h).some(v => v.includes(KEY)) || (r.postData() ?? '').includes(KEY) || r.url().includes(KEY)) seen.push(new URL(r.url()).host);
    });
    await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'query_cache', { sql: 'SELECT 1 AS one' })]),
      message('end_turn', [text('ok')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('hello');
    await settled(1);
    assert.deepEqual([...new Set(seen)], ['api.anthropic.com']);
    assert.ok(!(await app.page.content()).includes(KEY), 'the key must never be in the page');
    assert.ok(!app.page.url().includes(KEY));
  });

  // ---- Python ----------------------------------------------------------------------------------------------------

  it('offers run_python only when the runtime is present', async () => {
    await app.context.close();
    app = await openApp(browser, '', { wait: null });
    await app.page.route('**/lib/monty/monty.js', r => r.fulfill({ status: 404, body: 'gone' }));
    await app.page.goto(appUrl() + ROOT);
    await app.page.waitForSelector('table.matrix', { timeout: 90000 });
    const api = await installFakeAnthropic(app.page, [message('end_turn', [text('hi')])]);
    await openPanel();
    await saveKey();
    await ask('hello');
    await app.page.waitForSelector('.agent .msg.assistant');
    assert.ok(!api.calls[0].body.tools.some(t => t.name === 'run_python'));
    app.problems.length = 0; // the 404 of the hidden runtime is expected
  });

  it('runs Python over an earlier query result', { skip: !vendored && 'run scripts/vendor-monty.mjs first' }, async () => {
    const code = 'rows = r1\nprint("rows", len(rows))\n{"failing": sum(r["n"] for r in rows if r["status"] in ("failed", "error"))}';
    const api = await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'query_cache', { sql: 'SELECT status, count(*) AS n FROM results GROUP BY status ORDER BY status' })]),
      message('tool_use', [toolUse('b', 'run_python', { code, inputs: ['r1'] })]),
      message('tool_use', [toolUse('c', 'run_python', { code: '1 / 0', inputs: [] })]),
      message('end_turn', [text('Done.')]),
    ]);
    await openPanel();
    await saveKey();
    await ask('how many failing results?');
    await settled(3, 90000);
    const tool = api.calls[0].body.tools.find(t => t.name === 'run_python');
    assert.ok(tool, 'run_python is offered');
    assert.deepEqual(tool.input_schema.required, ['code', 'inputs']);

    const python = api.calls[2].body.messages.at(-1).content[0];
    assert.equal(python.is_error, undefined);
    assert.match(python.content, /"ok":true/);
    assert.match(python.content, /"stdout":"rows \d+\\n"/);
    assert.match(python.content, /"value":\{"failing":\d+\}/);

    const failed = api.calls[3].body.messages.at(-1).content[0].content;
    assert.match(failed, /"ok":false/);
    assert.match(failed, /ZeroDivisionError/);
    assert.equal((await app.page.$$('.agent .error')).length, 0, 'a Python error does not fail the run');
  });

  it('stops runaway Python and keeps it away from the network and files', { skip: !vendored && 'run scripts/vendor-monty.mjs first' }, async () => {
    const api = await installFakeAnthropic(app.page, [
      message('tool_use', [toolUse('a', 'run_python', { code: 'while True:\n    pass', inputs: [] })]),
      message('tool_use', [
        toolUse('b', 'run_python', { code: 'import urllib.request\nurllib.request.urlopen("https://example.org")', inputs: [] }),
        toolUse('c', 'run_python', { code: 'open("/etc/passwd").read()', inputs: [] }),
      ]),
      message('end_turn', [text('None of that worked.')]),
    ]);
    await openPanel();
    await saveKey();
    const t0 = Date.now();
    await ask('escape');
    await settled(3, 90000);
    assert.match(api.calls[1].body.messages.at(-1).content[0].content, /"ok":false.*(Timeout|time)/i);
    assert.ok(Date.now() - t0 < 40000, 'cut off at about the 5 s limit');
    for (const r of api.calls[2].body.messages.at(-1).content) assert.match(r.content, /"ok":false/);
  });
});
