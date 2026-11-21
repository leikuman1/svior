// Browser acceptance using an installed Chromium and its debugging protocol.
// No downloads, extensions, daily browser profile or real model accounts.
// Usage: node scripts/check_workspace.mjs <chromium.exe> [http://127.0.0.1:18768] [output-dir]
import { spawn } from 'node:child_process';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import assert from 'node:assert/strict';

const browser = process.argv[2];
if (!browser) throw new Error('Pass an installed Chromium executable path.');
const origin = process.argv[3] || 'http://127.0.0.1:18768';
const output = resolve(process.argv[4] || join(tmpdir(), 'svior-workspace-browser'));
const profile = await mkdtemp(join(tmpdir(), 'svior-browser-profile-'));
await mkdir(output, { recursive: true });
const port = 19000 + Math.floor(Math.random() * 1000);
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
  if (value.exceptionDetails) throw new Error(value.exceptionDetails.text + ': ' + value.exceptionDetails.exception?.description);
  return value.result.value;
}
async function click(label) {
  const point = await evaluate(`(() => { const e=[...document.querySelectorAll('button,summary')].find(e => (e.textContent.trim()===${JSON.stringify(label)} || e.getAttribute('aria-label')===${JSON.stringify(label)} || e.id==='new-session' && ${JSON.stringify(label)}==='新对话' || e.id==='all-tasks' && ${JSON.stringify(label)}==='全部任务与审批' || e.dataset.page && e.textContent.includes(${JSON.stringify(label)})) && e.getBoundingClientRect().width>0); if(!e) return null; e.scrollIntoView({block:'nearest'}); const r=e.getBoundingClientRect(); return {x:r.x+r.width/2,y:r.y+r.height/2}; })()`);
  assert(point, `Button not found: ${label}`);
  await cdp('Input.dispatchMouseEvent', { type: 'mousePressed', button: 'left', clickCount: 1, ...point });
  await cdp('Input.dispatchMouseEvent', { type: 'mouseReleased', button: 'left', clickCount: 1, ...point });
}
async function fill(selector, value) {
  assert(await evaluate(`(() => {const e=document.querySelector(${JSON.stringify(selector)}); if(!e) return false; e.focus(); e.value=''; e.dispatchEvent(new Event('input',{bubbles:true})); return true;})()`), `Input not found ${selector}`);
  await cdp('Input.insertText', { text: value });
}
async function screenshot(name) {
  const image = await cdp('Page.captureScreenshot', { format: 'png' });
  await writeFile(join(output, name + '.png'), Buffer.from(image.data, 'base64'));
}
async function request(path, body, method = body ? 'POST' : 'GET') {
  const response = await fetch(origin + path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
  assert(response.ok, `${path}: ${response.status} ${await response.clone().text()}`);
  return response.json();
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
  try { await until(() => evaluate(`document.readyState==='complete' && !!document.querySelector('textarea')`), 'workspace initial load'); }
  catch (e) { await screenshot('initial-failure'); console.log(await evaluate(`JSON.stringify({url:location.href,text:document.body.innerText})`)); throw e; }
  await screenshot('desktop-initial');
  console.log(JSON.stringify({ phase: 'initial', title: await evaluate('document.title'), text: await evaluate('document.body.innerText.slice(0,2200)'), textareas: await evaluate(`[...document.querySelectorAll('textarea')].map(e=>({id:e.id,placeholder:e.placeholder}))`) }));
  const checks = [];
  const hash = () => evaluate('location.hash');
  const visibleText = () => evaluate(`document.querySelector('#transcript-scroll').innerText`);
  const initialHash = await hash();
  await click('新对话');
  await until(async () => (await hash()) !== initialHash && (await hash()).includes('/session/') && !(await hash()).endsWith('/legacy'), 'new session A');
  const aHash = await hash(), aId = decodeURIComponent(aHash.split('/').pop());
  await until(() => evaluate(`document.querySelector('#workspace-title').textContent==='新对话' && document.querySelector('#chat-input').value===''`), 'composer available');
  await fill('#chat-input', 'A慢回复：验证切换');
  await click('发送 ↑');
  await until(() => evaluate(`document.querySelector('#chat-input').value===''`), 'A accepted');
  await fill('#chat-input', 'A保留草稿');
  await click('新对话');
  await until(async () => (await hash()) !== aHash && await evaluate(`document.querySelector('#workspace-title').textContent==='新对话' && document.querySelector('#chat-input').value===''`), 'new session B');
  const bHash = await hash(), bId = decodeURIComponent(bHash.split('/').pop());
  await fill('#chat-input', 'B独立消息');
  await click('发送 ↑');
  await until(async () => (await visibleText()).includes('收到：B独立消息'), 'B final reply');
  assert(!(await visibleText()).includes('收到：A慢回复'), 'A reply leaked into B');
  await cdp('Page.navigate', { url: origin + aHash });
  await until(() => evaluate(`document.querySelector('#chat-input')?.value==='A保留草稿'`), 'A saved draft after reload');
  await until(async () => (await visibleText()).includes('收到：A慢回复'), 'A retained reply');
  checks.push('new sessions, independent replies, late-response isolation, draft reload');
  await click('重命名当前会话'); await fill('#rename-input', '浏览器验收 A'); await click('保存名称');
  await until(() => evaluate(`document.querySelector('#workspace-title').textContent==='浏览器验收 A'`), 'rename persisted');
  assert(await evaluate(`!!document.querySelector('.assistant-message h2') && !!document.querySelector('.code-block code')`), 'Markdown/code rendering');
  checks.push('rename and Markdown/code rendering');
  await fill('#chat-input', '请模拟失败'); await click('发送 ↑');
  const errorSelector = '.timeline .request-error';
  await until(() => evaluate(`document.querySelector(${JSON.stringify(errorSelector)})?.innerText.includes('模拟请求失败')`), 'failure appears in transcript');
  await fill('#chat-input', '恢复后再问'); await click('发送 ↑');
  await until(async () => (await visibleText()).includes('收到：恢复后再问'), 'next request succeeds');
  async function checkFailurePlacement() {
    assert(await evaluate(`(() => {
      const transcript = document.querySelector('#transcript-scroll');
      const failure = transcript.querySelector(${JSON.stringify(errorSelector)});
      const previous = failure?.previousElementSibling;
      const next = failure?.nextElementSibling;
      return previous?.querySelector('.user-content')?.textContent === '请模拟失败'
        && next?.querySelector('.user-content')?.textContent === '恢复后再问'
        && transcript.querySelectorAll('.request-error').length === 1
        && !transcript.querySelector('.request-status .request-error')
        && transcript.innerText.split('模拟请求失败').length === 2;
    })()`), 'failure must only appear at the failed turn');
  }
  await checkFailurePlacement();
  await cdp('Page.reload');
  await until(async () => (await visibleText())?.includes('收到：恢复后再问'), 'failed and successful turns restored');
  await checkFailurePlacement();
  await screenshot('desktop-failed-turn');
  checks.push('failed request stays at its own turn after a successful reply and reload');
  await fill('#chat-input', '请模拟审批'); await click('发送 ↑');
  await until(() => evaluate(`!!document.querySelector('.session-approvals .approval-card')`), 'inline approval');
  await click('查看完整请求');
  assert((await visibleText()).includes('echo workspace-acceptance'), 'full approval content missing');
  await click('允许执行');
  await until(async () => (await visibleText()).includes('审批已允许，模拟操作完成'), 'approval completion');
  checks.push('approval detail and allow while chat waits');
  await click('↗ 后台任务'); await fill('#chat-input', '浏览器后台任务');
  await fill('#task-title', '验收后台任务'); await fill('#task-acceptance', '返回明确结果');
  await click('创建任务 ↗');
  await until(() => evaluate(`!!document.querySelector('.task-card')`), 'inline task card');
  await click('计划、执行记录与验收证据');
  await until(() => evaluate(`document.querySelector('.task-detail').innerText.includes('规划')`), 'task durable details');
  await screenshot('desktop-conversation');
  checks.push('task mode, inline task and durable stage details');
  await click('全部任务与审批');
  await until(() => evaluate(`!document.querySelector('#global-work').hidden && !!document.querySelector('#global-task-list .task-card')`), 'global task discovery');
  await click('设置');
  await until(() => evaluate(`!document.querySelector('#pages').hidden && document.querySelector('#pages').innerText.includes('主模型')`), 'secondary settings preserved');
  checks.push('global task access and secondary settings');
  await cdp('Page.navigate', { url: origin + bHash });
  await until(async () => (await visibleText()).includes('B独立消息'), 'B reload');
  await cdp('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  await until(() => evaluate(`innerWidth===390 && !document.querySelector('#main-shell').inert`), 'mobile viewport applied');
  await delay(250);
  await screenshot('mobile-conversation');
  assert(await evaluate('document.documentElement.scrollWidth<=innerWidth'), 'mobile page horizontal overflow');
  await click('切换会话侧栏');
  await until(() => evaluate(`document.body.classList.contains('drawer-open')`), 'mobile drawer');
  assert(await evaluate(`document.querySelector('#main-shell').inert`), 'mobile focus boundary missing');
  await screenshot('mobile-drawer');
  await cdp('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await cdp('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  assert(await evaluate(`!document.body.classList.contains('drawer-open') && document.activeElement.id==='drawer-toggle'`), 'Escape focus restoration');
  checks.push('390px layout, drawer, Escape and focus restoration');
  await cdp('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-color-scheme', value: 'dark' }, { name: 'prefers-reduced-motion', value: 'reduce' }] });
  await screenshot('mobile-dark-reduced-motion');
  await delay(250);
  await screenshot('mobile-dark-reduced-motion');
  checks.push('dark and reduced-motion rendering');
  await cdp('Emulation.setDeviceMetricsOverride', { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('innerWidth===1440'), 'desktop restored');
  const countBefore = (await request(`/api/sessions/${bId}/messages`)).items.length;
  await fill('#chat-input', '中文组合输入');
  await evaluate(`document.querySelector('#chat-input').dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
  await cdp('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
  await cdp('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
  assert.equal((await request(`/api/sessions/${bId}/messages`)).items.length, countBefore, 'IME Enter submitted unexpectedly');
  await evaluate(`document.querySelector('#chat-input').dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
  await cdp('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 8 });
  await cdp('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 8 });
  assert.equal((await request(`/api/sessions/${bId}/messages`)).items.length, countBefore, 'Shift Enter submitted unexpectedly');
  await fill('#chat-input', '草稿焦点保持');
  const focusBefore = await evaluate(`({id:document.activeElement.id,start:document.querySelector('#chat-input').selectionStart})`);
  await delay(2300);
  assert.deepEqual(await evaluate(`({id:document.activeElement.id,start:document.querySelector('#chat-input').selectionStart})`), focusBefore, 'polling changed editor focus/selection');
  const xss = '<img src=x onerror="window.__xss=1"> [bad](javascript:window.__xss=2)';
  await fill('#chat-input', xss); await click('发送 ↑');
  await until(async () => (await visibleText()).includes('收到：<img'), 'untrusted reply rendered');
  assert(await evaluate(`!window.__xss && !document.querySelector('.markdown img') && ![...document.querySelectorAll('.markdown a')].some(a=>a.href.startsWith('javascript:'))`), 'unsafe Markdown execution');
  checks.push('IME/Shift Enter suppression, polling focus/selection, unsafe Markdown literal rendering');
  const perf = await evaluate(`({longTasks:[],frames:[]})`);
  await evaluate(`window.__perf={longTasks:[],frames:[]}; window.__observer=new PerformanceObserver(l=>window.__perf.longTasks.push(...l.getEntries().map(e=>e.duration))); window.__observer.observe({type:'longtask',buffered:false});`);
  const longText = '长消息滚动验证 '.repeat(600);
  for (let i=0;i<6;i++) {
    const accepted=await request('/api/chat',{session_id:bId,text:longText+' '+i,client_request_id:'browser-long-'+Date.now()+'-'+i});
    await until(async()=>!(await request(`/api/sessions/${bId}/requests`)).items.some(r=>['queued','running','waiting_approval'].includes(r.state)), 'long reply persisted');
  }
  await until(() => evaluate(`document.querySelector('#transcript-scroll').scrollHeight>6000`), 'long transcript loaded');
  await evaluate(`document.querySelector('#transcript-scroll').scrollTop=0`);
  const top = await evaluate(`document.querySelector('#transcript-scroll').scrollTop`);
  await request('/api/chat',{session_id:bId,text:'阅读旧内容时收到新消息',client_request_id:'browser-scroll-'+Date.now()});
  await until(async()=>(await request(`/api/sessions/${bId}/requests`)).items[0].state==='completed','background message completion');
  await until(() => evaluate(`!document.querySelector('#jump-latest').hidden`),'new message indicator');
  assert.equal(await evaluate(`document.querySelector('#transcript-scroll').scrollTop`),top,'reading scroll jumped');
  await click('↓ 有新消息，回到底部');
  assert(await evaluate(`(()=>{const e=document.querySelector('#transcript-scroll');return e.scrollHeight-e.clientHeight-e.scrollTop<100})()`),'jump latest failed');
  const metrics = await evaluate(`new Promise(resolve=>{const e=document.querySelector('#transcript-scroll');let last=performance.now(),n=0;function frame(t){window.__perf.frames.push(t-last);last=t;e.scrollTop=Math.max(0,e.scrollTop-25);if(++n<90)requestAnimationFrame(frame);else{window.__observer.disconnect();resolve(window.__perf)}}requestAnimationFrame(frame)})`);
  checks.push('long transcript, reading anchor and new-message jump, 90-frame scroll sample');
  await writeFile(join(output, 'results.json'), JSON.stringify({ checks, errors, metrics, sessions: [aId, bId], browser: await cdp('Browser.getVersion') }, null, 2));
  console.log(JSON.stringify({ checks, errors, output }));
  assert.equal(errors.length, 0, errors.join('\n'));
  console.log(`Browser acceptance passed; evidence: ${output}`);
} catch (e) {
  if (socket?.readyState === WebSocket.OPEN) {
    await screenshot('interaction-failure').catch(() => {});
    console.log(await evaluate(`JSON.stringify({url:location.href,text:document.body.innerText,input:document.querySelector('#chat-input')?.value,storage:{...localStorage}})`));
  }
  throw e;
} finally {
  socket?.close();
  child.kill();
  await Promise.race([new Promise(r => child.once('exit', r)), delay(3000)]);
  await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => {});
}
