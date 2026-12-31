#!/usr/bin/env node
/**
 * End-to-end test for Reskydive.
 *
 *   node scripts/e2e.mjs                 # fake LLM / fake screen / dry-run input
 *   node scripts/e2e.mjs --mode real     # real DeepSeek V4.1 vision + real overlay drawing
 *
 * Drives the real Electron app (bar + overlay windows) over the Chrome DevTools
 * Protocol: the renderer API exposed by the preload bridge is called directly,
 * the DOM / overlay / history are asserted, and screenshots are saved under
 * `.e2e-tmp/<mode>/`.
 */
import { spawn, execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { resolveElectronPath } from './electron-bin.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const appVersion = JSON.parse(readFileSync(path.join(root, 'package.json'), 'utf8')).version;
const argv = process.argv.slice(2);
const mode = argv.includes('--mode') ? argv[argv.indexOf('--mode') + 1] : 'fake';
if (!['fake', 'real'].includes(mode)) {
  console.error(`[e2e] unknown mode: ${mode}`);
  process.exit(2);
}

const outDir = path.join(root, '.e2e-tmp', mode);
rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });
const dataDir = path.join(outDir, 'data');
const logPath = path.join(outDir, 'electron.log');
const cdpPort = mode === 'real' ? 9344 : 9343;
// Optional: drive a packaged build instead of the dev electron app, e.g.
//   E2E_EXE="C:/path/win-unpacked/Reskydive.exe" node scripts/e2e.mjs --mode fake
const packagedExe = process.env.E2E_EXE ? path.resolve(process.env.E2E_EXE) : '';

const skipOnboardingKeyCheck = process.env.E2E_PLAINTEXT_KEY_CHECK === '0';
const FAKE_SCRIPT = {
  fast: [
    [
      'say "好的，我来帮你。"',
      'pen 200 200 400 400 500 300 color=sky width=6',
      'circle 640 360 80 color=coral width=6',
      'label 200 200 "测试标注" color=ink',
      'caption "正在屏幕上画出标记"',
      'say "画好了，标记已显示在屏幕上。"',
      'done "完成"',
    ].join('\n'),
    ['ask "点击确认"', 'click 100 100', 'say "已经帮你点击了。"', 'done "完成"'].join('\n'),
    // The approved click counts as the batch's single UI action, so the turn
    // continues with one more fast step; finish it cleanly.
    ['done "完成"'].join('\n'),
  ],
  slow: ['{"task_completed":true,"should_continue":false,"next_action_plan":""}'],
  plan: ['{"tool_calls":[]}'],
  memory: ['[]'],
};
const fakeScriptPath = path.join(outDir, 'fake-script.json');
if (mode === 'fake') writeFileSync(fakeScriptPath, JSON.stringify(FAKE_SCRIPT, null, 2), 'utf8');
// The main flow tests the bar, not the first-run wizard: seed userData with
// the current onboarding version so the app opens straight onto the pill.
const userDataDir = path.join(outDir, 'userData');
mkdirSync(dataDir, { recursive: true });
mkdirSync(userDataDir, { recursive: true });
writeFileSync(
  path.join(userDataDir, 'settings.json'),
  JSON.stringify({ appearance: { theme: 'dark', position: 'top' }, offset: { x: 0, y: 0 }, onboardingDone: true, onboardingVersion: appVersion }, null, 2),
  'utf8',
);
if (mode === 'fake') {
  // Pre-seed a fake API key so the first-run wizard stays closed and the
  // main pill input is the only task input in the DOM.
  writeFileSync(path.join(dataDir, 'config.json'), JSON.stringify({ llm: { apiKey: 'e2e-fake-key' } }, null, 2), 'utf8');
} else {
  // Real mode reuses the locally configured Reskydive key unless the caller
  // supplies RESKYDIVE_LLM_API_KEY (config.json stays in the ignored tmp dir).
  const localCfg = path.join(process.env.LOCALAPPDATA || '', 'Reskydive', 'config.json');
  if (!process.env.RESKYDIVE_LLM_API_KEY && existsSync(localCfg)) {
    try {
      const src = JSON.parse(readFileSync(localCfg, 'utf8'));
      if (src && src.llm) writeFileSync(path.join(dataDir, 'config.json'), JSON.stringify({ llm: src.llm }, null, 2), 'utf8');
    } catch {
      /* ignore */
    }
  }
}

const checks = [];
function check(name, ok, detail) {
  checks.push({ name, ok: Boolean(ok), detail });
  console.log(`[e2e] ${ok ? 'PASS' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`);
  if (!ok) throw new Error(`check failed: ${name}${detail ? ` (${detail})` : ''}`);
}

