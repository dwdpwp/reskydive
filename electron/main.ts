/**
 * Reskydive — Electron main process.
 *
 * Owns:
 *  - the floating voice-bar window (top/bottom, draggable, transparent, always on top)
 *  - the full-screen transparent overlay window (click-through, not focusable, excluded from capture)
 *  - the brain subprocess + WebSocket client (v0.2 `/v1/session`, falls back to legacy `/ws`)
 *  - tray, Alt+Space global shortcut (falls back to Ctrl+Alt+Space), settings persistence
 *  - smoke mode: deterministic screenshot capture for `scripts/smoke.mjs`
 */
import {
  app,
  BrowserWindow,
  Menu,
  Tray,
  globalShortcut,
  ipcMain,
  nativeImage,
  screen,
  shell,
  type MenuItemConstructorOptions,
} from 'electron';
import { execFile, execFileSync, spawn, type ChildProcess } from 'node:child_process';
import * as crypto from 'node:crypto';
import * as fs from 'node:fs';
import * as http from 'node:http';
import * as net from 'node:net';
import * as path from 'node:path';
import WebSocket from 'ws';
import {
  BRAND_NAME,
  GITHUB_URL,
  IPC,
  PRODUCT_VERSION,
  SMOKE_VIEWS,
  cloneDefaultConfig,
  isAgentState,
  normalizeConfig,
  normalizeVoiceEvent,
  type AgentState,
  type Appearance,
  type BackendSnapshot,
  type BackendState,
  type BootstrapInfo,
  type ConfigPatch,
  type DisplayInfo,
  type OverlayOp,
  type PublicConfig,
  type ResolvedTheme,
  type ShortcutInfo,
  type SmokeInfo,
  type SmokeView,
  type TestLlmPayload,
  type VoiceEvent,
} from './protocol';

/* ------------------------------------------------------------------ */
/* Environment / smoke setup                                           */
/* ------------------------------------------------------------------ */

const APP_ID = 'com.reskydive.desktop';
const ROOT = path.resolve(__dirname, '..');
const DEV_SERVER_URL = process.env.VITE_DEV_SERVER_URL ?? '';
const isSmoke = Boolean(process.env.RESKYDIVE_SMOKE_DIR);
const smokeDir = process.env.RESKYDIVE_SMOKE_DIR ?? '';
const BAR_WIN_WIDTH = 400;
const COLLAPSED_HEIGHT = 64;
const MAX_BAR_HEIGHT = 660;
const TOP_MARGIN = 8;
const BOTTOM_MARGIN = 8;
const SMOKE_WIDTH = 940;
const SMOKE_CHROME = 56;
const SETTINGS_FILE_NAME = 'settings.json';
const MAX_OVERLAY_OPS = 200;

const rawSmokeView = (process.env.RESKYDIVE_SMOKE_VIEW ?? '').trim();
const smokeView: SmokeView = (SMOKE_VIEWS as string[]).includes(rawSmokeView)
  ? (rawSmokeView as SmokeView)
  : 'idle';
const smokeTheme: ResolvedTheme =
  smokeView === 'idle-light' || process.env.RESKYDIVE_SMOKE_THEME === 'light' ? 'light' : 'dark';
const smokeInfo: SmokeInfo | null = isSmoke ? { view: smokeView, theme: smokeTheme } : null;

app.setName(BRAND_NAME);
if (process.platform === 'win32') app.setAppUserModelId(APP_ID);
if (isSmoke && smokeDir) {
  app.setPath('userData', path.join(smokeDir, 'userData'));
} else if (process.env.RESKYDIVE_USER_DATA_DIR) {
  app.setPath('userData', process.env.RESKYDIVE_USER_DATA_DIR);
}
app.commandLine.appendSwitch('proxy-bypass-list', '127.0.0.1;localhost;::1');
app.commandLine.appendSwitch('disable-features', 'HardwareMediaKeyHandling');

/* ------------------------------------------------------------------ */
/* Small helpers                                                       */
/* ------------------------------------------------------------------ */

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function log(...args: unknown[]): void {
  const text = args
    .map((a) => (a instanceof Error ? a.message : typeof a === 'string' ? a : JSON.stringify(a)))
    .join(' ');
  console.log(`[main] ${text}`);
}

function resolveAsset(name: string): string {
  const candidates = [
    path.join(ROOT, 'assets', name),
    path.join(process.resourcesPath, 'assets', name),
    path.join(__dirname, '..', 'assets', name),
  ];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return candidates[0];
}

/* ------------------------------------------------------------------ */
/* Persisted window settings (Electron userData/settings.json)         */
/* ------------------------------------------------------------------ */

interface AppSettings {
  appearance: Appearance;
  offset: { x: number; y: number };
  onboardingDone: boolean;
  /** Version whose onboarding the user has completed; a new version shows it again. */
  onboardingVersion: string;
}

let settings: AppSettings = {
  appearance: { theme: 'auto', position: 'top' },
  offset: { x: 0, y: 0 },
  onboardingDone: false,
  onboardingVersion: '',
};

function onboardingNeeded(): boolean {
  return !settings.onboardingDone || settings.onboardingVersion !== PRODUCT_VERSION;
}

function settingsFile(): string {
  return path.join(app.getPath('userData'), SETTINGS_FILE_NAME);
}

function loadSettings(): AppSettings {
  try {
    const file = settingsFile();
    if (!fs.existsSync(file)) return settings;
    const raw = JSON.parse(fs.readFileSync(file, 'utf8')) as Record<string, unknown>;
    const appearance = (raw.appearance ?? {}) as Record<string, unknown>;
    const offset = (raw.offset ?? {}) as Record<string, unknown>;
    const theme = appearance.theme;
    const position = appearance.position;
    return {
      appearance: {
        theme: theme === 'light' || theme === 'dark' || theme === 'auto' ? theme : 'auto',
        position: position === 'bottom' ? 'bottom' : 'top',
      },
      offset: {
        x: typeof offset.x === 'number' && Number.isFinite(offset.x) ? offset.x : 0,
        y: typeof offset.y === 'number' && Number.isFinite(offset.y) ? offset.y : 0,
      },
      onboardingDone: raw.onboardingDone === true,
      onboardingVersion: typeof raw.onboardingVersion === 'string' ? raw.onboardingVersion : '',
    };
  } catch (err) {
    log('loadSettings failed:', err);
    return settings;
  }
}

function saveSettings(): void {
  if (isSmoke) return;
  try {
    const file = settingsFile();
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, `${JSON.stringify(settings, null, 2)}\n`, 'utf8');
  } catch (err) {
    log('saveSettings failed:', err);
  }
}

/* ------------------------------------------------------------------ */
/* Brain process + WebSocket client                                    */
/* ------------------------------------------------------------------ */

function appendNoProxy(value: string | undefined): string {
  const additions = ['127.0.0.1', 'localhost', '::1'];
  const parts = (value ?? '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  for (const addition of additions) {
    if (!parts.includes(addition)) parts.push(addition);
  }
  return parts.join(',');
}

function getFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const address = server.address();
      if (address && typeof address === 'object') {
        const { port } = address;
        server.close(() => resolve(port));
      } else {
        server.close(() => reject(new Error('无法分配端口')));
      }
    });
  });
}

function checkHealth(port: number, token: string): Promise<boolean> {
  return new Promise((resolve) => {
    const req = http.get(
      { host: '127.0.0.1', port, path: '/health', timeout: 600, headers: { 'X-Reskydive-Token': token } },
      (res) => {
        res.resume();
        resolve((res.statusCode ?? 0) >= 200 && (res.statusCode ?? 0) < 300);
      },
    );
    req.on('timeout', () => {
      req.destroy();
      resolve(false);
    });
    req.on('error', () => resolve(false));
  });
}

interface BrainLaunch {
  command: string;
  args: string[];
  cwd: string;
}

