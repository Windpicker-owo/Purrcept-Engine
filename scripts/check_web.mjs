/**
 * 使用真实打包产物验收 WebUI，HTTP 只返回内存中的合成宿主投影。
 * 不启动 Engine、不读取配置或凭据；验证首页、对话、行为审查、记忆手账、设备、记录、用量与设置。
 * 先运行 frontend 的 build，再执行本文件；截图写入 ignored .validation/webui。
 */
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdir, readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs';
import { host, paused } from '../frontend/tests/fixtures.ts';

const output = fileURLToPath(new URL('../.validation/webui/', import.meta.url));
await mkdir(output, { recursive: true });
const now = Math.floor(Date.now() / 1000);
const call = (id, path, state) => ({
  call_id: id, path, state, started_at: now - 120,
  finished_at: state === 'started' ? null : now - 100, error_type: null,
  error: null, result: null, media_count: 0,
});
const example = {
  ...host(),
  devices: [
    { instance_id: 'qq', kind: 'qq', revision: '1', state: { state: 'online', mode: 'forward' }, controls: [{ key: 'reconnect', title: '重新连接 QQ', fields: [] }], has_preview: false },
    { instance_id: 'voice', kind: 'voice_input', revision: '1', state: { state: 'stopped', mode: 'asr', device: 0, devices_loaded: true, devices: [{ index: 0, name: '测试麦克风' }], available_modes: ['asr'], asr_ready: true, audio_ready: false, vad_interrupt_enabled: true, latest_input: { processing_stage: 'failed' } }, controls: [{ key: 'start', title: '开始收音', fields: ['device', 'mode'] }, { key: 'set_vad_interrupt', title: 'VAD 自动停播', fields: ['enabled'] }], has_preview: false },
    { instance_id: 'computer', kind: 'computer', revision: '1', state: { connected: true, observing: false, foreground: '示例工作区' }, controls: [], has_preview: false },
  ],
  activities: [{ ...paused, goal: '整理今天的阅读笔记', remaining_seconds: 1500, progress_preview: { text: '已整理三篇文章的要点，等待继续。', truncated: false, original_chars: 21 } }],
  recent_actions: [
    { action_id: 'recent', state: 'completed', created_at: now - 30, finished_at: now - 20, error: null, calls: [call('read', 'me.computer.status', 'confirmed')] },
    { action_id: 'uncertain', state: 'failed', created_at: now - 120, finished_at: now - 100, error: null, calls: [call('saved', 'me.notebook.write', 'confirmed'), call('sent', 'me.qq.send', 'unknown'), call('next', 'me.audio.say', 'not_started')] },
  ],
};
let snapshot = structuredClone(example);
let disconnected = false;
let snapshotDelayed = false;
const firstSnapshot = Promise.withResolvers();
const writes = [];
let proactiveControls = false;
let reviewControls = false;
let storageCleanAllowed = false;
const storageCleanRequests = [];
const reviewRequests = [];
const reviewMaterial = {
  target: { kind: 'action', id: 'uncertain', state: 'failed' }, actions: [],
  revision: 'review-v1', turn_id: 'example-turn',
  stimuli: [
    { input_id: 'stimulus-one', adapter_id: 'test', display_name: '审查样本', text: '我正在忙，稍后再聊。', occurred_at: '2026-10-28T10:00:00+08:00', received_at: '2026-10-28T10:00:01+08:00', media: [] },
    { input_id: 'stimulus-two', adapter_id: 'test', display_name: '审查样本', text: '请先不要发消息。', occurred_at: '2026-10-28T10:00:02+08:00', received_at: '2026-10-28T10:00:03+08:00', media: [] },
  ],
  action: { action_id: 'uncertain', state: 'failed', source: 'await me.qq.send(text="再聊聊吧")', output: '', result_json: null, error: null,
    calls: [{ call_id: 'sent', path: 'me.qq.send', state: 'unknown', arguments_json: '{"text":"再聊聊吧"}', result_json: null, error: '平台尚未确认' }] },
  feedback: [],
};
const syntheticConfig = {
  available: true,
  schema_version: 2,
  config_name: 'purrcept.toml',
  revision: 'cfg-v1',
  validation_error: null,
  placeholder_warnings: [],
  general: { data_dir: '.purrcept-engine', console: true, web_enabled: true, web_port: 8765, log_level: 'INFO' },
  subject: {
    foreground: 'main',
    attention: '',
    proactive_thinking: false,
    proactive_idle_seconds: 600,
    attention_batch_seconds: 10, attention_batch_size: 20, observe_inbox_per_source_limit: 20,
    foreground_turn: { max_requests: 24, total_seconds: 1200 },
    foreground_retry: { attempts: 2, attempt_seconds: 240, total_seconds: 420 },
    character: { name: '小咕', one_line: '测试伙伴', persona: '', relationship: '', speech_style: '', notes: '' },
  },
  storage: {
    history_retention_days: 60, evidence_ttl_hours: 24, evidence_max_mb: 32,
    media_retention_days: 14, audio_retention_days: 3, media_max_mb: 512,
    debug_trace_max_count: 100, debug_trace_max_mb: 32, debug_trace_ttl_hours: 48, maintenance_interval_minutes: 15,
  },
  models: [
    { name: 'main', kind: 'generation', model: 'openai/deepseek-chat', api_base: 'https://api.deepseek.com/v1', proxy: '', api_key_hint: '环境变量：${DEEPSEEK_API_KEY}', env_expr: '${DEEPSEEK_API_KEY}', has_api_key: true, supports_contents: ['text'], context_window: 64000, max_output_tokens: 4096, input_limit: null, reasoning_effort: '' },
    { name: 'fast', kind: 'decision', model: 'openrouter/typesafe/jev-1.13', api_base: '', proxy: '', api_key_hint: '已设置', env_expr: null, has_api_key: true, supports_contents: ['text', 'image'], context_window: 64000, max_output_tokens: 4096, input_limit: 12000, reasoning_effort: '' },
  ],
  plugins: [],
  plugin_catalog: [
    { name: 'notebook', title: '随身笔记与长期记忆 (Notebook)', capability_prefix: 'me.notebook.*', extra: null, summary: 'Markdown 随笔与长期记忆', key_fields: [['notebook_dir', '笔记根目录']], default_config: { notebook_dir: 'notes' }, snippet: '[[plugins]]' },
  ],
  raw_toml: 'schema_version = 2\n',
};
const syntheticStorageStats = {
  db_bytes: 2 * 1024 * 1024, wal_bytes: 128 * 1024, logical_db_bytes: 2 * 1024 * 1024,
  freelist_pages: 4, freelist_bytes: 16 * 1024, media_disk_bytes: 512 * 1024,
  media_count: 6, pinned_media_count: 2, debug_trace_bytes: 64 * 1024,
  journal_mode: 'wal', auto_vacuum: 2, table_counts: { inputs: 12 }, top_tables: [{ name: 'inputs', bytes: 65536 }],
};
const syntheticNotes = new Map([
  ['journal/today.md', '# 今日随笔\n\n| 项目 | 状态 |\n| --- | --- |\n| **心情** | `很不错` |\n\n参考 [官网](https://example.com)。\n'],
]);
const syntheticChat = {
  console_enabled: true, character_name: '小咕', foreground_busy: false, can_process: true,
  inputs: [{ input_id: 'in-1', adapter_id: 'console', conversation_id: 'web-admin', display_name: '伙伴', text: '你好呀', occurred_at: '2026-10-28T10:00:00Z', received_at: '2026-10-28T10:00:01Z', stage: 'processed', reason: null, turn_id: 'turn-1' }],
  actions: [{ action_id: 'uncertain', input_id: 'in-1', turn_id: 'turn-1', state: 'completed', created_at: now - 30, finished_at: now - 25, error: null, replies: [{ call_id: 'c-1', channel: 'console', path: 'me.console.output', state: 'confirmed', text: '你好！今天一切顺利。', truncated: false }], calls: [] }],
};
const syntheticUsage = {
  total: { attempts: 2, reported_attempts: 2, input_tokens: 400, output_tokens: 120, total_tokens: 520, cached_input_tokens: 100, cache_write_input_tokens: 0, reasoning_tokens: 0, cache_hit_rate: 0.25 },
  models: [{ model: 'openai/deepseek-chat', attempts: 2, reported_attempts: 2, input_tokens: 400, output_tokens: 120, total_tokens: 520, cached_input_tokens: 100, cache_write_input_tokens: 0, reasoning_tokens: 0, cache_hit_rate: 0.25 }],
};
const proactiveRequests = [];
const vadRequests = [];
const proactiveResults = new Map();
const files = new Map([
  ['/', ['index.html', 'text/html']], ['/assets/panel.js', ['panel.js', 'text/javascript']],
  ['/assets/panel.css', ['panel.css', 'text/css']],
]);
const assets = new Map(await Promise.all([...files].map(async ([route, [name, type]]) => [route, {
  body: await readFile(new URL(`../src/purrcept_engine/app/static/${name}`, import.meta.url)), type,
}])));
const server = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (req.method === 'GET' && url.pathname === '/api/subjects') {
    res.writeHead(404).end();
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/phone/setup') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ available: false, message: '此离线宿主未提供配置文件。' }));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/config') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(syntheticConfig));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/storage/stats') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(syntheticStorageStats));
    return;
  }
  if (storageCleanAllowed && req.method === 'POST' && url.pathname === '/api/storage/clean') {
    assert.equal(req.headers['x-purrcept-token'], 'synthetic-only');
    storageCleanRequests.push(url.pathname);
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({
      report: {
        ran_at: now, deleted_evidence_items: 3, deleted_evidence_slices: 1,
        deleted_debug_traces: 4, deleted_debug_trace_bytes: 16384,
        deleted_media_files: 2, deleted_media_bytes: 131072,
        deleted_history_rows: 12, incremental_vacuum_pages: 4,
        freelist_pages_before: 4, freelist_pages_after: 0,
        db_bytes_after: 1800000, wal_bytes_after: 0, media_disk_bytes_after: 380000,
      },
      stats: { ...syntheticStorageStats, freelist_pages: 0, freelist_bytes: 0 },
    }));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/chat') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(syntheticChat));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/model-usage') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(syntheticUsage));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/notebooks') {
    const items = [...syntheticNotes.entries()].map(([p, text]) => ({
      path: p, category: p.startsWith('journal/') ? 'journal' : 'notes', title: p, description: text.slice(0, 60), size_bytes: text.length, updated_at: now - 60,
    }));
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({
      available: true, instances: [{ instance_id: 'notebook', root_dir: 'notes', exists: true, total_files: items.length, truncated: false, files: items }],
    }));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/notebooks/file') {
    const p = url.searchParams.get('path') ?? '';
    const content = syntheticNotes.get(p);
    if (content === undefined) { res.writeHead(404, { 'Content-Type': 'application/json' }).end(JSON.stringify({ message: '不存在' })); return; }
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ instance: 'notebook', path: p, content, revision: 'note-v1', updated_at: now - 60 }));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/reviews') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ items: example.recent_actions.map((action) => ({ ...action, target_kind: 'action', target_id: action.action_id, label: `${action.calls.length} 项操作` })), next_cursor: null }));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/reviews/recent') {
    const action = example.recent_actions[0];
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({
      ...reviewMaterial, target: { kind: 'action', id: action.action_id, state: action.state },
      stimuli: [], action: { ...action, source: 'await me.computer.status()', output: '', result_json: null },
    }));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/api/reviews/uncertain') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(reviewMaterial));
    return;
  }
  if (req.method === 'GET' && proactiveResults.has(req.url)) {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(proactiveResults.get(req.url)));
    return;
  }
  if (reviewControls && req.method === 'POST' && url.pathname === '/api/controls') {
    let body = '';
    for await (const chunk of req) body += chunk;
    const command = JSON.parse(body);
    assert.equal(command.target, 'action:uncertain');
    assert.equal(command.operation, 'review');
    assert.equal(command.expected_revision, reviewMaterial.revision);
    assert.ok(['good', 'bad'].includes(command.arguments.rating));
    reviewRequests.push(command);
    reviewMaterial.feedback.unshift({ ...command.arguments, request_id: command.request_id, evidence_id: `human-feedback:${command.request_id}`, revision: command.expected_revision, created_at: now });
    const result = { request_id: command.request_id, instance_id: snapshot.instance_id,
      request: { target: command.target, operation: command.operation, expected_revision: command.expected_revision, arguments: command.arguments },
      state: 'finished', admitted_at: now, finished_at: now, action_id: null, command_id: null, error_code: null, error: null };
    proactiveResults.set(`/api/controls/${command.request_id}`, result);
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(result));
    return;
  }
  if (proactiveControls && req.method === 'POST' && url.pathname === '/api/controls') {
    let body = '';
    for await (const chunk of req) body += chunk;
    const command = JSON.parse(body);
    assert.equal(typeof command.arguments.enabled, 'boolean');
    if (command.target === 'subject') {
      assert.equal(command.operation, 'set_proactive_thinking');
      assert.equal(command.expected_revision, snapshot.proactive_thinking.revision);
      proactiveRequests.push(command);
      snapshot.proactive_thinking = { ...snapshot.proactive_thinking, enabled: command.arguments.enabled,
        revision: String(Number(snapshot.proactive_thinking.revision) + 1) };
    } else {
      assert.equal(command.target, 'voice');
      assert.equal(command.operation, 'set_vad_interrupt');
      const voice = snapshot.devices.find((device) => device.instance_id === 'voice');
      assert.equal(command.expected_revision, voice.revision);
      vadRequests.push(command);
      voice.state.vad_interrupt_enabled = command.arguments.enabled;
      voice.revision = String(Number(voice.revision) + 1);
    }
    const result = {
      request_id: command.request_id, instance_id: snapshot.instance_id,
      request: { target: command.target, operation: command.operation, expected_revision: command.expected_revision, arguments: command.arguments },
      state: 'finished', admitted_at: now, action_id: null, command_id: null, finished_at: now,
      error_code: null, error: null, action: null, activity_command: null,
    };
    proactiveResults.set(`/api/controls/${command.request_id}`, result);
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(result));
    return;
  }
  if (req.method !== 'GET') { writes.push(req.url); res.writeHead(405).end(); return; }
  if (url.pathname === '/api/health') {
    res.writeHead(disconnected ? 503 : 200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(disconnected ? {} : snapshot.health));
    return;
  }
  if (url.pathname === '/api/session' || url.pathname === '/api/snapshot') {
    if (url.pathname === '/api/snapshot') await firstSnapshot.promise;
    if (disconnected) { res.writeHead(503, { 'Content-Type': 'application/json' }).end('{}'); return; }
    if (snapshotDelayed && url.pathname === '/api/snapshot') {
      res.writeHead(503, { 'Content-Type': 'application/json' }).end('{}'); return;
    }
    res.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
    res.end(JSON.stringify(url.pathname === '/api/session' ? { token: 'synthetic-only', instance_id: snapshot.instance_id } : snapshot));
    return;
  }
  const asset = assets.get(url.pathname);
  if (!asset) { res.writeHead(404).end(); return; }
  res.writeHead(200, { 'Content-Type': asset.type }); res.end(asset.body);
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const base = `http://127.0.0.1:${server.address().port}`;
let browser;
let page;
// 同一对页可承载多条历史路由。切换后必须只有当前页能接收输入。
const routes = new Map([
  ['home', 0], ['chat', 0], ['reviews', 1], ['memory', 2], ['devices', 3],
  ['timeline', 1], ['activities', 1], ['attention', 1], ['model-usage', 4], ['system', 5],
]);
async function openPage(name) {
  const index = routes.get(name.split('/')[0]);
  await page.goto(`${base}/#/${name}`);
  await page.waitForFunction(([route, index]) => {
    const active = document.querySelectorAll('.spread:not([inert])');
    return location.hash === '#/' + route && active.length === 1 &&
      active[0].dataset.index === String(index) && Math.abs(active[0].getBoundingClientRect().top -
        document.querySelector('.spatial-viewport').getBoundingClientRect().top) < 1;
  }, [name, index]);
  assert.equal(await page.locator('.page-rail a[aria-current="page"]').count(), 1);
}
try {
  browser = await chromium.launch({ channel: 'msedge' });
  page = await browser.newPage({ viewport: { width: 1440, height: 960 }, reducedMotion: 'no-preference' });
  const failures = [];
  page.on('pageerror', (error) => failures.push(error.message));
  await page.route('**/*', (route) => {
    if (!route.request().url().startsWith(base + '/')) { failures.push(`意外外部请求：${route.request().url()}`); return route.abort(); }
    return route.continue();
  });
  page.setDefaultTimeout(8000);
  await page.goto(base);
  await page.locator('.agent-state').filter({ hasText: '正在连接本机服务' }).waitFor();
  firstSnapshot.resolve();
  await page.locator('.agent-state').filter({ hasText: '需要你看一下' }).waitFor();
  assert.equal(await page.locator('.page-rail a').count(), 6);
  // 底色描边只遮住页面内容，前后两层体素仍应分别位于猫脸两侧。
  const layers = await page.locator('.ed-cat-wrap').evaluate((wrap) =>
    ['.ed-cat-cutout', '.ed-cat-fx-back', '.ed-cat-svg:not(.ed-cat-cutout)', '.ed-cat-fx-front']
      .map((selector) => Number(getComputedStyle(wrap.querySelector(selector)).zIndex)));
  assert.ok(layers.every((z, i) => i === 0 || z > layers[i - 1]), '猫头描边、后层特效、猫脸和前层特效的遮挡顺序错误');
  await page.getByRole('button', { name: '切换明暗' }).click();
  await page.locator('body.night').waitFor();
  await page.getByRole('button', { name: '切换明暗' }).click();
  await page.locator('body.night').waitFor({ state: 'detached' });
  await page.evaluate(() => Promise.all(document.getAnimations().filter((a) => a instanceof CSSTransition).map((a) => a.finished.catch(() => {}))));

  await page.emulateMedia({ reducedMotion: 'reduce' });
  for (const width of [1440, 1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 960 });
    for (const route of routes.keys()) {
      await openPage(route);
      await page.evaluate(() => document.fonts.ready);
      const overflow = await page.evaluate(() => {
        const active = document.querySelector('.spread:not([inert])');
        return document.documentElement.scrollWidth > innerWidth || active.scrollWidth > active.clientWidth + 1;
      });
      assert.equal(overflow, false, `${route} 在 ${width}px 横向溢出`);
      if (width === 1440 || width === 390) await page.screenshot({ path: `${output}/${route}-${width}.png` });
    }
  }
  await page.getByRole('button', { name: '快速跳转' }).click();
  await page.getByRole('dialog').waitFor();
  await page.keyboard.press('Escape');
  await page.getByRole('dialog').waitFor({ state: 'hidden' });

  await page.setViewportSize({ width: 1440, height: 960 });
  await openPage('chat');
  await page.locator('a[href="#/reviews/uncertain"]').first().click();
  await page.waitForFunction(() => location.hash === '#/reviews/uncertain');
  await page.getByText('我正在忙，稍后再聊。', { exact: true }).waitFor();
  await page.getByRole('button', { name: /^异常/ }).click();
  assert.equal(await page.locator('.trace-item').count(), 1);

  await openPage('memory');
  await page.locator('.mem-item-path').filter({ hasText: 'journal/today.md' }).click();
  await page.locator('.mem-md-body table').waitFor();
  await page.getByRole('button', { name: '移动', exact: true }).waitFor();
  await page.getByRole('button', { name: '删除', exact: true }).waitFor();

  await openPage('devices/voice');
  await page.getByRole('combobox', { name: '麦克风' }).waitFor();
  await openPage('devices/qq');
  const reconnect = page.getByRole('button', { name: '重新连接 QQ' });
  await reconnect.waitFor();
  assert.equal(await reconnect.isEnabled(), true);
  snapshotDelayed = true;
  await page.locator('.ed-alert').filter({ hasText: '状态更新延迟' }).waitFor();
  assert.equal(await reconnect.isDisabled(), true);
  snapshotDelayed = false;
  await page.locator('.ed-alert').waitFor({ state: 'hidden' });
  disconnected = true;
  await page.locator('.ed-alert').filter({ hasText: '与本机服务连接中断' }).waitFor();
  assert.equal(await reconnect.isDisabled(), true);
  disconnected = false;
  await page.locator('.ed-alert').waitFor({ state: 'hidden' });

  snapshot = structuredClone(example);
  snapshot.recent_actions[1].state = 'running';
  snapshot.recent_actions[1].calls = [call('running', 'me.qq.send', 'started')];
  await openPage('home');
  await page.locator('.agent-state').filter({ hasText: '正在使用QQ' }).waitFor();
  await page.locator('a.status-ribbon').click();
  await page.waitForFunction(() => location.hash === '#/reviews');

  snapshot = { ...host(), activities: [] };
  await openPage('home');
  await page.locator('.agent-state').filter({ hasText: '安静待命中' }).waitFor();
  assert.deepEqual(writes, [], '只读浏览不应提交业务控制');

  proactiveControls = true;
  storageCleanAllowed = true;
  await openPage('system');
  await page.locator('#ed-attention').waitFor();
  assert.deepEqual(await page.locator('#ed-attention option').allTextContents(), ['不单独启用', 'fast']);
  assert.deepEqual(await page.locator('#ed-foreground option').allTextContents(), ['main']);
  await page.getByRole('button', { name: '编辑消息与轮次' }).click();
  assert.equal(await page.getByLabel('合批等待（秒）').inputValue(), '10');
  assert.equal(await page.getByLabel('每轮最多模型请求数').inputValue(), '24');
  await page.screenshot({ path: output + '/schedule-1440.png' });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: output + '/schedule-390.png' });
  await page.getByRole('button', { name: '取消', exact: true }).click();
  await page.setViewportSize({ width: 1440, height: 960 });
  for (const [name, input, value] of [['main', '#ed-m-output', '4096'], ['fast', '#ed-m-input', '12000']]) {
    await page.locator('.set-row').filter({ has: page.getByText(name, { exact: true }) })
      .getByRole('button', { name: '编辑', exact: true }).click();
    assert.equal(await page.locator(input).inputValue(), value);
    assert.equal(await page.locator('#ed-m-ctx').count(), name === 'main' ? 1 : 0);
    await page.getByRole('button', { name: '取消', exact: true }).click();
  }
  const proactive = page.getByRole('switch', { name: '主动思考' });
  await proactive.click();
  await page.locator('[aria-label="主动思考"][aria-checked="true"]').waitFor();
  assert.equal(proactiveRequests.length, 1);
  await page.getByRole('button', { name: '存储与高级', exact: true }).click();
  page.once('dialog', (dialog) => dialog.accept());
  await page.getByRole('button', { name: '清理过期数据', exact: true }).click();
  await page.getByText(/已清理 2 项过期媒体/).waitFor();
  assert.equal(storageCleanRequests.length, 1);

  snapshot = structuredClone(example);
  reviewControls = true;
  await openPage('reviews/uncertain');
  await page.getByRole('button', { name: '再改改' }).click();
  await page.getByLabel('评价建议').fill('对方已经说明正在忙，等待回应后再继续。');
  await page.getByRole('button', { name: '提交', exact: true }).click();
  await page.getByText('评价已保存。', { exact: true }).waitFor();
  assert.equal(reviewRequests.length, 1);
  assert.equal(reviewRequests[0].arguments.rating, 'bad');
  assert.deepEqual(failures, [], '浏览器不应报错或访问外网');
  console.log(`通过：六个工作区、十条路由、五种宽度、行为审查、手账、断线保护和模型设置。截图：${output}`);
} catch (error) {
  if (page) {
    await page.screenshot({ path: `${output}/failure.png`, fullPage: true });
    console.error(await page.locator('body').innerText());
  }
  throw error;
} finally {
  firstSnapshot.resolve();
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