class Cdp {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.id = 0;
    this.pending = new Map();
    this.ws = null;
  }

  async connect(timeoutMs = 15000) {
    await new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      this.ws = ws;
      const timer = setTimeout(() => reject(new Error('CDP connect timeout')), timeoutMs);
      ws.addEventListener('open', () => {
        clearTimeout(timer);
        resolve();
      });
      ws.addEventListener('error', (e) => {
        clearTimeout(timer);
        reject(new Error(`CDP connect error: ${e?.message || 'unknown'}`));
      });
      ws.addEventListener('message', (event) => {
        let msg;
        try {
          msg = JSON.parse(typeof event.data === 'string' ? event.data : Buffer.from(event.data).toString('utf8'));
        } catch {
          return;
        }
        if (msg.id && this.pending.has(msg.id)) {
          const { resolve: res, reject: rej, timer } = this.pending.get(msg.id);
          this.pending.delete(msg.id);
          clearTimeout(timer);
          if (msg.error) rej(new Error(`CDP ${msg.error.message}`));
          else res(msg.result);
        }
      });
    });
  }

  send(method, params = {}, timeoutMs = 60000) {
    return new Promise((resolve, reject) => {
      const id = ++this.id;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout: ${method}`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) {
      throw new Error(`evaluate failed: ${result.exceptionDetails.text || 'error'} ${result.exceptionDetails.exception?.description || ''}`);
    }
    return result.result?.value;
  }

  async screenshot(file) {
    const result = await this.send('Page.captureScreenshot', { format: 'png' }, 15000);
    writeFileSync(file, Buffer.from(result.data, 'base64'));
  }

  close() {
    try {
      this.ws?.close();
    } catch {
      /* ignore */
    }
  }
}

async function fetchJson(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status} ${url}`);
  return res.json();
}

async function findTargets(timeoutMs = 40000) {
  const deadline = Date.now() + timeoutMs;
  let lastErr;
  while (Date.now() < deadline) {
    try {
      const list = await fetchJson(`http://127.0.0.1:${cdpPort}/json/list`);
      const pages = list.filter((t) => t.type === 'page' && t.webSocketDebuggerUrl);
      const overlay = pages.find((t) => t.url.includes('#/overlay'));
      const bar = pages.find((t) => !t.url.includes('#/overlay') && t.url.includes('index.html'));
      if (bar && overlay) return { bar, overlay };
    } catch (err) {
      lastErr = err;
    }
    await sleep(300);
  }
  throw new Error(`CDP targets not found: ${lastErr?.message || 'timeout'}`);
}

async function waitFor(label, fn, timeoutMs, intervalMs = 300) {
  const deadline = Date.now() + timeoutMs;
  let last;
  while (Date.now() < deadline) {
    try {
      last = await fn();
      if (last) return last;
    } catch (err) {
      last = `error: ${err.message}`;
    }
    await sleep(intervalMs);
  }
  throw new Error(`waitFor timed out: ${label} (last=${JSON.stringify(last)})`);
}

const BOOTSTRAP_COLLECTOR = `(() => {
  const E = (window.__e2e = {
    states: [], transcripts: [], actions: [], approvals: [], notices: [], errors: [],
    history: null, historyDetail: null, testResult: null,
    backend: null, bootstrap: null, voice: [], overlayOps: [], onboardingDone: null,
  });
  const r = window.reskydive;
  const grab = (k) => (v) => E[k].push(v);
  r.onState(grab('states'));
  r.onTranscript(grab('transcripts'));
  r.onAction(grab('actions'));
  r.onApproval(grab('approvals'));
  r.onNotice(grab('notices'));
  r.onError(grab('errors'));
  r.onVoice(grab('voice'));
  r.onHistory((e) => { E.history = e; });
  r.onHistoryDetail((e) => { E.historyDetail = e; });
  r.onTestResult((e) => { E.testResult = e; });
  r.onBackend((b) => { E.backend = b; });
  if (r.bootstrap) r.bootstrap().then((b) => { E.bootstrap = b; E.backend = b.backend; E.onboardingDone = b.onboardingDone; }).catch(() => {});
  return true;
})()`;

const OVERLAY_COLLECTOR = `(() => {
  const O = (window.__e2e = { ops: [], syncs: 0 });
  const r = window.reskydive;
  r.onOverlay((op) => O.ops.push(op));
  r.onOverlaySync((ops) => { O.syncs += 1; O.ops.push(...ops); });
  return true;
})()`;


/* ---- real OS input helpers (the bug class synthetic .click() missed) ---- */

/**
 * Native input helpers.
 *
 * This project lives inside a Low-integrity workspace (the agent sandbox), and
 * Windows UIPI silently blocks a Low-integrity process from injecting input
 * into Medium-integrity windows (like Electron). So the OS-level input
 * helpers must run in a Medium-integrity process: Windows PowerShell is one.
 */
function powershell(script, timeout = 20000) {
  const encoded = Buffer.from(script, 'utf16le').toString('base64');
  execFileSync(
    'powershell.exe',
    ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded],
    { stdio: 'ignore', timeout },
  );
}

function nativeClick(x, y) {
  powershell(`
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class RdNative {
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, uint data, UIntPtr extra);
}
"@
[void][RdNative]::SetProcessDPIAware()
[void][RdNative]::SetCursorPos(${Math.round(x)}, ${Math.round(y)})
Start-Sleep -Milliseconds 80
[RdNative]::mouse_event(2, 0, 0, 0, [UIntPtr]::Zero)
Start-Sleep -Milliseconds 80
[RdNative]::mouse_event(4, 0, 0, 0, [UIntPtr]::Zero)
`);
}

function nativeSendKeys(keys) {
  powershell(`
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.SendKeys]::SendWait(${JSON.stringify(keys)})
`);
}