function resolveBrain(): BrainLaunch {
  if (app.isPackaged) {
    const exeName = process.platform === 'win32' ? 'reskydive-brain.exe' : 'reskydive-brain';
    return {
      command: path.join(process.resourcesPath, 'brain', exeName),
      args: [],
      cwd: path.join(process.resourcesPath, 'brain'),
    };
  }
  const backendDir = path.join(ROOT, 'backend');
  const venvPython =
    process.platform === 'win32'
      ? path.join(backendDir, '.venv', 'Scripts', 'python.exe')
      : path.join(backendDir, '.venv', 'bin', 'python');
  const python = fs.existsSync(venvPython) ? venvPython : process.platform === 'win32' ? 'python' : 'python3';
  return { command: python, args: ['-m', 'app.server'], cwd: backendDir };
}

function resolveBrainDataDir(): string {
  if (isSmoke && smokeDir) return path.join(smokeDir, 'data');
  if (process.env.RESKYDIVE_DATA_DIR) return process.env.RESKYDIVE_DATA_DIR;
  if (process.platform === 'win32' && process.env.LOCALAPPDATA) {
    return path.join(process.env.LOCALAPPDATA, 'Reskydive');
  }
  return path.join(app.getPath('userData'), 'data');
}

interface BrainHandlers {
  onStatus: (snapshot: BackendSnapshot) => void;
  onMessage: (message: Record<string, unknown>) => void;
  onConnected: () => void;
  onDisconnected: () => void;
}

interface Waiter {
  resolve: (ok: boolean) => void;
  timer: NodeJS.Timeout;
}

/** Opens a WebSocket and resolves with it once open, or null on timeout/error. */
function openSocket(url: string, timeoutMs = 2400): Promise<WebSocket | null> {
  return new Promise((resolve) => {
    let settled = false;
    const ws = new WebSocket(url, { handshakeTimeout: 2000, perMessageDeflate: false });
    const finish = (ok: boolean): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (!ok) {
        ws.removeAllListeners();
        ws.on('error', () => undefined);
        try {
          ws.terminate();
        } catch {
          /* ignore */
        }
        resolve(null);
      } else {
        ws.removeAllListeners();
        resolve(ws);
      }
    };
    const timer = setTimeout(() => finish(false), timeoutMs);
    ws.once('open', () => finish(true));
    ws.once('error', () => finish(false));
    ws.once('close', () => finish(false));
  });
}

/**
 * Launches the brain subprocess, waits for /health, then connects the
 * WebSocket (`/v1/session` first, legacy `/ws` fallback) and keeps it alive.
 */
class BrainService {
  private proc: ChildProcess | null = null;
  private ws: WebSocket | null = null;
  private port = 0;
  private wsToken = crypto.randomBytes(32).toString('hex');
  private state: BackendState = 'starting';
  private latencyMs: number | null = null;
  private stopping = false;
  private restarts = 0;
  private pingTimer: NodeJS.Timeout | null = null;
  private reconnectTimer: NodeJS.Timeout | null = null;
  private restartTimer: NodeJS.Timeout | null = null;
  private logStream: fs.WriteStream | null = null;
  private waiters: Waiter[] = [];
  private connecting = false;
  private dataDir = '';

  constructor(private readonly handlers: BrainHandlers) {}

  get pid(): number | null {
    return this.proc?.pid ?? null;
  }

  get dataDirectory(): string {
    return this.dataDir;
  }

  setDataDirectory(dir: string): void {
    this.dataDir = dir;
  }

  snapshot(): BackendSnapshot {
    return { state: this.state, latencyMs: this.latencyMs, port: this.port || null };
  }

  private emit(): void {
    this.handlers.onStatus(this.snapshot());
  }

  private setState(next: BackendState): void {
    const changed = this.state !== next;
    this.state = next;
    if (next !== 'connected') this.latencyMs = null;
    this.emit();
    if (changed && next === 'connected') {
      for (const waiter of this.waiters.splice(0)) {
        clearTimeout(waiter.timer);
        waiter.resolve(true);
      }
    }
  }

  waitConnected(timeoutMs: number): Promise<boolean> {
    if (this.state === 'connected') return Promise.resolve(true);
    return new Promise((resolve) => {
      const waiter: Waiter = {
        resolve: (ok: boolean) => resolve(ok),
        timer: setTimeout(() => {
          const idx = this.waiters.indexOf(waiter);
          if (idx >= 0) this.waiters.splice(idx, 1);
          resolve(false);
        }, timeoutMs),
      };
      this.waiters.push(waiter);
    });
  }

  private openLog(): void {
    try {
      const dir = path.join(app.getPath('userData'), 'logs');
      fs.mkdirSync(dir, { recursive: true });
      this.logStream = fs.createWriteStream(path.join(dir, 'brain.log'), { flags: 'a' });
    } catch (err) {
      log('open brain log failed:', err);
      this.logStream = null;
    }
  }

  private writeLog(prefix: string, chunk: unknown): void {
    const text = typeof chunk === 'string' ? chunk : Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
    if (!this.logStream) return;
    const lines = text
      .split(/\r?\n/)
      .filter((line) => line.length > 0)
      .map((line) => `${new Date().toISOString()} ${prefix} ${line}`)
      .join('\n');
    if (lines) this.logStream.write(`${lines}\n`);
  }

  async start(): Promise<void> {
    this.stopping = false;
    this.clearTimers();
    this.setState('starting');
    try {
      this.port = await getFreePort();
      const launch = resolveBrain();
      const env: NodeJS.ProcessEnv = {
        ...process.env,
        PYTHONUNBUFFERED: '1',
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
        NO_PROXY: appendNoProxy(process.env.NO_PROXY),
        no_proxy: appendNoProxy(process.env.no_proxy),
        RESKYDIVE_DATA_DIR: this.dataDir || app.getPath('userData'),
        RESKYDIVE_WS_TOKEN: this.wsToken,
      };
      if (isSmoke) env.RESKYDIVE_DISABLE_VOICE = '1';
      this.openLog();
      this.writeLog(
        '[main]',
        `spawn ${launch.command} ${[...launch.args, '--port', String(this.port), '--parent-pid', String(process.pid)].join(' ')}`,
      );
      const child = spawn(
        launch.command,
        [...launch.args, '--port', String(this.port), '--parent-pid', String(process.pid)],
        { cwd: launch.cwd, env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true },
      );
      this.proc = child;
      child.stdout?.on('data', (chunk: Buffer) => this.writeLog('[brain]', chunk));
      child.stderr?.on('data', (chunk: Buffer) => this.writeLog('[brain:err]', chunk));
      child.on('error', (err) => {
        this.writeLog('[main]', `brain spawn error: ${err.message}`);
        this.handleProcessGone(child);
      });
      child.on('exit', (code, signal) => {
        this.writeLog('[main]', `brain exited code=${code} signal=${signal}`);
        this.handleProcessGone(child);
      });

      const deadline = Date.now() + 20000;
      let healthy = false;
      while (Date.now() < deadline) {
        if (this.stopping) return;
        if (this.proc !== child) throw new Error('本地服务启动失败');
        if (await checkHealth(this.port, this.wsToken)) {
          healthy = true;
          break;
        }
        await sleep(160);
      }
      if (!healthy) throw new Error('本地服务启动超时');
      if (this.stopping) return;
      await this.connectWs();
    } catch (err) {
      log('brain start failed:', err instanceof Error ? err.message : err);
      if (this.proc) this.closeWs();
      this.setState('disconnected');
      if (!this.stopping) this.scheduleRestart();
    }
  }

