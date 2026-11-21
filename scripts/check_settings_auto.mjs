// Focused browser acceptance for Phase 19 settings reload and Auto switch.
// Usage: node scripts/check_settings_auto.mjs <chromium.exe> [origin] [output-dir]
import { spawn } from 'node:child_process';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import { once } from 'node:events';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import assert from 'node:assert/strict';

const browser = process.argv[2];
if (!browser) throw new Error('Pass an installed Chromium executable path.');
const origin = process.argv[3] || 'http://127.0.0.1:18768';
const output = resolve(process.argv[4] || join(tmpdir(), 'svior-settings-browser'));
const profile = await mkdtemp(join(tmpdir(), 'svior-settings-profile-'));
await mkdir(output, { recursive: true });
const port = 19500 + Math.floor(Math.random() * 500);
const child = spawn(browser, ['--headless=new', '--disable-gpu', '--no-first-run',
  '--no-default-browser-check', `--user-data-dir=${profile}`, '--remote-debugging-address=127.0.0.1',
  `--remote-debugging-port=${port}`, 'about:blank'], { stdio: 'ignore' });
let socket;
const pending = new Map();
const errors = [];
let seq = 0;
const delay = ms => new Promise(r => setTimeout(r, ms));
async function until(fn, description, timeout = 15000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const value = await fn();
    if (value) return value;
    await delay(100);
  }
  throw new Error(`Timed out: ${description}`);
}
function cdp(method, params = {}) {
  const id = ++seq;
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => { pending.delete(id); reject(new Error(`CDP timeout ${method}`)); }, 15000);
    pending.set(id, { resolve: v => { clearTimeout(timeout); resolve(v); }, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const value = await cdp('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (value.exceptionDetails) throw new Error(value.exceptionDetails.exception?.description || value.exceptionDetails.text);
  return value.result.value;
}
async function click(label) {
  const point = await evaluate(`(() => {
    const e=[...document.querySelectorAll('button')].find(e => (e.textContent.trim()===${JSON.stringify(label)} || e.dataset.page && e.textContent.includes(${JSON.stringify(label)})) && e.getBoundingClientRect().width>0 && !e.disabled);
    if (!e) return null;
    e.scrollIntoView({block:'center', behavior:'instant'});
    const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
    return e.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
  })()`);
  assert(point, `Button is not reachable: ${label}`);
  await cdp('Input.dispatchMouseEvent', { type:'mousePressed', button:'left', clickCount:1, ...point });
  await cdp('Input.dispatchMouseEvent', { type:'mouseReleased', button:'left', clickCount:1, ...point });
}
async function screenshot(name) {
  const image = await cdp('Page.captureScreenshot', { format: 'png' });
  await writeFile(join(output, name + '.png'), Buffer.from(image.data, 'base64'));
}
try {
  const pages = await until(async () => {
    try { return await (await fetch(`http://127.0.0.1:${port}/json/list`)).json(); } catch { return null; }
  }, 'browser debugging endpoint');
  const target = pages.find(p => p.type === 'page' && p.url === 'about:blank') || pages.find(p => p.type === 'page' && !p.url.startsWith('chrome:'));
  assert(target, 'Browser page target missing');
  socket = new WebSocket(target.webSocketDebuggerUrl);
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const item = pending.get(message.id);
      if (item) { pending.delete(message.id); message.error ? item.reject(new Error(message.error.message)) : item.resolve(message.result); }
    }
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.exception?.description || message.params.exceptionDetails.text);
  });
  await new Promise((resolve, reject) => { socket.addEventListener('open', resolve); socket.addEventListener('error', reject); });
  await cdp('Page.enable');
  await cdp('Runtime.enable');
  await cdp('Emulation.setDeviceMetricsOverride', { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
  await cdp('Page.navigate', { url: origin });
  await until(() => evaluate(`document.readyState==='complete' && !!document.querySelector('textarea')`), 'workspace load');
  await click('设置');
  await until(() => evaluate(`!!document.querySelector('#page-settings input') && !document.querySelector('#page-settings').innerText.includes('正在读取配置')`), 'settings load');
  const config = async () => (await fetch(origin + '/api/config')).json();
  const model = `phase19-browser-${Date.now()}`;
  await evaluate(`(() => { const field = document.querySelector('#settings-model'); field.focus(); field.select(); })()`);
  await cdp('Input.insertText', { text: model });
  await click('保存设置');
  await until(async () => (await config()).llm.model === model, 'settings persisted');
  await until(() => evaluate(`document.querySelector('#notice')?.textContent.includes('后续操作立即使用新设置')`), 'effective settings confirmation');
  const beforeReload = await evaluate('performance.timeOrigin');
  await cdp('Page.reload');
  await until(() => evaluate(`performance.timeOrigin !== ${beforeReload} && document.querySelector('#settings-model')?.value === ${JSON.stringify(model)}`), 'saved model after reload');
  await screenshot('settings-after-reload');
  await click('工具与权限');
  const hasButton = (text) => evaluate(`[...document.querySelectorAll('#page-governance button')].some(b => b.textContent === ${JSON.stringify(text)})`);
  await until(() => hasButton('开启 Auto'), 'Auto defaults off');
  assert.equal((await config()).governance.auto_mode, false);
  await click('开启 Auto');
  await until(() => hasButton('关闭 Auto'), 'Auto enabled');
  assert.equal((await config()).governance.auto_mode, true);
  await screenshot('auto-enabled');
  await click('关闭 Auto');
  await until(() => hasButton('开启 Auto'), 'Auto disabled');
  assert.equal((await config()).governance.auto_mode, false);
  assert.deepEqual(errors, [], 'Uncaught browser errors');
  console.log(JSON.stringify({ model, verified: ['save and reload', 'Auto on and off'], errors, output }));
} finally {
  socket?.close();
  if (child.exitCode === null && child.signalCode === null) {
    const exited = once(child, 'exit');
    child.kill();
    await exited;
  }
  await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
}