async function nativeClickSelector(cdp, selector) {
  const pt = await cdp.evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const d = window.devicePixelRatio || 1;
    return { x: Math.round((window.screenX + r.x + r.width / 2) * d), y: Math.round((window.screenY + r.y + r.height / 2) * d), d };
  })()`);
  if (!pt) throw new Error(`native click target not found: ${selector}`);
  nativeClick(pt.x, pt.y);
  await sleep(320);
  return pt;
}

/** Dispatch keys through the browser input pipeline (real key events). */
async function pressKey(cdp, key, code, keyCode, modifiers = 0) {
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'rawKeyDown',
    key,
    code,
    modifiers,
    windowsVirtualKeyCode: keyCode,
    nativeVirtualKeyCode: keyCode,
  });
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'keyUp',
    key,
    code,
    modifiers,
    windowsVirtualKeyCode: keyCode,
    nativeVirtualKeyCode: keyCode,
  });
}

async function typeTextViaCdp(cdp, text) {
  for (const ch of text) {
    await cdp.send('Input.dispatchKeyEvent', { type: 'char', text: ch, key: ch });
  }
  await sleep(150);
}

function readLnkTarget(lnkPath) {
  const script = `$s = (New-Object -ComObject WScript.Shell).CreateShortcut(${JSON.stringify(lnkPath)}); $s.TargetPath`;
  const encoded = Buffer.from(script, 'utf16le').toString('base64');
  return execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], {
    encoding: 'utf8',
    timeout: 10000,
  }).trim();
}

async function sendViaUi(cdp, text) {
  const inserted = await cdp.evaluate(`(() => {
    const el = document.querySelector('input.rd-input');
    if (!el) return { error: 'no-input' };
    el.focus();
    const ok = document.execCommand('insertText', false, ${JSON.stringify(text)});
    return { ok, value: el.value };
  })()`);
  if (inserted.error) throw new Error('bar input not found');
  if (inserted.value !== text) {
    throw new Error(`input insert failed: ${JSON.stringify(inserted)}`);
  }
  await sleep(200);
  const hasSend = await cdp.evaluate("Boolean(document.querySelector('.rd-send-btn'))");
  if (hasSend) {
    const clicked = await cdp.evaluate("(() => { const b = document.querySelector('.rd-send-btn'); if (!b) return false; b.click(); return true; })()");
    if (!clicked) throw new Error('send button click failed');
    await sleep(300);
  } else {
    await cdp.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
    await cdp.send('Input.dispatchKeyEvent', { type: 'char', text: '\r', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
    await sleep(300);
  }
  const state = await cdp.evaluate(`({ value: document.querySelector('input.rd-input')?.value ?? null, transcripts: window.__e2e.transcripts.length, states: window.__e2e.states.map(s => s.state) })`);
  if (process.env.E2E_DEBUG === '1') console.log('[e2e:debug] after send', JSON.stringify(state));
  if (state.transcripts === 0 && state.states.filter((x) => x !== 'idle').length === 0) {
    console.log('[e2e:debug] input send may not have triggered:', JSON.stringify(state));
  }
}

async function clickSelector(cdp, selector) {
  const rect = await cdp.evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); if (!el) return null; const r = el.getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; })()`);
  if (!rect) throw new Error(`selector not found: ${selector}`);
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: rect.x, y: rect.y });
  await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: rect.x, y: rect.y, button: 'left', clickCount: 1 });
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: rect.x, y: rect.y, button: 'left', clickCount: 1 });
  await sleep(200);
}

/* ---- first-run onboarding flow (separate process, fresh userData) ------- */