  private clearTimers(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.restartTimer) {
      clearTimeout(this.restartTimer);
      this.restartTimer = null;
    }
    this.stopPing();
  }

  private handleProcessGone(child: ChildProcess): void {
    if (this.proc !== child) return;
    this.proc = null;
    this.closeWs();
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.setState('disconnected');
    if (!this.stopping) this.scheduleRestart();
  }

  private scheduleRestart(): void {
    if (this.restartTimer || this.stopping) return;
    if (this.restarts >= 3) {
      log('brain restart limit reached');
      this.setState('disconnected');
      return;
    }
    const delay = 1500 * (this.restarts + 1);
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null;
      if (this.stopping) return;
      this.restarts += 1;
      log(`restarting brain (attempt ${this.restarts})`);
      void this.start();
    }, delay);
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer || this.stopping) return;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.stopping) return;
      if (!this.proc || this.proc.exitCode !== null) return;
      void (async () => {
        if (await checkHealth(this.port, this.wsToken)) await this.connectWs();
        else this.scheduleReconnect();
      })();
    }, 1200);
  }

  private async connectWs(): Promise<void> {
    if (this.stopping || !this.port || this.connecting) return;
    this.connecting = true;
    try {
      this.closeWs();
      const query = `?token=${encodeURIComponent(this.wsToken)}`;
      let ws = await openSocket(`ws://127.0.0.1:${this.port}/v1/session${query}`);
      if (!ws) ws = await openSocket(`ws://127.0.0.1:${this.port}/ws${query}`);
      if (!ws) {
        log('brain websocket unavailable, will retry');
        this.scheduleReconnect();
        return;
      }
      if (this.stopping) {
        ws.removeAllListeners();
        ws.on('error', () => undefined);
        ws.terminate();
        return;
      }
      this.attach(ws);
    } finally {
      this.connecting = false;
    }
  }

  private attach(ws: WebSocket): void {
    this.ws = ws;
    ws.on('message', (data: WebSocket.RawData) => {
      if (this.ws !== ws) return;
      let msg: unknown;
      try {
        msg = JSON.parse(data.toString());
      } catch {
        return;
      }
      if (!msg || typeof msg !== 'object' || Array.isArray(msg)) return;
      const record = msg as Record<string, unknown>;
      if (record.type === 'pong') {
        if (typeof record.t === 'number') {
          this.latencyMs = Math.max(0, Date.now() - record.t);
          this.emit();
        }
        return;
      }
      try {
        this.handlers.onMessage(record);
      } catch (err) {
        log('brain message handling failed:', err);
      }
    });
    ws.on('close', () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.stopPing();
      if (this.state === 'connected') {
        this.setState('disconnected');
        this.handlers.onDisconnected();
      }
      if (!this.stopping) this.scheduleReconnect();
    });
    ws.on('error', () => {
      /* close event follows */
    });
    this.restarts = 0;
    this.setState('connected');
    this.startPing();
    this.handlers.onConnected();
  }

  private startPing(): void {
    this.stopPing();
    const sendPing = (): void => {
      this.send({ type: 'ping', t: Date.now() });
    };
    sendPing();
    this.pingTimer = setInterval(sendPing, 2000);
  }

  private stopPing(): void {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private closeWs(): void {
    const ws = this.ws;
    this.ws = null;
    this.stopPing();
    if (!ws) return;
    ws.removeAllListeners();
    ws.on('error', () => undefined);
    try {
      ws.terminate();
    } catch {
      /* ignore */
    }
  }

  send(message: Record<string, unknown>): boolean {
    const ws = this.ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify(message));
      return true;
    } catch {
      return false;
    }
  }

  async stop(): Promise<void> {
    this.stopping = true;
    this.clearTimers();
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.closeWs();
    for (const waiter of this.waiters.splice(0)) {
      clearTimeout(waiter.timer);
      waiter.resolve(false);
    }
    const child = this.proc;
    this.proc = null;
    if (child && child.pid && child.exitCode === null) {
      await new Promise<void>((resolve) => {
        let settled = false;
        let timer: NodeJS.Timeout | null = null;
        const done = (): void => {
          if (settled) return;
          settled = true;
          if (timer) clearTimeout(timer);
          resolve();
        };
        child.once('exit', done);
        try {
          if (process.platform === 'win32') {
            execFile('taskkill', ['/pid', String(child.pid), '/T', '/F'], () => undefined);
          } else {
            child.kill('SIGTERM');
          }
        } catch {
          done();
        }
        timer = setTimeout(() => {
          try {
            if (process.platform !== 'win32') child.kill('SIGKILL');
          } catch {
            /* ignore */
          }
          done();
        }, 3000);
      });
    }
    this.setState('disconnected');
    const stream = this.logStream;
    this.logStream = null;
    if (stream) {
      try {
        stream.end();
      } catch {
        /* ignore */
      }
    }
  }

  /** Best-effort synchronous cleanup for process exit. */
  killSync(): void {
    // Mark stopping first so the child exit event / in-flight startup does not
    // schedule a reconnect or restart timer that could keep the app alive.
    this.stopping = true;
    this.clearTimers();
    this.closeWs();
    const child = this.proc;
    this.proc = null;
    if (child && child.pid) {
      try {
        if (process.platform === 'win32') {
          execFileSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { timeout: 1500, stdio: 'ignore' });
        } else {
          child.kill('SIGKILL');
        }
      } catch {
        /* ignore */
      }
    }
  }
}

/* ------------------------------------------------------------------ */
/* Global app state                                                    */
/* ------------------------------------------------------------------ */

let barWin: BrowserWindow | null = null;
let onboardingWin: BrowserWindow | null = null;
let onboardingLoaded = false;
let onboardingReplay = false;
let overlayWin: BrowserWindow | null = null;
let tray: Tray | null = null;
let quitting = false;
let allowQuit = false;
let shuttingDown = false;
let barLoaded = false;
let barQueue: Array<{ name: string; payload: unknown }> = [];
let lastReportedHeight = COLLAPSED_HEIGHT;
let lastProgrammatic: { x: number; y: number } | null = null;
let barAnimTimer: NodeJS.Timeout | null = null;

function stopBarAnim(): void {
  if (barAnimTimer) {
    clearInterval(barAnimTimer);
    barAnimTimer = null;
  }
}
let currentConfig: PublicConfig | null = null;
let configReceived = false;
let configTimer: NodeJS.Timeout | null = null;
let voiceState: VoiceEvent | null = null;
let agentState: { state: AgentState; detail?: string } | null = null;
let shortcutRegistered = false;
let currentShortcut = 'Alt+Space';
let configuredShortcut = 'Alt+Space';
let overlayOps: OverlayOp[] = [];
let overlayReady = false;
let overlayContentProtected = false;
let smokeReadyFlag = false;
let smokeReadyResolve: (() => void) | null = null;
let smokeRunning = false;

const brain = new BrainService({
  onStatus: (snapshot) => {
    emitBar('backend', snapshot);
  },
  onMessage: (message) => handleBrainMessage(message),
  onConnected: () => handleBrainConnected(),
  onDisconnected: () => handleBrainDisconnected(),
});

/* ------------------------------------------------------------------ */
/* Bar window plumbing                                                 */
/* ------------------------------------------------------------------ */

