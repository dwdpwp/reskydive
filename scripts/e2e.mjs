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
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { resolveElectronPath } from './electron-bin.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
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
  watch: ['{"notify":false,"say":""}'],
};
const fakeScriptPath = path.join(outDir, 'fake-script.json');
if (mode === 'fake') writeFileSync(fakeScriptPath, JSON.stringify(FAKE_SCRIPT, null, 2), 'utf8');
if (mode === 'fake') {
  // Pre-seed a fake API key so the first-run setup sheet stays closed and the
  // main pill input is the only input in the DOM.
  mkdirSync(dataDir, { recursive: true });
  writeFileSync(path.join(dataDir, 'config.json'), JSON.stringify({ llm: { apiKey: 'e2e-fake-key' } }, null, 2), 'utf8');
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
    history: null, historyDetail: null, importResult: null, testResult: null,
    backend: null, bootstrap: null, voice: [], overlayOps: [],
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
  r.onImportResult((e) => { E.importResult = e; });
  r.onTestResult((e) => { E.testResult = e; });
  r.onBackend((b) => { E.backend = b; });
  if (r.bootstrap) r.bootstrap().then((b) => { E.bootstrap = b; E.backend = b.backend; }).catch(() => {});
  return true;
})()`;

const OVERLAY_COLLECTOR = `(() => {
  const O = (window.__e2e = { ops: [], syncs: 0 });
  const r = window.reskydive;
  r.onOverlay((op) => O.ops.push(op));
  r.onOverlaySync((ops) => { O.syncs += 1; O.ops.push(...ops); });
  return true;
})()`;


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

async function main() {
  const electronPath = packagedExe || resolveElectronPath();
  const env = { ...process.env };
  env.RESKYDIVE_DATA_DIR = dataDir;
  if (mode === 'fake') {
    env.RESKYDIVE_FAKE_LLM = '1';
    env.RESKYDIVE_FAKE_SCREEN = '1';
    env.RESKYDIVE_DRY_RUN = '1';
    env.RESKYDIVE_DISABLE_VOICE = '1';
    env.RESKYDIVE_FAKE_SCRIPT = fakeScriptPath;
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
      // The backend auto-imports the local MiniSkydive token/settings on first
      // boot, so only request an explicit import when no key is configured yet.
      const cfg0 = await waitFor(
        'config loaded',
        async () => {
          const info = await barEval('window.reskydive.bootstrap()');
          return info?.config?.llm?.apiKeySet ? info.config : null;
        },
        15000,
      ).catch(() => null);
      if (cfg0?.llm?.apiKeySet) {
        check('local config auto-imported', true, `model=${cfg0.llm.model} baseUrl=${cfg0.llm.baseUrl}`);
      } else {
        await barEval('window.reskydive.importExternal()');
        const imported = await waitFor(
          'import result',
          async () => {
            const r = await barEval('window.__e2e.importResult');
            return r || null;
          },
          15000,
        );
        check('import local MiniSkydive config', imported.ok, `${imported.message} imported=${(imported.imported || []).join(',')}`);
      }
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
    await barEval('window.reskydive.quitApp()').catch(() => {});
    const deadline = Date.now() + 15000;
    while (!childExited && Date.now() < deadline) await sleep(200);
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