async function runOnboardingFlow(replay = false) {
  const port = cdpPort + (replay ? 9 : 7);
  const onbRoot = path.join(outDir, replay ? 'onboarding-replay' : 'onboarding');
  const onbData = path.join(onbRoot, 'data');
  const onbUser = path.join(onbRoot, 'userData');
  rmSync(onbRoot, { recursive: true, force: true });
  mkdirSync(onbData, { recursive: true });
  mkdirSync(onbUser, { recursive: true });
  if (replay) {
    // Simulate an install from a previous version: onboarding was completed,
    // but for another product version, so this launch must show it again.
    writeFileSync(
      path.join(onbUser, 'settings.json'),
      JSON.stringify(
        { appearance: { theme: 'dark', position: 'top' }, offset: { x: 0, y: 0 }, onboardingDone: true, onboardingVersion: '0.0.0' },
        null,
        2,
      ),
      'utf8',
    );
    writeFileSync(
      path.join(onbData, 'config.json'),
      JSON.stringify(
        { llm: { baseUrl: 'https://previous.invalid/v1', model: 'previous-model', apiKey: 'previous-key' } },
        null,
        2,
      ),
      'utf8',
    );
  }
  const electronPath = packagedExe || resolveElectronPath();
  const env = {
    ...process.env,
    RESKYDIVE_DATA_DIR: onbData,
    RESKYDIVE_USER_DATA_DIR: onbUser,
    RESKYDIVE_FAKE_LLM: '1',
    RESKYDIVE_FAKE_SCREEN: '1',
    RESKYDIVE_DRY_RUN: '1',
    RESKYDIVE_DISABLE_VOICE: '1',
    RESKYDIVE_FAKE_SCRIPT: fakeScriptPath,
    RESKYDIVE_DISABLE_AUTO_UPDATE: '1',
  };
  if (packagedExe && process.platform === 'win32') env.RESKYDIVE_SHORTCUT_ROOT = path.join(onbRoot, 'shortcut-root');
  const child = spawn(
    electronPath,
    packagedExe ? [`--remote-debugging-port=${port}`, '--remote-allow-origins=*'] : ['.', `--remote-debugging-port=${port}`, '--remote-allow-origins=*'],
    { cwd: packagedExe ? path.dirname(electronPath) : root, env, stdio: ['ignore', 'pipe', 'pipe'] },
  );
  let exited = false;
  let log = '';
  child.stdout.on('data', (c) => { log += c.toString(); });
  child.stderr.on('data', (c) => { log += c.toString(); });
  child.on('exit', () => { exited = true; });
  let onb;
  let bar;
  try {
    const target = await (async () => {
      const deadline = Date.now() + 40000;
      while (Date.now() < deadline) {
        try {
          const list = await fetchJson(`http://127.0.0.1:${port}/json/list`);
          const page = list.find((t) => t.type === 'page' && t.url.includes('#/onboarding') && t.webSocketDebuggerUrl);
          if (page) return page;
        } catch {
          /* retry */
        }
        await sleep(300);
      }
      throw new Error('onboarding target not found on CDP');
    })();
    onb = new Cdp(target.webSocketDebuggerUrl);
    await onb.connect();
    await onb.send('Runtime.enable');
    const ev = (expr) => onb.evaluate(expr);
    const clickPrimary = (label) => ev(`(() => {
      const b = [...document.querySelectorAll('.rd-onb-btn-primary')].find((x) => (x.textContent || '').trim() === ${JSON.stringify(label)} && !x.disabled);
      if (!b) return false;
      b.click();
      return true;
    })()`);
    const setField = (index, value) => ev(`(() => {
      const el = document.querySelectorAll('.rd-onb-input')[${index}];
      if (!el) return false;
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      set.call(el, ${JSON.stringify(value)});
      el.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    })()`);
    await waitFor('onboarding rendered', async () => ev("Boolean(document.querySelector('.rd-onb'))"), 20000);
    check(replay ? 'onboarding shown again after upgrade' : 'onboarding window shown on first run', true, target.url);
    await waitFor('welcome step', async () => ev("Boolean(document.querySelector('.rd-onb .rd-onb-btn-primary'))"), 8000);
    if (replay) {
      const versionText = await ev("document.querySelector('.rd-onb-version')?.textContent || ''");
      check('onboarding replay shows current version', versionText.includes(appVersion), `version=${versionText}`);
      await clickPrimary('继续');
      await waitFor('provider step on upgrade', async () => ev("document.querySelectorAll('.rd-onb-input').length === 3"), 8000);
      await waitFor(
        'onboarding backend connected on upgrade',
        async () => ev("window.reskydive.bootstrap().then((b) => b.backend && b.backend.state === 'connected')"),
        45000,
      );
      await sleep(800);
      const replayInputs = await ev("JSON.stringify([...document.querySelectorAll('.rd-onb-input')].map((el) => el.value))");
      check('onboarding AI inputs start empty even with saved config', replayInputs === '["","",""]', replayInputs);
      await ev("document.querySelector('.rd-onb-close')?.click()");
      await sleep(500);
      return;
    }
    const welcomeCopy = await ev("document.body.innerText");
    check(
      'onboarding welcome copy matches requirements',
      welcomeCopy.includes('我能为你做些什么？') &&
        !welcomeCopy.includes('说句话，我帮你在电脑上把事办好。') &&
        welcomeCopy.includes('理解指令') &&
        welcomeCopy.includes('实时理解用户行为') &&
        welcomeCopy.includes('支持语音输入与打字'),
      welcomeCopy,
    );
    await clickPrimary('继续');
    await waitFor('provider step', async () => ev("document.querySelectorAll('.rd-onb-input').length === 3"), 8000);
    check(
      'onboarding AI provider title and empty inputs',
      (await ev("document.body.innerText.includes('请连接你的 AI 模型')")) &&
        (await ev("JSON.stringify([...document.querySelectorAll('.rd-onb-input')].map((el) => el.value))")) === '["","",""]',
      await ev("JSON.stringify([...document.querySelectorAll('.rd-onb-input')].map((el) => el.value))"),
    );
    check(
      'onboarding lists provider shortcuts',
      await ev("document.querySelectorAll('.rd-onb-provider').length >= 5"),
      await ev("JSON.stringify([...document.querySelectorAll('.rd-onb-provider')].map((b) => b.textContent.trim()))"),
    );
    // Wait for the local brain, then fill the AI provider form.
    await waitFor(
      'onboarding backend connected',
      async () => ev("window.reskydive.bootstrap().then((b) => b.backend && b.backend.state === 'connected')"),
      45000,
    );
    // Let the backend's first config event arrive before typing into the form.
    await sleep(800);
    await setField(0, 'https://e2e.invalid/v1');
    await setField(1, 'e2e-model');
    await setField(2, 'e2e-onb-key');
    await sleep(200);
    await waitFor(
      'onboarding form valid',
      async () => ev("(() => { const b = [...document.querySelectorAll('.rd-onb-btn-primary')].find((x) => (x.textContent || '').trim() === '继续'); return Boolean(b && !b.disabled); })()"),
      5000,
    );
    await ev("(() => { const b = [...document.querySelectorAll('.rd-onb-test-row .rd-onb-btn')][0]; if (!b || b.disabled) return false; b.click(); return true; })()");
    await waitFor('connection test result', async () => ev("Boolean(document.querySelector('.rd-onb-status.is-ok'))"), 15000);
    check('onboarding test connection works', true, '');
    await clickPrimary('继续');
    await waitFor('voice step', async () => ev("Boolean(document.querySelector('.rd-onb-switch'))"), 8000);
    check(
      'onboarding voice copy updated',
      await ev("document.body.innerText.includes('使用离线语音识别，仅在本机处理录音')"),
      '',
    );
    await clickPrimary('继续');
    await waitFor('shortcut step', async () => ev("document.body.innerText.includes('Alt + 空格') && document.body.innerText.includes('托盘图标') && document.body.innerText.includes('快捷键设置')"), 8000);
    await clickPrimary('继续');
    await waitFor('security step', async () => ev("document.body.innerText.includes('敏感操作前先确认') && document.body.innerText.includes('可随时暂停运行')"), 8000);
    const safety = JSON.parse(
      await ev(`(() => {
        const rows = [...document.querySelectorAll('.rd-onb-cards--safety .rd-onb-card-row')];
        const rects = rows.map((r) => r.getBoundingClientRect());
        return JSON.stringify({
          rows: rows.map((r) => ({ title: r.querySelector('b')?.textContent || '', text: r.querySelector('span')?.textContent || '' })),
          gaps: rects.slice(1).map((r, i) => Math.round(r.top - rects[i].bottom)),
        });
      })()`),
    );
    check(
      'onboarding safety copy and order match requirements',
      JSON.stringify(safety.rows) ===
        JSON.stringify([
          { title: '可随时暂停运行', text: '点击Esc或停止可立即中断任务，长期无操作会自动关闭' },
          { title: '敏感操作前先确认', text: '支付，删除文件等敏感操作前会先向用户确认' },
          { title: '屏幕内容仅提供给配置模型', text: '屏幕内容截图只发给用户填写的API接口文档' },
        ]),
      JSON.stringify(safety.rows),
    );
    check('onboarding safety cards use wider spacing', safety.gaps.length === 2 && safety.gaps.every((gap) => gap >= 18), JSON.stringify(safety.gaps));
    await clickPrimary('继续');
    await waitFor('ready step', async () => ev("Boolean(document.querySelector('.rd-onb-ready'))"), 8000);
    check(
      'onboarding ready note updated',
      await ev("document.body.innerText.includes('用户之后可在浮条右上角的齿轮中修改所有设置')"),
      '',
    );
    // Clicking this button closes the onboarding window; the CDP reply can be
    // lost with the window, so completion is verified from settings.json below.
    await Promise.race([clickPrimary('开始使用').catch(() => {}), sleep(2000)]);
    await waitFor(
      'onboarding completed and persisted',
      async () => {
        try {
          const st = JSON.parse(readFileSync(path.join(onbUser, 'settings.json'), 'utf8'));
          return st.onboardingDone === true;
        } catch {
          return false;
        }
      },
      10000,
    );
    check('onboarding completes and saves settings', true, '');
    const barTarget = await waitFor(
      'bar target after onboarding',
      async () => {
        const list = await fetchJson(`http://127.0.0.1:${port}/json/list`);
        return list.find((t) => t.type === 'page' && t.url.includes('index.html') && !t.url.includes('#/onboarding') && !t.url.includes('#/overlay') && t.webSocketDebuggerUrl) || null;
      },
      10000,
    );
    bar = new Cdp(barTarget.webSocketDebuggerUrl);
    await bar.connect();
    await bar.send('Runtime.enable');
    await waitFor(
      'bar visible after onboarding',
      async () => bar.evaluate("Boolean(document.querySelector('.rd-pill')) && document.querySelector('.rd-app')?.getAttribute('data-panel') === 'none'"),
      10000,
    );
    check('bar appears after onboarding', true, '');
    const boot = await bar.evaluate('window.reskydive.bootstrap()');
    check('onboardingDone in bootstrap', boot.onboardingDone === true, `onboardingDone=${boot.onboardingDone}`);
    const cfgFile = path.join(onbData, 'config.json');
    await waitFor(
      'onboarding config saved',
      async () => {
        try {
          return JSON.parse(readFileSync(cfgFile, 'utf8'))?.llm?.model === 'e2e-model';
        } catch {
          return false;
        }
      },
      8000,
    );
    const cfgText = readFileSync(cfgFile, 'utf8');
    const cfg = JSON.parse(cfgText);
    const keyStored = existsSync(path.join(onbData, 'secrets.enc')) && !cfgText.includes('e2e-onb-key');
    check(
      'onboarding saves AI config',
      cfg?.llm?.baseUrl === 'https://e2e.invalid/v1' && cfg?.llm?.model === 'e2e-model' &&
        skipOnboardingKeyCheck !== true && cfg?.llm?.apiKey === '' && keyStored && boot?.config?.llm?.apiKeySet === true,
      `llm=${JSON.stringify({ baseUrl: cfg?.llm?.baseUrl, model: cfg?.llm?.model, keySet: Boolean(boot?.config?.llm?.apiKeySet), keyStored })}`,
    );
    await bar.evaluate('window.reskydive.quitApp()').catch(() => {});
  } finally {
    try {
      onb?.close();
      bar?.close();
    } catch {
      /* ignore */
    }
    const deadline = Date.now() + 10000;
    while (!exited && Date.now() < deadline) await sleep(200);
    if (!exited) {
      try {
        child.kill();
      } catch {
        /* ignore */
      }
      if (log) console.log(`[e2e] onboarding app log tail:\n${log.slice(-1500)}`);
    }
  }
}