function loadPage(win: BrowserWindow, hash: string): void {
  if (DEV_SERVER_URL) {
    void win.loadURL(`${DEV_SERVER_URL}${hash ? `#${hash}` : ''}`);
    return;
  }
  const file = path.join(ROOT, 'dist', 'index.html');
  void win.loadFile(file, hash ? { hash } : undefined);
}

function displayInfo(): DisplayInfo {
  const display = screen.getPrimaryDisplay();
  const scale = display.scaleFactor || 1;
  return {
    originX: Math.round(display.bounds.x * scale),
    originY: Math.round(display.bounds.y * scale),
    width: Math.round(display.bounds.width * scale),
    height: Math.round(display.bounds.height * scale),
    scaleFactor: scale,
  };
}

function overlayBounds(): { x: number; y: number; width: number; height: number } {
  const display = screen.getPrimaryDisplay();
  return {
    x: Math.round(display.bounds.x),
    y: Math.round(display.bounds.y),
    width: Math.round(display.bounds.width),
    height: Math.round(display.bounds.height),
  };
}

function barWindowSize(columnHeight: number): { width: number; height: number } {
  const wa = screen.getPrimaryDisplay().workArea;
  if (isSmoke) {
    const width = Math.min(SMOKE_WIDTH, Math.max(480, wa.width - 80));
    const height = Math.min(
      Math.max(260, Math.ceil(columnHeight) + SMOKE_CHROME),
      Math.max(320, wa.height - 80),
    );
    return { width, height };
  }
  return {
    width: BAR_WIN_WIDTH,
    height: clamp(Math.ceil(columnHeight), 56, MAX_BAR_HEIGHT),
  };
}

function applyBarBounds(columnHeight: number, animate = true): void {
  if (!barWin || barWin.isDestroyed()) return;
  const { width, height } = barWindowSize(columnHeight);
  const wa = screen.getPrimaryDisplay().workArea;
  let x: number;
  let y: number;
  if (isSmoke) {
    x = Math.round(wa.x + (wa.width - width) / 2);
    y = Math.round(wa.y + Math.min(96, Math.max(0, (wa.height - height) / 2 - 180)));
  } else {
    const naturalX = Math.round(wa.x + (wa.width - width) / 2);
    const naturalY =
      settings.appearance.position === 'bottom'
        ? Math.round(wa.y + wa.height - height - BOTTOM_MARGIN)
        : Math.round(wa.y + TOP_MARGIN);
    x = naturalX + Math.round(settings.offset.x);
    y = naturalY + Math.round(settings.offset.y);
    // keep the bar reachable even after resolution / offset changes
    x = clamp(x, wa.x - width + 120, wa.x + wa.width - 120);
    y = clamp(y, wa.y, wa.y + wa.height - 40);
  }
  stopBarAnim();
  const target = { x, y, width, height };
  const canAnimate = animate && !isSmoke && barWin.isVisible() && barWin.isFocused();
  if (!canAnimate) {
    lastProgrammatic = { x, y };
    barWin.setBounds(target);
    return;
  }
  const from = barWin.getBounds();
  if (from.x === x && from.y === y && from.width === width && from.height === height) {
    lastProgrammatic = { x, y };
    return;
  }
  const startedAt = Date.now();
  const duration = 280;
  barAnimTimer = setInterval(() => {
    if (!barWin || barWin.isDestroyed()) {
      stopBarAnim();
      return;
    }
    const t = clamp((Date.now() - startedAt) / duration, 0, 1);
    // easeOutQuint: quick lift, long soft landing (matches the CSS easing)
    const eased = 1 - Math.pow(1 - t, 5);
    const nx = Math.round(from.x + (x - from.x) * eased);
    const ny = Math.round(from.y + (y - from.y) * eased);
    const nw = Math.round(from.width + (width - from.width) * eased);
    const nh = Math.round(from.height + (height - from.height) * eased);
    lastProgrammatic = { x: nx, y: ny };
    barWin.setBounds({ x: nx, y: ny, width: nw, height: nh });
    if (t >= 1) {
      stopBarAnim();
      lastProgrammatic = { x, y };
      barWin.setBounds(target);
    }
  }, 16);
}

function focusOnboardingIfActive(): boolean {
  if (onboardingWin && !onboardingWin.isDestroyed() && (onboardingNeeded() || onboardingReplay)) {
    onboardingWin.show();
    onboardingWin.focus();
    return true;
  }
  return false;
}

function showBar(focus = true): void {
  if (focusOnboardingIfActive()) return;
  if (!barWin || barWin.isDestroyed()) return;
  if (barWin.isMinimized()) barWin.restore();
  applyBarBounds(lastReportedHeight, false);
  barWin.show();
  if (focus) barWin.focus();
  refreshTrayMenu();
}

function toggleBar(): void {
  if (focusOnboardingIfActive()) return;
  if (!barWin || barWin.isDestroyed()) return;
  if (barWin.isVisible()) {
    barWin.hide();
    refreshTrayMenu();
    return;
  }
  showBar();
}

function emitToOnboarding(name: string, payload: unknown): void {
  if (!onboardingWin || onboardingWin.isDestroyed() || !onboardingLoaded) return;
  try {
    onboardingWin.webContents.send(IPC.event, name, payload);
  } catch {
    /* ignore */
  }
}

function emitBar(name: string, payload: unknown): void {
  emitToOnboarding(name, payload);
  if (!barWin || barWin.isDestroyed()) return;
  if (!barLoaded) {
    barQueue.push({ name, payload });
    if (barQueue.length > 200) barQueue.splice(0, barQueue.length - 200);
    return;
  }
  try {
    barWin.webContents.send(IPC.event, name, payload);
  } catch {
    /* ignore */
  }
}

function flushBarQueue(): void {
  const queued = barQueue.splice(0);
  for (const item of queued) {
    try {
      barWin?.webContents.send(IPC.event, item.name, item.payload);
    } catch {
      /* ignore */
    }
  }
}

function createBarWindow(): void {
  const wa = screen.getPrimaryDisplay().workArea;
  const width = isSmoke ? Math.min(SMOKE_WIDTH, Math.max(480, wa.width - 80)) : BAR_WIN_WIDTH;
  const height = isSmoke ? 320 : COLLAPSED_HEIGHT;
  const x = isSmoke
    ? Math.round(wa.x + (wa.width - width) / 2)
    : clamp(
        Math.round(wa.x + (wa.width - width) / 2) + Math.round(settings.offset.x),
        wa.x - width + 120,
        wa.x + wa.width - 120,
      );
  const y = isSmoke
    ? Math.round(wa.y + Math.min(96, Math.max(0, (wa.height - height) / 2 - 180)))
    : clamp(
        Math.round(
          settings.appearance.position === 'bottom'
            ? wa.y + wa.height - height - BOTTOM_MARGIN
            : wa.y + TOP_MARGIN,
        ) + Math.round(settings.offset.y),
        wa.y,
        wa.y + wa.height - 40,
      );

  barWin = new BrowserWindow({
    width,
    height,
    x,
    y,
    title: BRAND_NAME,
    frame: false,
    transparent: !isSmoke,
    backgroundColor: isSmoke ? '#0b1226' : '#00000000',
    resizable: false,
    movable: !isSmoke,
    minimizable: true,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: false,
    alwaysOnTop: true,
    hasShadow: false,
    show: false,
    roundedCorners: false,
    icon: resolveAsset('icon.png'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: false,
    },
  });
  barWin.setAlwaysOnTop(true, 'screen-saver');

  barWin.once('ready-to-show', () => {
    if (!barWin) return;
    applyBarBounds(lastReportedHeight);
    if (isSmoke) barWin.showInactive();
    else if (!onboardingNeeded()) barWin.show();
  });

  barWin.on('close', (event) => {
    // Closing the bar (X button, Alt+F4, taskbar close) is a real quit for a
    // normal desktop app; the tray remains as an optional quick launcher.
    if (!quitting) {
      event.preventDefault();
      handleCommand('quit', []);
    }
  });
  barWin.on('closed', () => {
    barWin = null;
    barLoaded = false;
  });
  barWin.on('show', () => refreshTrayMenu());
  barWin.on('hide', () => refreshTrayMenu());
  barWin.on('moved', () => {
    if (!barWin || isSmoke) return;
    const [xPos, yPos] = barWin.getPosition();
    if (lastProgrammatic && lastProgrammatic.x === xPos && lastProgrammatic.y === yPos) return;
    stopBarAnim();
    const bounds = barWin.getBounds();
    const area = screen.getPrimaryDisplay().workArea;
    const naturalX = Math.round(area.x + (area.width - bounds.width) / 2);
    const naturalY =
      settings.appearance.position === 'bottom'
        ? Math.round(area.y + area.height - bounds.height - BOTTOM_MARGIN)
        : Math.round(area.y + TOP_MARGIN);
    settings.offset = { x: xPos - naturalX, y: yPos - naturalY };
    saveSettings();
  });

  barWin.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) void shell.openExternal(url);
    return { action: 'deny' };
  });
  barWin.webContents.on('did-finish-load', () => {
    barLoaded = true;
    flushBarQueue();
    if (isSmoke && smokeView !== 'onboarding') void runSmoke();
  });
  barWin.webContents.on('did-fail-load', (_event, code, description) => {
    log('bar load failed:', code, description);
  });

  loadPage(barWin, '');
}