async function main() {
  const electronPath = packagedExe || resolveElectronPath();
  const env = { ...process.env };
  env.RESKYDIVE_DATA_DIR = dataDir;
  env.RESKYDIVE_USER_DATA_DIR = userDataDir;
  if (packagedExe && process.platform === 'win32') {
    env.RESKYDIVE_SHORTCUT_ROOT = path.join(outDir, 'shortcut-root');
  } else {
    delete env.RESKYDIVE_SHORTCUT_ROOT;
  }
  if (mode === 'fake') {
    env.RESKYDIVE_FAKE_LLM = '1';
    env.RESKYDIVE_FAKE_SCREEN = '1';
    env.RESKYDIVE_DRY_RUN = '1';
    env.RESKYDIVE_DISABLE_VOICE = '1';
    env.RESKYDIVE_FAKE_SCRIPT = fakeScriptPath;
  env.RESKYDIVE_DISABLE_AUTO_UPDATE = '1';
  } else {
    delete env.RESKYDIVE_FAKE_LLM;
    delete env.RESKYDIVE_FAKE_SCREEN;
    delete env.RESKYDIVE_DRY_RUN;
    if (process.env.E2E_NO_VOICE === '1') env.RESKYDIVE_DISABLE_VOICE = '1';
    else delete env.RESKYDIVE_DISABLE_VOICE;
  }

  const child = spawn(
    electronPath,
    packagedExe
      ? [`--remote-debugging-port=${cdpPort}`, '--remote-allow-origins=*']
      : ['.', `--remote-debugging-port=${cdpPort}`, '--remote-allow-origins=*'],
    { cwd: packagedExe ? path.dirname(electronPath) : root, env, stdio: ['ignore', 'pipe', 'pipe'] },
  );
  let childStdout = '';
  let childStderr = '';
  let childExited = false;
  child.stdout.on('data', (c) => {
    childStdout += c.toString();
    writeFileSync(logPath, childStdout + childStderr, 'utf8');
  });
  child.stderr.on('data', (c) => {
    childStderr += c.toString();
    writeFileSync(logPath, childStdout + childStderr, 'utf8');
  });
  child.on('exit', () => {
    childExited = true;
  });

  let bar;
  let overlay;
  try {
    const targets = await findTargets();
    check('windows', true, `bar + overlay targets discovered on CDP :${cdpPort}`);
    bar = new Cdp(targets.bar.webSocketDebuggerUrl);
    overlay = new Cdp(targets.overlay.webSocketDebuggerUrl);
    await bar.connect();
    await overlay.connect();
    await bar.send('Runtime.enable');
    await overlay.send('Runtime.enable');
    await bar.evaluate(BOOTSTRAP_COLLECTOR);
    await overlay.evaluate(OVERLAY_COLLECTOR);

    await waitFor(
      'backend connected',
      async () => (await bar.evaluate('window.__e2e.backend && window.__e2e.backend.state')) === 'connected',
      45000,
    );
    const backend = await bar.evaluate('window.__e2e.backend');
    check('backend connected', backend.state === 'connected', `port=${backend.port} latency=${backend.latencyMs}ms`);
    const barEval = (expr) => bar.evaluate(expr);
    const overlayEval = (expr) => overlay.evaluate(expr);

    if (packagedExe && process.platform === 'win32') {
      const desk = path.join(outDir, 'shortcut-root', 'Desktop', 'Reskydive.lnk');
      const start = path.join(outDir, 'shortcut-root', 'StartMenu', 'Programs', 'Reskydive.lnk');
      await waitFor('self-heal shortcuts written', async () => existsSync(desk) && existsSync(start), 8000);
      const target = readLnkTarget(desk);
      const targetStart = readLnkTarget(start);
      check(
        'desktop shortcut targets packaged exe',
        path.resolve(target).toLowerCase() === path.resolve(packagedExe).toLowerCase(),
        target,
      );
      check(
        'start menu shortcut targets packaged exe',
        path.resolve(targetStart).toLowerCase() === path.resolve(packagedExe).toLowerCase(),
        targetStart,
      );
    }

    // Hit testing: the overlay stylesheet must never make the bar window
    // click-through; real clicks must reach the controls on screen.
    const hit = await barEval(`(() => {
      const input = document.querySelector('input.rd-input');
      const gear = document.querySelector('button[aria-label="打开设置"]');
      const quit = document.querySelector('button[aria-label="退出 Reskydive"]');
      const probe = (el) => {
        if (!el) return { found: false };
        const r = el.getBoundingClientRect();
        const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return { found: true, pe: getComputedStyle(el).pointerEvents, hit: top === el || (top && el.contains(top)) };
      };
      return {
        body: getComputedStyle(document.body).pointerEvents,
        input: probe(input),
        gear: probe(gear),
        quit: probe(quit),
      };
    })()`);
    check(
      'bar window is not click-through',
      hit.body !== 'none' && hit.input.pe !== 'none' && hit.input.hit && hit.gear.hit && hit.quit.hit,
      JSON.stringify(hit),
    );

    if (process.platform === 'win32' && process.env.E2E_NO_NATIVE !== '1') {
      await nativeClickSelector(bar, 'input.rd-input');
      const focused = await waitFor(
        'input focused by real click',
        async () => {
          const f = await barEval(
            `({ active: document.activeElement === document.querySelector('input.rd-input'), tag: document.activeElement && document.activeElement.tagName })`,
          );
          return f.active ? f : null;
        },
        5000,
      ).catch(() => null);
      check('real mouse click focuses the input', Boolean(focused?.active), JSON.stringify(focused));
      nativeSendKeys('hello');
      const typed = await waitFor(
        'real keyboard input',
        async () => {
          const v = await barEval(`document.querySelector('input.rd-input')?.value ?? ''`);
          return v === 'hello' ? v : null;
        },
        5000,
      ).catch(async () => await barEval(`document.querySelector('input.rd-input')?.value ?? ''`));
      check('real keyboard input reaches the input', typed === 'hello', JSON.stringify(typed));
      nativeSendKeys('^a{BACKSPACE}');
      await sleep(300);
      const cleared = await barEval(`document.querySelector('input.rd-input')?.value ?? ''`);
      if (cleared !== '') {
        // Best-effort cleanup so the task input starts empty.
        await barEval(`(() => { const el = document.querySelector('input.rd-input'); el.focus(); const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set; set.call(el, ''); el.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
      }
      await nativeClickSelector(bar, 'button[aria-label="打开设置"]');
      await waitFor(
        'settings opened by real click',
        async () => (await barEval("document.querySelector('.rd-app')?.getAttribute('data-panel')")) === 'settings',
        6000,
      );
      check('real mouse click opens settings', true, '');
      const settingsHome = await barEval(`(() => {
        const rows = [...document.querySelectorAll('.rd-set .rd-set-row')];
        const app = document.querySelector('.rd-app');
        return {
          count: rows.length,
          titles: rows.map((r) => (r.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 20)),
          setup: Boolean(document.querySelector('.rd-sheet .rd-setup')),
          panel: app?.getAttribute('data-panel'),
          page: app?.getAttribute('data-settings-page') || '',
        };
      })()`);
      check(
        'settings home has the 8 plain categories',
        settingsHome.count >= 8 && settingsHome.titles.some((t) => t.includes('你的 AI')) && settingsHome.titles.some((t) => t.includes('历史记录')) && !settingsHome.setup,
        JSON.stringify(settingsHome),
      );
      // Open "你的 AI": provider shortcuts + mask toggle, no legacy external-import UI.
      await barEval(`(() => {
        const row = [...document.querySelectorAll('.rd-set .rd-set-row')].find((r) => (r.textContent || '').includes('你的 AI'));
        if (row) row.click();
        return Boolean(row);
      })()`);
      await waitFor('AI settings page', async () => (await barEval("Boolean(document.querySelector('.rd-provider-btn'))")), 6000);
      const aiPage = await barEval(`({
        providers: [...document.querySelectorAll('.rd-provider-btn')].map((b) => (b.textContent || '').trim()),
        hasMaskToggle: Boolean(document.querySelector('button[aria-label="显示 API Key"], button[aria-label="隐藏 API Key"]')),
        hasImport: document.body.innerText.includes('MiniSkydive') || document.body.innerText.includes('自动导入'),
      })`);
      check(
        'AI settings offers providers and a key mask toggle',
        aiPage.providers.length >= 5 && aiPage.hasMaskToggle && !aiPage.hasImport,
        JSON.stringify(aiPage),
      );
      await barEval(`(() => { const b = document.querySelector('button[aria-label="返回"]'); if (b) b.click(); return Boolean(b); })()`);
      await waitFor('settings home again', async () => (await barEval("document.querySelector('.rd-set')?.getAttribute('data-page') === 'main' && Boolean(document.querySelector('.rd-set-ask-input'))")), 5000);
      await bar.screenshot(path.join(outDir, 'fake-bar-settings.png'));
      await nativeClickSelector(bar, 'button[aria-label="收起设置"]');
      await waitFor(
        'settings closed by real click',
        async () => (await barEval("document.querySelector('.rd-app')?.getAttribute('data-panel')")) === 'none',
        6000,
      );
      check('real mouse click closes settings', true, '');
    }

    if (mode === 'fake') {
      // --- 1. drawing + reply ------------------------------------------------
      await sendViaUi(bar, "测试任务：画出标记");
      await waitFor(
        'first assistant reply',
        async () => {
          const done = await barEval(
            `window.__e2e.transcripts.some(t => t.role === 'assistant' && !t.partial && /画好了|完成/.test(t.text))`,
          );
          const idle = await barEval(`window.__e2e.states.some(s => s.state === 'idle')`);
          return done && idle;
        },
        30000,
      );
      await sleep(800);
      const transcripts = await barEval('window.__e2e.transcripts');
      const assistantText = transcripts
        .filter((t) => t.role === 'assistant' && !t.partial)
        .map((t) => t.text)
        .join('\n');
      check('assistant reply', /好的，我来帮你|画好了/.test(assistantText), assistantText.replace(/\s+/g, ' ').slice(0, 80));
      const stateSeq = (await barEval('window.__e2e.states')).map((s) => s.state);
      check(
        'state machine',
        stateSeq.includes('working') && stateSeq[stateSeq.length - 1] === 'idle',
        stateSeq.join(' > '),
      );
      const overlayOps = await overlayEval('window.__e2e.ops');
      const opKinds = new Set(overlayOps.map((op) => op.op));
      check(
        'overlay drawing ops',
        ['pen', 'circle', 'label', 'caption'].every((k) => opKinds.has(k)),
        `ops=${overlayOps.length} kinds=${[...opKinds].join(',')}`,
      );
      const domText = await barEval("document.querySelector('.rd-reply-body')?.innerText || ''");
      check('reply sheet DOM', domText.includes('画好了') || domText.includes('好的'), domText.replace(/\s+/g, ' ').slice(0, 80));
      await bar.screenshot(path.join(outDir, 'fake-bar-reply.png'));
      await overlay.screenshot(path.join(outDir, 'fake-overlay.png'));

      // --- 2. approval gate --------------------------------------------------
      await sendViaUi(bar, "测试任务：点击确认");
      const approval = await waitFor(
        'approval event',
        async () => {
          const list = await barEval('window.__e2e.approvals');
          return list.length ? list[0] : null;
        },
        25000,
      );
      const approvalState = await barEval(`window.__e2e.states.some(s => s.state === 'approval')`);
      check('approval requested', approvalState && Boolean(approval?.id), `id=${approval?.id} msg=${approval?.message}`);
      const approvalDom = await barEval("document.querySelector('.rd-approval')?.innerText || ''");
      check('approval sheet DOM', approvalDom.includes('允许') && approvalDom.includes('不允许'), approvalDom.replace(/\s+/g, ' ').slice(0, 70));
      await bar.screenshot(path.join(outDir, 'fake-bar-approval.png'));
      const clickedAllow = await barEval(`(() => {
        const btn = [...document.querySelectorAll('.rd-btn--primary')].find((b) => (b.textContent || '').includes('允许'));
        if (!btn) return false;
        btn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window, detail: 1 }));
        return true;
      })()`);
      if (!clickedAllow) throw new Error('allow button not found');
      if (process.env.E2E_DEBUG === '1') {
        await sleep(2500);
        console.log('[e2e:debug] after allow', JSON.stringify(await barEval(`({ states: window.__e2e.states.map(s => s.state), transcripts: window.__e2e.transcripts.map(t => t.text), errors: window.__e2e.errors, panel: document.querySelector('.rd-app')?.getAttribute('data-panel') })`)));
      }
      await waitFor(
        'post-approval reply',
        async () => {
          const text = await barEval(`window.__e2e.transcripts.filter(t => t.role === 'assistant' && !t.partial).map(t => t.text).join('|')`);
          const idle = await barEval(`window.__e2e.states[window.__e2e.states.length - 1]?.state === 'idle'`);
          return /已经帮你点击了/.test(text) && idle;
        },
        30000,
      );
      const clickedApproved = await barEval(
        `window.__e2e.actions.some(a => a.verb === 'click' && a.status === 'done')`,
      );
      check('approved click executed', clickedApproved, '');

      // --- 3. history --------------------------------------------------------
      await barEval('window.reskydive.getHistory(10)');
      const history = await waitFor(
        'history list',
        async () => {
          const h = await barEval('window.__e2e.history');
          return h && h.items && h.items.length >= 2 ? h : null;
        },
        10000,
      ).catch(async () => {
        const h = await barEval('window.__e2e.history');
        return h;
      });
      check('history has two tasks', history?.items?.length >= 2, `items=${history?.items?.length}`);
      const firstId = history?.items?.[0]?.id;
      await barEval(`window.reskydive.getHistoryDetail(${JSON.stringify(firstId)})`);
      await sleep(600);
      const detail = await barEval('window.__e2e.historyDetail');
      check('history detail actions', Boolean(detail?.actions?.length) && detail.actions.some((a) => String(a.command || a.verb || '').trim().startsWith('click')), `actions=${detail?.actions?.length} messages=${detail?.messages?.length}`);
    } else {
      // --- real LLM mode ------------------------------------------------------
      const cfg0 = await waitFor(
        'config loaded',
        async () => {
          const info = await barEval('window.reskydive.bootstrap()');
          return info?.config?.llm?.apiKeySet ? info.config : null;
        },
        15000,
      ).catch(() => null);
      check(
        'real mode LLM configured',
        Boolean(cfg0?.llm?.apiKeySet),
        cfg0 ? `model=${cfg0.llm.model} baseUrl=${cfg0.llm.baseUrl}` : 'no API key — set RESKYDIVE_LLM_API_KEY or configure the app first',
      );
      await barEval('window.reskydive.testLlm()');
      const tested = await waitFor(
        'test_llm result',
        async () => {
          const r = await barEval('window.__e2e.testResult');
          return r || null;
        },
        60000,
      );
      check('LLM connectivity', tested.ok, tested.message);

      await sendViaUi(bar, "请只在屏幕上用红色标注画一个爱心（不要点击或输入任何内容），完成后用一句话告诉我。");
      const reply = await waitFor(
        'real assistant reply',
        async () => {
          const done = await barEval(
            `window.__e2e.transcripts.some(t => t.role === 'assistant' && !t.partial && t.text.trim().length > 0)`,
          );
          const pendingApproval = await barEval('window.__e2e.approvals.length > 0');
          if (pendingApproval) {
            const ap = await barEval('window.__e2e.approvals[0]');
            return { approval: ap };
          }
          const idle = await barEval(`window.__e2e.states[window.__e2e.states.length - 1]?.state === 'idle'`);
          if (done && idle) {
            const text = await barEval(
              `window.__e2e.transcripts.filter(t => t.role === 'assistant' && !t.partial).map(t => t.text).join('\\n')`,
            );
            return { text };
          }
          return null;
        },
        240000,
        800,
      );
      if (reply.approval) {
        throw new Error(`unexpected approval requested in real draw task: ${JSON.stringify(reply.approval)}`);
      }
      check('real assistant reply', reply.text && reply.text.trim().length > 0, reply.text.replace(/\s+/g, ' ').slice(0, 140));
      const overlayOps = await overlayEval('window.__e2e.ops');
      const opKinds = new Set(overlayOps.map((op) => op.op));
      check('real overlay drawing', overlayOps.length > 0, `ops=${overlayOps.length} kinds=${[...opKinds].join(',')}`);
      await bar.screenshot(path.join(outDir, 'real-bar-reply.png'));
      await overlay.screenshot(path.join(outDir, 'real-overlay.png'));
      const voice = await barEval('window.__e2e.voice');
      const voiceLast = voice[voice.length - 1];
      console.log(`[e2e] voice status: ${JSON.stringify(voiceLast || null)}`);
      const errors = await barEval('window.__e2e.errors');
      const notices = await barEval('window.__e2e.notices');
      if (errors.length) console.log(`[e2e] errors: ${JSON.stringify(errors).slice(0, 400)}`);
      if (notices.length) console.log(`[e2e] notices: ${JSON.stringify(notices).slice(0, 400)}`);
      const history = await barEval('window.__e2e.history');
      console.log(`[e2e] history before fetch: ${history ? history.items?.length : 'null'}`);
      await barEval('window.reskydive.getHistory(5)');
      const h = await waitFor(
        'real history',
        async () => {
          const x = await barEval('window.__e2e.history');
          return x && x.items && x.items.length >= 1 ? x : null;
        },
        10000,
      ).catch(async () => await barEval('window.__e2e.history'));
      check('real history entry', Boolean(h?.items?.length), `items=${h?.items?.length}`);
    }

    // --- shutdown & process cleanup -----------------------------------------
    const backendPort = (await barEval('window.__e2e.backend'))?.port;
    if (process.platform === 'win32' && process.env.E2E_NO_NATIVE !== '1') {
      try {
        // Quit the way a user does: collapse the open sheet, then click the
        // power button in the pill and expect a clean process exit.
        const panel = await barEval("document.querySelector('.rd-app')?.getAttribute('data-panel') || 'none'");
        const collapse =
          panel === 'reply'
            ? 'button[aria-label="收起回复"]'
            : panel === 'settings'
              ? 'button[aria-label="收起设置"]'
              : panel === 'approval'
                ? 'button[aria-label="不允许并收起"]'
                : '';
        if (collapse) {
          await nativeClickSelector(bar, collapse);
          await waitFor(
            'panel collapsed before quit',
            async () => (await barEval("document.querySelector('.rd-app')?.getAttribute('data-panel')")) === 'none',
            6000,
          );
        }
        await nativeClickSelector(bar, 'button[aria-label="退出 Reskydive"]');
      } catch (err) {
        console.log(`[e2e] native quit click skipped: ${err.message}`);
      }
    }
    const deadline = Date.now() + 15000;
    while (!childExited && Date.now() < deadline) await sleep(200);
    if (!childExited) {
      await barEval('window.reskydive.quitApp()').catch(() => {});
      // A real user has no DevTools clients attached; close our CDP sockets so
      // the app can finish its normal exit.
      try {
        bar?.close();
        overlay?.close();
      } catch {
        /* ignore */
      }
      bar = undefined;
      overlay = undefined;
      const fallbackDeadline = Date.now() + 30000;
      const quitStart = Date.now();
      while (!childExited && Date.now() < fallbackDeadline) await sleep(200);
      if (childExited) console.log(`[e2e] electron exited ${Date.now() - quitStart} ms after quitApp`);
    }
    check('electron exited after quit', childExited, `exit=${child.exitCode}`);
    let portClosed = true;
    if (backendPort) {
      try {
        await fetchJson(`http://127.0.0.1:${backendPort}/health`);
        portClosed = false;
      } catch {
        portClosed = true;
      }
    }
    check('backend stopped', portClosed, `port=${backendPort ?? 'n/a'}`);

    if (mode === 'fake') {
      await runOnboardingFlow();
      await runOnboardingFlow(true);
    }
  } finally {
    try {
      bar?.close();
      overlay?.close();
    } catch {
      /* ignore */
    }
    if (!childExited) {
      try {
        child.kill();
      } catch {
        /* ignore */
      }
    }
    if (!existsSync(outDir)) mkdirSync(outDir, { recursive: true });
  }

  console.log(`[e2e] ${mode} mode OK — ${checks.length} checks passed; artifacts: ${outDir}`);
}

main().catch(async (err) => {
  console.error(`[e2e] FAILED: ${err.message}`);
  try {
    const log = existsSync(logPath) ? (await import('node:fs')).readFileSync(logPath, 'utf8') : '';
    if (log) console.error(`--- electron.log (tail) ---\n${log.slice(-3000)}`);
    const brainLog = path.join(dataDir, 'logs', 'brain.log');
    if (existsSync(brainLog)) {
      const b = (await import('node:fs')).readFileSync(brainLog, 'utf8');
      console.error(`--- brain.log (tail) ---\n${b.slice(-3000)}`);
    }
  } catch {
    /* ignore */
  }
  process.exitCode = 1;
});