function createOnboardingWindow(replay = false): void {
  if (isSmoke && smokeView !== 'onboarding') return;
  onboardingReplay = replay;
  if (replay) {
    try {
      barWin?.hide();
    } catch {
      /* ignore */
    }
  }
  const area = screen.getPrimaryDisplay().workArea;
  const width = Math.min(640, Math.max(480, area.width - 80));
  const height = Math.min(620, Math.max(540, area.height - 80));
  onboardingWin = new BrowserWindow({
    width,
    height,
    x: Math.round(area.x + (area.width - width) / 2),
    y: Math.round(area.y + (area.height - height) / 2),
    title: BRAND_NAME,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    resizable: false,
    movable: true,
    minimizable: true,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: false,
    alwaysOnTop: false,
    hasShadow: false,
    show: false,
    roundedCorners: true,
    icon: resolveAsset('icon.png'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: false,
    },
  });
  onboardingWin.once('ready-to-show', () => {
    if (!onboardingWin || onboardingWin.isDestroyed()) return;
    if (isSmoke) onboardingWin.showInactive();
    else onboardingWin.show();
  });
  onboardingWin.webContents.on('context-menu', (_event, params) => {
    if (!params.isEditable) return;
    const template: MenuItemConstructorOptions[] = [
      { label: '撤销', role: 'undo', enabled: params.editFlags.canUndo },
      { label: '重做', role: 'redo', enabled: params.editFlags.canRedo },
      { type: 'separator' },
      { label: '剪切', role: 'cut', enabled: params.editFlags.canCut },
      { label: '复制', role: 'copy', enabled: params.editFlags.canCopy },
      { label: '粘贴', role: 'paste', enabled: params.editFlags.canPaste },
      { type: 'separator' },
      { label: '全选', role: 'selectAll', enabled: params.editFlags.canSelectAll },
    ];
    Menu.buildFromTemplate(template).popup({ window: onboardingWin ?? undefined });
  });
  onboardingWin.on('closed', () => {
    const wasDone = !onboardingNeeded();
    const replay = onboardingReplay;
    onboardingWin = null;
    onboardingLoaded = false;
    onboardingReplay = false;
    if (!wasDone && !quitting) {
      // Closing the first-run window before finishing quits the app, like a
      // normal desktop setup wizard (no hidden background process).
      handleCommand('quit', []);
      return;
    }
    if (replay && !quitting) showBar();
  });
  onboardingWin.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) void shell.openExternal(url);
    return { action: 'deny' };
  });
  onboardingWin.webContents.on('did-finish-load', () => {
    onboardingLoaded = true;
    if (isSmoke && smokeView === 'onboarding') void runSmoke();
  });
  onboardingWin.webContents.on('did-fail-load', (_event, code, description) => {
    log('onboarding load failed:', code, description);
  });
  loadPage(onboardingWin, '/onboarding');
}

function createOverlayWindow(): void {
  overlayWin = new BrowserWindow({
    ...overlayBounds(),
    title: 'Reskydive Overlay',
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    resizable: false,
    movable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    focusable: false,
    alwaysOnTop: true,
    hasShadow: false,
    show: false,
    roundedCorners: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: false,
    },
  });
  overlayWin.setIgnoreMouseEvents(true, { forward: true });
  overlayWin.setAlwaysOnTop(true, 'screen-saver');
  overlayWin.setFocusable(false);
  try {
    overlayWin.setContentProtection(!isSmoke);
    overlayContentProtected = !isSmoke;
  } catch {
    overlayContentProtected = false;
  }
  overlayWin.once('ready-to-show', () => {
    overlayWin?.showInactive();
  });
  overlayWin.on('closed', () => {
    overlayWin = null;
    overlayReady = false;
  });
  overlayWin.webContents.on('did-finish-load', () => {
    overlayReady = false;
  });
  loadPage(overlayWin, '/overlay');
}

function sendOverlayDisplay(): void {
  if (!overlayWin || overlayWin.isDestroyed() || !overlayReady) return;
  try {
    overlayWin.webContents.send(IPC.overlayDisplay, displayInfo());
  } catch {
    /* ignore */
  }
}

function relayout(): void {
  if (barWin && !barWin.isDestroyed()) applyBarBounds(lastReportedHeight);
  if (overlayWin && !overlayWin.isDestroyed()) {
    overlayWin.setBounds(overlayBounds());
    try {
      overlayWin.setContentProtection(!isSmoke);
    } catch {
      /* ignore */
    }
    sendOverlayDisplay();
  }
}

/* ------------------------------------------------------------------ */
/* Tray + shortcut                                                     */
/* ------------------------------------------------------------------ */

function refreshTrayMenu(): void {
  if (!tray || tray.isDestroyed()) return;
  const voiceOn = voiceState?.enabled ?? false;
  const template: MenuItemConstructorOptions[] = [
    { label: barWin?.isVisible() ? '隐藏浮条' : '显示浮条', click: () => toggleBar() },
    ...(shortcutRegistered
      ? []
      : [{ label: `快捷键 ${configuredShortcut} 被占用`, enabled: false } as MenuItemConstructorOptions]),
    { type: 'separator' },
    {
      label: '聆听',
      type: 'checkbox',
      checked: voiceOn,
      click: () => {
        brain.send({ type: 'set_config', patch: { voice: { enabled: !voiceOn } } });
      },
    },
    {
      label: '停止当前任务',
      click: () => {
        brain.send({ type: 'stop' });
      },
    },
    { type: 'separator' },
    {
      label: '设置…',
      click: () => {
        showBar();
        emitBar('ui', { command: 'open-settings' });
      },
    },
    {
      label: '历史记录',
      click: () => {
        showBar();
        emitBar('ui', { command: 'open-history' });
      },
    },
    { type: 'separator' },
    {
      label: '打开项目主页',
      click: () => {
        void shell.openExternal(GITHUB_URL);
      },
    },
    {
      label: `退出 ${BRAND_NAME}`,
      click: () => {
        handleCommand('quit', []);
      },
    },
  ];
  tray.setContextMenu(Menu.buildFromTemplate(template));
  tray.setToolTip(
    `${BRAND_NAME}${shortcutRegistered ? ` · ${currentShortcut}` : ' · 快捷键未注册'}`,
  );
}

function createTray(): void {
  try {
    let icon = nativeImage.createFromPath(resolveAsset('tray.png'));
    if (icon.isEmpty()) icon = nativeImage.createFromPath(resolveAsset('icon.png'));
    tray = new Tray(icon);
    tray.on('click', () => toggleBar());
    tray.on('double-click', () => showBar());
    refreshTrayMenu();
  } catch (err) {
    log('createTray failed:', err);
  }
}

function registerShortcut(): void {
  const candidates = [configuredShortcut, 'Ctrl+Alt+Space'];
  try {
    globalShortcut.unregisterAll();
  } catch {
    /* ignore */
  }
  let registered = false;
  let actual = configuredShortcut;
  for (const accelerator of candidates) {
    try {
      if (globalShortcut.register(accelerator, () => toggleBar())) {
        registered = true;
        actual = accelerator;
        break;
      }
    } catch {
      /* try next */
    }
  }
  shortcutRegistered = registered;
  currentShortcut = actual;
  log('shortcut:', registered ? `registered ${actual}` : 'registration failed');
  const info: ShortcutInfo = { shortcut: actual, configured: configuredShortcut, registered };
  emitBar('shortcut', info);
  refreshTrayMenu();
}

/* ------------------------------------------------------------------ */
/* Brain message handling                                              */
/* ------------------------------------------------------------------ */

function clearConfigTimer(): void {
  if (configTimer) {
    clearTimeout(configTimer);
    configTimer = null;
  }
}

function handleBrainConnected(): void {
  configReceived = false;
  clearConfigTimer();
  brain.send({ type: 'get_config' });
  // Legacy /ws backends never answer get_config: fall back to built-in defaults.
  configTimer = setTimeout(() => {
    configTimer = null;
    if (configReceived) return;
    const fallback = cloneDefaultConfig();
    fallback.appearance = { ...settings.appearance };
    if (voiceState) fallback.voice.enabled = voiceState.enabled;
    if (currentConfig) fallback.llm.apiKeySet = currentConfig.llm.apiKeySet;
    log('get_config timed out, using built-in defaults');
    applyBrainConfig(fallback, true);
  }, 800);
}

function handleBrainDisconnected(): void {
  configReceived = false;
  clearConfigTimer();
}

function applyBrainConfig(raw: unknown, synthesized = false): void {
  configReceived = true;
  clearConfigTimer();
  const cfg = normalizeConfig(raw);
  if (synthesized) {
    cfg.appearance = { ...settings.appearance };
    if (!currentConfig && !voiceState) cfg.voice.enabled = true;
  }
  currentConfig = cfg;
  if (!isSmoke) {
    const previous = { ...settings.appearance };
    const next: Appearance = { theme: cfg.appearance.theme, position: cfg.appearance.position };
    if (next.theme !== previous.theme || next.position !== previous.position) {
      settings.appearance = next;
      saveSettings();
      if (next.position !== previous.position) applyBarBounds(lastReportedHeight);
    }
    emitBar('appearance', { ...settings.appearance });
  }
  emitBar('config', { type: 'config', config: cfg });
}

function handleOverlayOp(op: OverlayOp): void {
  if (!op || typeof op !== 'object') return;
  if (op.op === 'clear') {
    overlayOps = [];
  } else {
    overlayOps.push(op);
    if (overlayOps.length > MAX_OVERLAY_OPS) overlayOps.splice(0, overlayOps.length - MAX_OVERLAY_OPS);
  }
  if (overlayWin && !overlayWin.isDestroyed() && overlayReady) {
    try {
      overlayWin.webContents.send(IPC.overlay, op);
    } catch {
      /* ignore */
    }
  }
}

function handleBrainMessage(msg: Record<string, unknown>): void {
  const type = typeof msg.type === 'string' ? msg.type : '';
  if (!type) return;
  switch (type) {
    case 'hello': {
      if (msg.config && typeof msg.config === 'object') applyBrainConfig(msg.config);
      if (isAgentState(msg.state)) {
        agentState = { state: msg.state, detail: '' };
        emitBar('state', { type: 'state', state: msg.state });
      }
      if (msg.voice && typeof msg.voice === 'object') {
        const voice = normalizeVoiceEvent(msg.voice, true);
        voiceState = voice;
        emitBar('voice', voice);
        refreshTrayMenu();
      }
      return;
    }
    case 'overlay': {
      if (msg.op && typeof msg.op === 'object') handleOverlayOp(msg.op as OverlayOp);
      return;
    }
    case 'config': {
      if (msg.config && typeof msg.config === 'object') {
        applyBrainConfig(msg.config);
      } else {
        configReceived = true;
        clearConfigTimer();
      }
      return;
    }
    case 'voice': {
      const voice = normalizeVoiceEvent(msg, voiceState?.enabled ?? true);
      voiceState = voice;
      emitBar('voice', voice);
      refreshTrayMenu();
      return;
    }
    case 'state': {
      if (isAgentState(msg.state)) {
        agentState = {
          state: msg.state,
          detail: typeof msg.detail === 'string' ? msg.detail : undefined,
        };
      }
      emitBar('state', msg);
      return;
    }
    case 'approval': {
      emitBar('approval', msg);
      if (barWin && !barWin.isDestroyed() && !barWin.isVisible()) showBar(true);
      return;
    }
    case 'transcript': {
      emitBar('transcript', msg);
      if (
        msg.role === 'assistant' &&
        msg.partial === false &&
        barWin &&
        !barWin.isDestroyed() &&
        !barWin.isVisible()
      ) {
        showBar(true);
      }
      return;
    }
    case 'error': {
      // Legacy backends answer unknown frames with `error` without a `message`.
      if (typeof msg.message !== 'string' || !msg.message) return;
      emitBar('error', msg);
      return;
    }
    default:
      emitBar(type, msg);
  }
}

/* ------------------------------------------------------------------ */
/* Commands from the renderer                                          */
/* ------------------------------------------------------------------ */

function notifyOffline(message: string): void {
  emitBar('notice', { type: 'notice', level: 'warn', message });
}

function asObject(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function sanitizePatch(input: unknown): ConfigPatch | null {
  const src = asObject(input);
  if (!src) return null;
  const patch: ConfigPatch = {};

  const llm = asObject(src.llm);
  if (llm) {
    const out: NonNullable<ConfigPatch['llm']> = {};
    if (typeof llm.baseUrl === 'string') out.baseUrl = llm.baseUrl.trim();
    if (typeof llm.model === 'string') out.model = llm.model.trim();
    if (typeof llm.apiKey === 'string') out.apiKey = llm.apiKey;
    if (typeof llm.timeoutS === 'number' && Number.isFinite(llm.timeoutS)) out.timeoutS = llm.timeoutS;
    if (Object.keys(out).length > 0) patch.llm = out;
  }

  const voice = asObject(src.voice);
  if (voice) {
    const out: NonNullable<ConfigPatch['voice']> = {};
    if (typeof voice.enabled === 'boolean') out.enabled = voice.enabled;
    if (voice.asrMode === 'local' || voice.asrMode === 'remote') out.asrMode = voice.asrMode;
    if (typeof voice.language === 'string') out.language = voice.language.trim();
    if (typeof voice.asrEndpoint === 'string') out.asrEndpoint = voice.asrEndpoint.trim();
    if (typeof voice.asrModel === 'string') out.asrModel = voice.asrModel.trim();
    if (typeof voice.asrKey === 'string') out.asrKey = voice.asrKey;
    if (Object.keys(out).length > 0) patch.voice = out;
  }

  const brainPatch = asObject(src.brain);
  if (brainPatch) {
    const out: NonNullable<ConfigPatch['brain']> = {};
    for (const key of ['screenMaxEdge', 'jpegQuality', 'maxSteps', 'inactivityLockS'] as const) {
      const value = brainPatch[key];
      if (typeof value === 'number' && Number.isFinite(value)) out[key] = value;
    }
    for (const key of ['reflection'] as const) {
      const value = brainPatch[key];
      if (typeof value === 'boolean') out[key] = value;
    }
    if (Object.keys(out).length > 0) patch.brain = out;
  }

  const appearance = asObject(src.appearance);
  if (appearance) {
    const out: NonNullable<ConfigPatch['appearance']> = {};
    if (appearance.theme === 'auto' || appearance.theme === 'dark' || appearance.theme === 'light') {
      out.theme = appearance.theme;
    }
    if (appearance.position === 'top' || appearance.position === 'bottom') out.position = appearance.position;
    if (Object.keys(out).length > 0) patch.appearance = out;
  }

  const shortcut = asObject(src.shortcut);
  if (shortcut && typeof shortcut.toggle === 'string' && shortcut.toggle.trim()) {
    patch.shortcut = { toggle: shortcut.toggle.trim() };
  }

  const overlay = asObject(src.overlay);
  if (overlay && typeof overlay.ttl === 'number' && Number.isFinite(overlay.ttl)) {
    patch.overlay = { ttl: overlay.ttl };
  }

  return Object.keys(patch).length > 0 ? patch : null;
}

function sanitizeTestPayload(input: unknown): TestLlmPayload {
  const src = asObject(input);
  const out: TestLlmPayload = {};
  if (!src) return out;
  if (typeof src.baseUrl === 'string' && src.baseUrl.trim()) out.baseUrl = src.baseUrl.trim();
  if (typeof src.model === 'string' && src.model.trim()) out.model = src.model.trim();
  if (typeof src.apiKey === 'string' && src.apiKey.trim()) out.apiKey = src.apiKey.trim();
  return out;
}

function handleCommand(name: string, args: unknown[]): void {
  switch (name) {
    case 'user_text': {
      const text = typeof args[0] === 'string' ? args[0].trim() : '';
      if (!text) return;
      if (!brain.send({ type: 'user_text', text })) notifyOffline('本地服务尚未连接，消息未发送');
      return;
    }
    case 'stop': {
      brain.send({ type: 'stop' });
      return;
    }
    case 'approval_response': {
      const id = typeof args[0] === 'string' ? args[0] : '';
      const allow = args[1] === true;
      if (!id) return;
      if (!brain.send({ type: 'approval_response', id, allow })) notifyOffline('本地服务尚未连接，无法提交确认');
      return;
    }
    case 'set_config': {
      const patch = sanitizePatch(args[0]);
      if (!patch) return;
      if (!brain.send({ type: 'set_config', patch })) notifyOffline('本地服务尚未连接，设置尚未生效');
      return;
    }
    case 'get_config': {
      if (!brain.send({ type: 'get_config' }) && currentConfig) {
        emitBar('config', { type: 'config', config: currentConfig });
      }
      return;
    }
    case 'get_history': {
      const limit =
        typeof args[0] === 'number' && Number.isFinite(args[0]) && args[0] > 0
          ? Math.min(100, Math.floor(args[0]))
          : 30;
      if (!brain.send({ type: 'get_history', limit })) notifyOffline('本地服务尚未连接，无法读取历史记录');
      return;
    }
    case 'get_history_detail': {
      const id = typeof args[0] === 'string' ? args[0] : '';
      if (!id) return;
      if (!brain.send({ type: 'get_history_detail', id })) notifyOffline('本地服务尚未连接，无法读取会话');
      return;
    }
    case 'clear_history': {
      if (!brain.send({ type: 'clear_history' })) notifyOffline('本地服务尚未连接，无法清空历史记录');
      return;
    }
    case 'get_memory': {
      if (!brain.send({ type: 'get_memory' })) notifyOffline('本地服务尚未连接，无法读取记忆');
      return;
    }
    case 'clear_memory': {
      if (!brain.send({ type: 'clear_memory' })) notifyOffline('本地服务尚未连接，无法清空记忆');
      return;
    }
    case 'delete_memory': {
      const id = typeof args[0] === 'number' && Number.isFinite(args[0]) ? args[0] : null;
      if (id === null) return;
      brain.send({ type: 'delete_memory', id });
      return;
    }
    case 'test_llm': {
      const payload = sanitizeTestPayload(args[0]);
      if (!brain.send({ type: 'test_llm', ...payload })) notifyOffline('本地服务尚未连接，无法测试连接');
      return;
    }
    case 'ping': {
      brain.send({ type: 'ping', t: Date.now() });
      return;
    }
    case 'hide_bar': {
      barWin?.hide();
      return;
    }
    case 'open_data_dir': {
      void (async () => {
        try {
          const dir = brain.dataDirectory;
          fs.mkdirSync(dir, { recursive: true });
          const error = await shell.openPath(dir);
          if (error) emitBar('notice', { type: 'notice', level: 'warn', message: `无法打开数据目录：${error}` });
        } catch (err) {
          emitBar('notice', {
            type: 'notice',
            level: 'warn',
            message: `无法打开数据目录：${err instanceof Error ? err.message : String(err)}`,
          });
        }
      })();
      return;
    }
    case 'open_external': {
      const url = typeof args[0] === 'string' ? args[0] : '';
      if (/^https?:\/\//i.test(url) && url.length <= 2048) void shell.openExternal(url);
      return;
    }
    case 'quit': {
      // Exit directly: Electron's async app.quit() path can stall on some
      // Windows hosts after the tray/window handlers run. The brain child is
      // killed synchronously (taskkill /T) before this process exits.
      quitting = true;
      allowQuit = true;
      shuttingDown = true;
      clearConfigTimer();
      log('quit: stopping brain');
      try {
        brain.killSync();
        log('quit: brain stopped');
      } catch (err) {
        log('quit: brain stop failed:', err);
      }
      // Defer the exit out of this IPC handler; calling app.exit() directly
      // inside an IPC/event dispatch can be a no-op on some Electron builds.
      // Graceful app.exit()/process.exit() have both been observed to stall
      // while Chromium tears down a packaged app with DevTools/renderers
      // attached. Use Node's immediate exit primitive after the synchronous
      // brain cleanup above so the process always ends.
      setTimeout(() => {
        log('quit: terminating');
        try {
          brain.killSync();
        } catch {
          /* ignore */
        }
        const hardExit = (process as unknown as { reallyExit?: (code: number) => never }).reallyExit;
        if (typeof hardExit === 'function') {
          hardExit.call(process, 0);
        }
        process.exit(0);
      }, 50);
      return;
    }
    default:
      log('unknown command:', name);
  }
}

/* ------------------------------------------------------------------ */
/* IPC                                                                 */
/* ------------------------------------------------------------------ */

function buildBootstrap(): BootstrapInfo {
  const version = app.getVersion();
  return {
    productVersion: PRODUCT_VERSION,
    version,
    appVersion: version,
    backend: brain.snapshot(),
    shortcut: currentShortcut,
    shortcutRegistered,
    smoke: smokeInfo,
    appearance: isSmoke ? { theme: smokeTheme, position: 'top' } : { ...settings.appearance },
    onboardingDone: isSmoke ? true : !onboardingNeeded(),
    dataDir: brain.dataDirectory,
    githubUrl: GITHUB_URL,
    config: currentConfig,
    voice: voiceState,
    agent: agentState,
    display: displayInfo(),
  };
}

function registerIpc(): void {
  ipcMain.handle(IPC.bootstrap, () => {
    const info = buildBootstrap();
    // The renderer subscribes to events only after bootstrap resolves; re-send
    // the current backend snapshot so a connection that happened in between is
    // never missed (notably in smoke mode, where the window loads very early).
    setTimeout(() => {
      for (const win of [barWin, onboardingWin]) {
        if (!win || win.isDestroyed()) continue;
        try {
          win.webContents.send(IPC.event, 'backend', brain.snapshot());
          if (currentConfig) {
            win.webContents.send(IPC.event, 'config', { type: 'config', config: currentConfig });
          }
        } catch {
          /* ignore */
        }
      }
    }, 120);
    return info;
  });

  ipcMain.on(IPC.cmd, (event, name: unknown, ...args: unknown[]) => {
    const command = typeof name === 'string' ? name : '';
    const fromBar = Boolean(barWin && !barWin.isDestroyed() && event.sender === barWin.webContents);
    const fromOnboarding = Boolean(
      onboardingWin &&
        !onboardingWin.isDestroyed() &&
        event.sender === onboardingWin.webContents &&
        ['set_config', 'test_llm', 'get_config', 'open_external', 'quit', 'ping'].includes(command),
    );
    if (!fromBar && !fromOnboarding) return;
    handleCommand(command, args);
  });

  ipcMain.on(IPC.barResize, (event, height: unknown) => {
    if (!barWin || barWin.isDestroyed() || event.sender !== barWin.webContents) return;
    if (typeof height !== 'number' || !Number.isFinite(height)) return;
    lastReportedHeight = clamp(Math.round(height), 40, 1600);
    applyBarBounds(lastReportedHeight);
  });

  ipcMain.on(IPC.barHide, (event) => {
    if (!barWin || event.sender !== barWin.webContents) return;
    barWin.hide();
  });

  ipcMain.on(IPC.openDataDir, (event) => {
    if (!barWin || event.sender !== barWin.webContents) return;
    handleCommand('open_data_dir', []);
  });

  ipcMain.on(IPC.showOnboarding, (event) => {
    if (!barWin || barWin.isDestroyed() || event.sender !== barWin.webContents) return;
    if (onboardingWin && !onboardingWin.isDestroyed()) {
      onboardingWin.show();
      onboardingWin.focus();
      return;
    }
    createOnboardingWindow(true);
  });

  ipcMain.on(IPC.onboardingDismiss, (event) => {
    if (!onboardingWin || onboardingWin.isDestroyed() || event.sender !== onboardingWin.webContents) return;
    if (onboardingNeeded()) {
      handleCommand('quit', []);
      return;
    }
    onboardingWin.close();
  });

  ipcMain.on(IPC.onboardingComplete, (event, rawPatch: unknown) => {
    if (!onboardingWin || onboardingWin.isDestroyed() || event.sender !== onboardingWin.webContents) return;
    const patch = rawPatch ? sanitizePatch(rawPatch) : null;
    settings.onboardingDone = true;
    settings.onboardingVersion = PRODUCT_VERSION;
    saveSettings();
    if (patch) brain.send({ type: 'set_config', patch });
    const win = onboardingWin;
    onboardingWin = null;
    onboardingLoaded = false;
    try {
      if (!win.isDestroyed()) win.close();
    } catch {
      /* ignore */
    }
    showBar();
  });

  ipcMain.on(IPC.openExternal, (event, url: unknown) => {
    const ok =
      (barWin && !barWin.isDestroyed() && event.sender === barWin.webContents) ||
      (onboardingWin && !onboardingWin.isDestroyed() && event.sender === onboardingWin.webContents);
    if (!ok) return;
    handleCommand('open_external', [url]);
  });

  ipcMain.on(IPC.quit, (event) => {
    const ok =
      (barWin && !barWin.isDestroyed() && event.sender === barWin.webContents) ||
      (onboardingWin && !onboardingWin.isDestroyed() && event.sender === onboardingWin.webContents);
    log('quit IPC received, authorized=', ok);
    if (!ok) return;
    handleCommand('quit', []);
  });

  ipcMain.on(IPC.overlayReady, (event) => {
    if (!overlayWin || overlayWin.isDestroyed() || event.sender !== overlayWin.webContents) return;
    overlayReady = true;
    try {
      overlayWin.webContents.send(IPC.overlaySync, overlayOps);
    } catch {
      /* ignore */
    }
    sendOverlayDisplay();
  });

  ipcMain.on(IPC.smokeReady, () => {
    smokeReadyFlag = true;
    const resolve = smokeReadyResolve;
    smokeReadyResolve = null;
    resolve?.();
  });
}

/* ------------------------------------------------------------------ */
/* Smoke mode                                                          */
/* ------------------------------------------------------------------ */

async function runSmoke(): Promise<void> {
  const target = smokeView === 'onboarding' ? onboardingWin : barWin;
  if (!isSmoke || !target || smokeRunning) return;
  smokeRunning = true;
  const payload: Record<string, unknown> = {
    ok: false,
    theme: smokeTheme,
    view: smokeView,
    version: app.getVersion(),
    productVersion: PRODUCT_VERSION,
  };
  try {
    const ready = new Promise<void>((resolve) => {
      if (smokeReadyFlag) resolve();
      else smokeReadyResolve = resolve;
    });
    const connected = await Promise.all([
      brain.waitConnected(15000),
      Promise.race([ready, sleep(10000)]),
    ]).then((results) => results[0]);
    await sleep(800);
    const image = await target.webContents.capturePage();
    const png = image.toPNG();
    if (!png || png.length === 0) throw new Error('截图失败（空白图像）');
    fs.mkdirSync(smokeDir, { recursive: true });
    const file = path.join(smokeDir, 'shot.png');
    fs.writeFileSync(file, png);
    payload.file = file;
    payload.connected = connected;
    payload.backend = brain.snapshot();
    payload.backendPid = brain.pid;
    payload.shortcut = currentShortcut;
    payload.shortcutRegistered = shortcutRegistered;
    payload.contentProtected = overlayContentProtected;
    payload.appearance = isSmoke ? { theme: smokeTheme, position: 'top' } : settings.appearance;
    payload.window = target.getBounds();
    payload.ok = true;
  } catch (err) {
    payload.error = err instanceof Error ? err.message : String(err);
    payload.connected = brain.snapshot().state === 'connected';
  }
  clearConfigTimer();
  try {
    await brain.stop();
  } catch {
    /* ignore */
  }
  // Write the result with a synchronous write so a caller reading stdout over
  // a pipe always receives the complete payload before this smoke-only process
  // exits.  Smoke mode owns the app and has already stopped the brain above.
  // Write the result with a synchronous write so a caller reading stdout over
  // a pipe always receives the complete payload before this smoke-only process
  // exits.  Smoke mode owns the app and has already stopped the brain above.
  try {
    fs.writeSync(1, `__SMOKE__${JSON.stringify(payload)}\n`);
  } catch {
    // eslint-disable-next-line no-console
    console.log(`__SMOKE__${JSON.stringify(payload)}`);
  }
  quitting = true;
  allowQuit = true;
  try {
    app.exit(0);
  } catch {
    /* ignore */
  }
}

/* ------------------------------------------------------------------ */
/* Bootstrap / lifecycle                                               */
/* ------------------------------------------------------------------ */

/**
 * Make sure the two launch points users expect exist and point at the running
 * exe: Desktop and Start Menu. This self-heals shortcuts left by a moved or
 * deleted installation directory (the v0.2.0 stale-shortcut report).
 * RESKYDIVE_SHORTCUT_ROOT redirects both into a test directory;
 * RESKYDIVE_DISABLE_SHORTCUTS=1 disables the self-heal entirely.
 */
function ensureAppShortcuts(): void {
  if (process.platform !== 'win32' || !app.isPackaged || isSmoke) return;
  if (process.env.RESKYDIVE_DISABLE_SHORTCUTS === '1') return;
  const overrideRoot = (process.env.RESKYDIVE_SHORTCUT_ROOT ?? '').trim();
  const dirs = overrideRoot
    ? [path.join(overrideRoot, 'Desktop'), path.join(overrideRoot, 'StartMenu', 'Programs')]
    : [
        app.getPath('desktop'),
        path.join(app.getPath('appData'), 'Microsoft', 'Windows', 'Start Menu', 'Programs'),
      ];
  const target = process.execPath;
  const details = {
    target,
    cwd: path.dirname(target),
    description: 'Reskydive 语音屏幕助手',
    icon: target,
    iconIndex: 0,
    appUserModelId: APP_ID,
  };
  for (const dir of dirs) {
    const link = path.join(dir, 'Reskydive.lnk');
    try {
      let valid = false;
      try {
        const existing = shell.readShortcutLink(link);
        valid =
          existing.target === target &&
          existing.icon === target &&
          existing.appUserModelId === APP_ID;
      } catch {
        valid = false;
      }
      if (valid) continue;
      fs.mkdirSync(dir, { recursive: true });
      const ok = shell.writeShortcutLink(link, fs.existsSync(link) ? 'replace' : 'create', details);
      log('shortcut:', ok ? `written ${link}` : `failed ${link}`);
    } catch (err) {
      log('shortcut error:', link, err instanceof Error ? err.message : err);
    }
  }
}

async function checkForUpdates(): Promise<void> {
  if (!app.isPackaged || isSmoke || process.env.RESKYDIVE_DISABLE_AUTO_UPDATE === '1') return;
  try {
    const { autoUpdater } = await import('electron-updater');
    autoUpdater.autoDownload = true;
    autoUpdater.autoInstallOnAppQuit = true;
    autoUpdater.on('error', (err: unknown) => {
      log('updater error:', err instanceof Error ? err.message : String(err));
    });
    autoUpdater.on('update-available', (info: { version?: string }) => log('update available:', String(info?.version ?? '')));
    autoUpdater.on('update-downloaded', (info: { version?: string }) => log('update downloaded:', String(info?.version ?? '')));
    await autoUpdater.checkForUpdatesAndNotify();
  } catch (err) {
    log('updater unavailable:', err instanceof Error ? err.message : String(err));
  }
}

async function bootstrapApp(): Promise<void> {
  settings = loadSettings();
  brain.setDataDirectory(resolveBrainDataDir());
  if (process.platform === 'win32') app.setAppUserModelId(APP_ID);
  Menu.setApplicationMenu(null);
  ensureAppShortcuts();
  registerIpc();
  registerShortcut();
  createBarWindow();
  if (!isSmoke && onboardingNeeded()) createOnboardingWindow();
  if (isSmoke && smokeView === 'onboarding') createOnboardingWindow();
  createOverlayWindow();
  createTray();
  void brain.start();
  void checkForUpdates();
  screen.on('display-metrics-changed', () => relayout());
  screen.on('display-added', () => relayout());
  screen.on('display-removed', () => relayout());
}

const gotLock = isSmoke ? true : app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    showBar();
  });
  app.on('activate', () => {
    showBar();
  });
  app.on('window-all-closed', () => {
    // Stay alive in the tray; quitting is explicit.
  });
  app.on('before-quit', () => {
    quitting = true;
    allowQuit = true;
    shuttingDown = true;
    clearConfigTimer();
  });
  app.on('will-quit', () => {
    try {
      brain.killSync();
    } catch {
      /* ignore */
    }
    try {
      globalShortcut.unregisterAll();
    } catch {
      /* ignore */
    }
  });
  void app
    .whenReady()
    .then(bootstrapApp)
    .catch((err) => {
      log('bootstrap failed:', err);
      app.exit(1);
    });
}

process.on('exit', () => {
  try {
    brain.killSync();
  } catch {
    /* ignore */
  }
});
