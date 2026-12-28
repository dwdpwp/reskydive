import {
  app,
  BrowserWindow,
  Menu,
  Tray,
  globalShortcut,
  ipcMain,
  nativeImage,
  shell,
  type MenuItemConstructorOptions,
} from 'electron';
import { execFile, execFileSync, spawn, type ChildProcess } from 'node:child_process';
import * as fs from 'node:fs';
import * as http from 'node:http';
import * as net from 'node:net';
import * as path from 'node:path';
import WebSocket from 'ws';

type Theme = 'dark' | 'light';
type View = 'home' | 'tasks' | 'settings';
type BackendState = 'starting' | 'connected' | 'disconnected';

interface AppConfig {
  theme: Theme;
  shortcut: string;
  alwaysOnTop: boolean;
}

interface BackendSnapshot {
  state: BackendState;
  latencyMs: number | null;
  port: number | null;
}

interface TaskAck {
  id: string;
  epoch: number | null;
  status: string;
  text: string;
  receivedAt: number;
}

interface TaskCreateResult {
  ok: boolean;
  task?: TaskAck;
  error?: string;
}

interface ShortcutResult {
  ok: boolean;
  shortcut: string;
  error?: string;
}

const APP_NAME = 'Reskydive';
const APP_ID = 'com.reskydive.desktop';
const DEFAULT_CONFIG: AppConfig = { theme: 'dark', shortcut: 'Alt+Space', alwaysOnTop: true };
const WINDOW_BG: Record<Theme, string> = { dark: '#111315', light: '#F6F7F8' };
const isSmoke = Boolean(process.env.RESKYDIVE_SMOKE_DIR);
const smokeTheme: Theme = process.env.RESKYDIVE_SMOKE_THEME === 'light' ? 'light' : 'dark';
const smokeView: View =
  process.env.RESKYDIVE_SMOKE_VIEW === 'settings'
    ? 'settings'
    : process.env.RESKYDIVE_SMOKE_VIEW === 'tasks'
      ? 'tasks'
      : 'home';
const devServerUrl = process.env.VITE_DEV_SERVER_URL;

app.setName(APP_NAME);

if (process.platform === 'win32') {
  app.commandLine.appendSwitch('proxy-bypass-list', '127.0.0.1;localhost;::1');
}
app.commandLine.appendSwitch('disable-features', 'HardwareMediaKeyHandling');

function log(...args: unknown[]): void {
  console.log('[reskydive]', ...args);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/* ------------------------------------------------------------------ */
/* Configuration                                                       */
/* ------------------------------------------------------------------ */

let config: AppConfig = { ...DEFAULT_CONFIG };
let configLoaded = false;

function configFile(): string {
  return path.join(app.getPath('userData'), 'config.json');
}

function loadConfig(): AppConfig {
  if (configLoaded) return config;
  configLoaded = true;
  try {
    const raw = JSON.parse(fs.readFileSync(configFile(), 'utf-8'));
    config = {
      theme: raw.theme === 'light' ? 'light' : 'dark',
      shortcut: typeof raw.shortcut === 'string' && raw.shortcut ? raw.shortcut : DEFAULT_CONFIG.shortcut,
      alwaysOnTop: raw.alwaysOnTop !== false,
    };
  } catch {
    config = { ...DEFAULT_CONFIG };
  }
  return config;
}

function persistConfig(): void {
  if (isSmoke) return;
  try {
    fs.mkdirSync(path.dirname(configFile()), { recursive: true });
    fs.writeFileSync(configFile(), JSON.stringify(config, null, 2), 'utf-8');
  } catch (err) {
    log('failed to save config', err instanceof Error ? err.message : err);
  }
}

/* ------------------------------------------------------------------ */
/* Local brain service (Python)                                        */
/* ------------------------------------------------------------------ */

function appendNoProxy(value: string | undefined): string {
  const items = new Set(
    (value ?? '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
  );
  items.add('127.0.0.1');
  items.add('localhost');
  items.add('::1');
  return [...items].join(',');
}

function getFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const address = server.address();
      const port = typeof address === 'object' && address ? address.port : 0;
      server.close(() => (port ? resolve(port) : reject(new Error('no free port'))));
    });
  });
}

function checkHealth(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path: '/health', timeout: 600 }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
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
    const exe = path.join(
      process.resourcesPath,
      'brain',
      process.platform === 'win32' ? 'reskydive-brain.exe' : 'reskydive-brain',
    );
    if (!fs.existsSync(exe)) throw new Error('内置本地服务缺失，请重新安装 Reskydive');
    return { command: exe, args: [], cwd: path.dirname(exe) };
  }
  const backendDir = path.join(app.getAppPath(), 'backend');
  const venvPython =
    process.platform === 'win32'
      ? path.join(backendDir, '.venv', 'Scripts', 'python.exe')
      : path.join(backendDir, '.venv', 'bin', 'python');
  const command = fs.existsSync(venvPython)
    ? venvPython
    : process.platform === 'win32'
      ? 'python'
      : 'python3';
  return { command, args: ['-m', 'app.server'], cwd: backendDir };
}

class BrainService {
  private proc: ChildProcess | null = null;
  private ws: WebSocket | null = null;
  private port = 0;
  private state: BackendState = 'starting';
  private latencyMs: number | null = null;
  private stopping = false;
  private restarts = 0;
  private epoch = 1;
  private pingTimer: NodeJS.Timeout | null = null;
  private connectTimer: NodeJS.Timeout | null = null;
  private restartTimer: NodeJS.Timeout | null = null;
  private logStream: fs.WriteStream | null = null;
  private connectedWaiters: Array<() => void> = [];
  private pendingTasks = new Map<string, (result: TaskCreateResult) => void>();
  private readonly onStatus: (snapshot: BackendSnapshot) => void;

  constructor(onStatus: (snapshot: BackendSnapshot) => void) {
    this.onStatus = onStatus;
  }

  get pid(): number | null {
    return this.proc?.pid ?? null;
  }

  snapshot(): BackendSnapshot {
    return { state: this.state, latencyMs: this.latencyMs, port: this.port || null };
  }

  private emit(): void {
    this.onStatus(this.snapshot());
  }

  private setState(state: BackendState): void {
    if (state !== 'connected') this.latencyMs = null;
    this.state = state;
    this.emit();
  }

  async start(): Promise<void> {
    this.stopping = false;
    try {
      this.port = await getFreePort();
      const launch = resolveBrain();
      const env = {
        ...process.env,
        PYTHONUNBUFFERED: '1',
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
        NO_PROXY: appendNoProxy(process.env.NO_PROXY),
        no_proxy: appendNoProxy(process.env.no_proxy),
      };
      this.openLog();
      log(`launching brain: ${launch.command} ${launch.args.join(' ')} --port ${this.port}`);
      const child = spawn(
        launch.command,
        [...launch.args, '--port', String(this.port), '--parent-pid', String(process.pid)],
        { cwd: launch.cwd, env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true },
      );
      this.proc = child;
      child.stdout?.on('data', (chunk: Buffer) => this.writeLog('[brain]', chunk));
      child.stderr?.on('data', (chunk: Buffer) => this.writeLog('[brain:err]', chunk));
      child.on('error', (err) => {
        this.writeLog('[brain]', `spawn error: ${err.message}`);
        this.setState('disconnected');
      });
      child.on('exit', (code, signal) => {
        this.writeLog('[brain]', `process exited code=${code} signal=${signal}`);
        if (this.proc === child) this.proc = null;
        this.stopPing();
        this.clearConnectTimer();
        if (this.ws) {
          try {
            this.ws.removeAllListeners();
            this.ws.terminate();
          } catch {
            /* ignore */
          }
          this.ws = null;
        }
        this.setState('disconnected');
        this.failPending('本地服务已停止');
        if (!this.stopping) this.scheduleRestart();
      });

      const deadline = Date.now() + 20000;
      let healthy = false;
      while (Date.now() < deadline) {
        if (this.stopping) return;
        if (child.exitCode !== null) throw new Error('本地服务启动失败');
        if (await checkHealth(this.port)) {
          healthy = true;
          break;
        }
        await sleep(160);
      }
      if (!healthy) throw new Error('本地服务启动超时');
      if (this.stopping) return;
      this.connectWs();
    } catch (err) {
      log('brain start failed:', err instanceof Error ? err.message : err);
      this.setState('disconnected');
      if (!this.stopping) this.scheduleRestart();
    }
  }

  private connectWs(): void {
    if (this.stopping || !this.port) return;
    if (this.ws) {
      try {
        this.ws.removeAllListeners();
        this.ws.terminate();
      } catch {
        /* ignore */
      }
    }
    const ws = new WebSocket(`ws://127.0.0.1:${this.port}/ws`, { handshakeTimeout: 4000 });
    this.ws = ws;

    ws.on('open', () => {
      if (this.ws !== ws) return;
      this.restarts = 0;
      this.setState('connected');
      this.startPing();
      for (const waiter of this.connectedWaiters.splice(0)) waiter();
      log('brain connected', `port=${this.port}`);
    });

    ws.on('message', (data) => {
      if (this.ws !== ws) return;
      try {
        const msg = JSON.parse(data.toString()) as Record<string, unknown>;
        if (msg.type === 'pong') {
          const sentAt = typeof msg.t === 'number' ? msg.t : Date.now();
          this.latencyMs = Math.max(0, Math.round(Date.now() - sentAt));
          this.emit();
        } else if (msg.type === 'hello') {
          log(`brain hello pid=${String(msg.pid)} version=${String(msg.version)}`);
        } else if (msg.type === 'task.ack' && typeof msg.id === 'string') {
          const resolver = this.pendingTasks.get(msg.id);
          if (resolver) {
            this.pendingTasks.delete(msg.id);
            resolver({ ok: true, task: msg as unknown as TaskAck });
          }
        }
      } catch {
        /* ignore malformed frames */
      }
    });

    ws.on('close', () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.stopPing();
      if (this.state === 'connected') this.setState('disconnected');
      if (!this.stopping) this.scheduleReconnect();
    });

    ws.on('error', () => {
      /* close event follows */
    });
  }

  private startPing(): void {
    this.stopPing();
    const ping = () => {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        try {
          this.ws.send(JSON.stringify({ type: 'ping', t: Date.now() }));
        } catch {
          /* ignore */
        }
      }
    };
    ping();
    this.pingTimer = setInterval(ping, 2000);
  }

  private stopPing(): void {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private clearConnectTimer(): void {
    if (this.connectTimer) {
      clearTimeout(this.connectTimer);
      this.connectTimer = null;
    }
  }

  private clearRestartTimer(): void {
    if (this.restartTimer) {
      clearTimeout(this.restartTimer);
      this.restartTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (this.connectTimer || this.stopping) return;
    this.connectTimer = setTimeout(async () => {
      this.connectTimer = null;
      if (this.stopping || !this.proc || this.proc.exitCode !== null) return;
      if (await checkHealth(this.port)) this.connectWs();
      else this.scheduleReconnect();
    }, 1200);
  }

  private scheduleRestart(): void {
    if (this.restartTimer || this.stopping) return;
    if (this.restarts >= 3) {
      this.setState('disconnected');
      log('brain restart limit reached');
      return;
    }
    const delay = 1500 * (this.restarts + 1);
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null;
      this.restarts += 1;
      void this.start();
    }, delay);
  }

  private failPending(message: string): void {
    const pending = [...this.pendingTasks.values()];
    this.pendingTasks.clear();
    for (const resolve of pending) resolve({ ok: false, error: message });
  }

  waitConnected(timeoutMs: number): Promise<boolean> {
    if (this.state === 'connected') return Promise.resolve(true);
    return new Promise((resolve) => {
      const timer = setTimeout(() => resolve(false), timeoutMs);
      this.connectedWaiters.push(() => {
        clearTimeout(timer);
        resolve(true);
      });
    });
  }

  async sendTask(text: string): Promise<TaskCreateResult> {
    if (this.state !== 'connected' || !this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return { ok: false, error: '本地服务未连接，任务未发送' };
    }
    const id = `t_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
    return await new Promise<TaskCreateResult>((resolve) => {
      const timer = setTimeout(() => {
        this.pendingTasks.delete(id);
        resolve({ ok: false, error: '本地服务响应超时' });
      }, 5000);
      this.pendingTasks.set(id, (result) => {
        clearTimeout(timer);
        resolve(result);
      });
      try {
        this.ws!.send(JSON.stringify({ type: 'task.create', id, epoch: this.epoch, text }));
      } catch {
        clearTimeout(timer);
        this.pendingTasks.delete(id);
        resolve({ ok: false, error: '任务发送失败' });
      }
    });
  }

  async stop(): Promise<void> {
    this.stopping = true;
    this.stopPing();
    this.clearConnectTimer();
    this.clearRestartTimer();
    this.failPending('应用正在退出');
    if (this.ws) {
      try {
        this.ws.removeAllListeners();
        this.ws.terminate();
      } catch {
        /* ignore */
      }
      this.ws = null;
    }
    const child = this.proc;
    this.proc = null;
    if (child && child.exitCode === null && child.pid) {
      if (process.platform === 'win32') {
        const exited = new Promise<void>((resolve) => {
          const timer = setTimeout(resolve, 3000);
          child.once('exit', () => {
            clearTimeout(timer);
            resolve();
          });
        });
        await new Promise<void>((resolve) => {
          execFile('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true }, () => resolve());
        });
        await exited;
      } else {
        child.kill('SIGTERM');
        await sleep(300);
        if (child.exitCode === null) child.kill('SIGKILL');
      }
    }
    if (this.logStream) {
      try {
        this.logStream.end();
      } catch {
        /* ignore */
      }
      this.logStream = null;
    }
  }

  killSync(): void {
    const child = this.proc;
    if (!child?.pid || child.exitCode !== null) return;
    try {
      if (process.platform === 'win32') {
        execFileSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], {
          windowsHide: true,
          stdio: 'ignore',
        });
      } else {
        child.kill('SIGKILL');
      }
    } catch {
      /* ignore */
    }
  }

  private openLog(): void {
    if (this.logStream) return;
    try {
      const dir = path.join(app.getPath('userData'), 'logs');
      fs.mkdirSync(dir, { recursive: true });
      this.logStream = fs.createWriteStream(path.join(dir, 'brain.log'), { flags: 'a' });
    } catch {
      this.logStream = null;
    }
  }

  private writeLog(prefix: string, chunk: Buffer | string): void {
    const text = chunk.toString();
    for (const line of text.split(/\r?\n/)) {
      if (!line.trim()) continue;
      log(prefix, line);
      try {
        this.logStream?.write(`${new Date().toISOString()} ${prefix} ${line}\n`);
      } catch {
        /* ignore */
      }
    }
  }
}

function onBrainStatus(snapshot: BackendSnapshot): void {
  if (win && !win.isDestroyed()) win.webContents.send('backend:status', snapshot);
}

const brain = new BrainService(onBrainStatus);

/* ------------------------------------------------------------------ */
/* Window, tray, shortcuts                                             */
/* ------------------------------------------------------------------ */

let win: BrowserWindow | null = null;
let tray: Tray | null = null;
let quitting = false;
let allowQuit = false;
let shuttingDown = false;
let shortcutRegistered = false;

function resolveAsset(...segments: string[]): string {
  return path.join(app.getAppPath(), 'assets', ...segments);
}

function showMain(): void {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function toggleMain(): void {
  if (!win) return;
  if (win.isMinimized()) {
    showMain();
    return;
  }
  if (win.isVisible() && win.isFocused()) {
    win.hide();
    return;
  }
  if (win.isVisible()) {
    win.focus();
    return;
  }
  showMain();
}

function toggleFromTray(): void {
  if (!win) return;
  if (win.isVisible() && !win.isMinimized()) win.hide();
  else showMain();
}

function registerShortcut(accel: string): ShortcutResult {
  const fail = (error: string): ShortcutResult => {
    try {
      globalShortcut.unregisterAll();
      shortcutRegistered = globalShortcut.register(config.shortcut, () => toggleMain());
    } catch {
      shortcutRegistered = false;
    }
    return { ok: false, shortcut: config.shortcut, error };
  };
  if (typeof accel !== 'string' || accel.length < 2 || accel.length > 60 || /\s/.test(accel)) {
    return fail('不支持的快捷键组合');
  }
  try {
    globalShortcut.unregisterAll();
    const ok = globalShortcut.register(accel, () => toggleMain());
    if (!ok) return fail('该快捷键已被系统或其他应用占用');
    config.shortcut = accel;
    shortcutRegistered = true;
    persistConfig();
    return { ok: true, shortcut: accel };
  } catch {
    return fail('不支持的快捷键组合');
  }
}

function installMenu(): void {
  const template: MenuItemConstructorOptions[] = [
    {
      label: '编辑',
      submenu: [
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut' },
        { role: 'copy' },
        { role: 'paste' },
        { role: 'selectAll' },
      ],
    },
    {
      label: '窗口',
      submenu: [{ role: 'minimize' }, { role: 'close' }],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function createWindow(): void {
  const dark = (isSmoke ? smokeTheme : config.theme) !== 'light';
  win = new BrowserWindow({
    width: 1000,
    height: 680,
    minWidth: 860,
    minHeight: 560,
    show: false,
    frame: false,
    backgroundColor: dark ? WINDOW_BG.dark : WINDOW_BG.light,
    title: APP_NAME,
    icon: resolveAsset('icon.png'),
    alwaysOnTop: config.alwaysOnTop,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });

  if (!isSmoke) win.setContentProtection(true);

  win.once('ready-to-show', () => win?.show());

  win.on('close', (event) => {
    if (!quitting) {
      event.preventDefault();
      win?.hide();
    }
  });

  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://')) void shell.openExternal(url);
    return { action: 'deny' };
  });

  if (isSmoke) {
    win.webContents.once('did-finish-load', () => {
      void runSmoke();
    });
  }

  if (devServerUrl) void win.loadURL(devServerUrl);
  else void win.loadFile(path.join(app.getAppPath(), 'dist', 'index.html'));
}

function createTray(): void {
  let icon = nativeImage.createFromPath(resolveAsset('tray.png'));
  if (icon.isEmpty()) icon = nativeImage.createFromPath(resolveAsset('icon.png'));
  tray = new Tray(icon);
  tray.setToolTip(APP_NAME);
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: '显示主窗口', click: () => showMain() },
      { type: 'separator' },
      {
        label: '设置',
        click: () => {
          showMain();
          win?.webContents.send('navigate', 'settings' as View);
        },
      },
      { type: 'separator' },
      {
        label: '退出 Reskydive',
        click: () => {
          quitting = true;
          app.quit();
        },
      },
    ]),
  );
  tray.on('click', () => toggleFromTray());
  tray.on('double-click', () => showMain());
}

async function runSmoke(): Promise<void> {
  if (!win) return;
  const dir = process.env.RESKYDIVE_SMOKE_DIR as string;
  const payload: Record<string, unknown> = {
    ok: false,
    theme: smokeTheme,
    view: smokeView,
    version: app.getVersion(),
  };
  try {
    const connected = await brain.waitConnected(12000);
    await sleep(1100);
    const image = await win.webContents.capturePage();
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, 'shot.png');
    fs.writeFileSync(file, image.toPNG());
    payload.ok = true;
    payload.file = file;
    payload.connected = connected;
    payload.backend = brain.snapshot();
    payload.backendPid = brain.pid;
    payload.shortcut = config.shortcut;
    payload.shortcutRegistered = shortcutRegistered;
    payload.contentProtected = !isSmoke;
  } catch (err) {
    payload.error = err instanceof Error ? err.message : String(err);
  }
  console.log('__SMOKE__' + JSON.stringify(payload));
  quitting = true;
  app.quit();
}

/* ------------------------------------------------------------------ */
/* IPC                                                                 */
/* ------------------------------------------------------------------ */

function registerIpc(): void {
  ipcMain.handle('app:bootstrap', () => ({
    version: app.getVersion(),
    platform: process.platform,
    packaged: app.isPackaged,
    theme: isSmoke ? smokeTheme : config.theme,
    shortcut: config.shortcut,
    shortcutRegistered,
    alwaysOnTop: config.alwaysOnTop,
    initialView: isSmoke ? smokeView : null,
    backend: brain.snapshot(),
  }));

  ipcMain.handle('theme:set', (_event, theme: unknown) => {
    const next: Theme = theme === 'light' ? 'light' : 'dark';
    if (config.theme !== next) {
      config.theme = next;
      persistConfig();
    }
    if (win && !win.isDestroyed()) win.setBackgroundColor(WINDOW_BG[next]);
    return { ok: true, theme: next };
  });

  ipcMain.handle('shortcut:set', (_event, accel: unknown) => {
    return registerShortcut(typeof accel === 'string' ? accel : '');
  });

  ipcMain.handle('shortcut:suspend', () => {
    try {
      globalShortcut.unregisterAll();
    } catch {
      /* ignore */
    }
    shortcutRegistered = false;
    return { ok: true };
  });

  ipcMain.handle('shortcut:resume', () => {
    const result = registerShortcut(config.shortcut);
    return { ok: result.ok, shortcut: result.shortcut };
  });

  ipcMain.handle('window:always-on-top', (_event, value: unknown) => {
    const on = value === true;
    config.alwaysOnTop = on;
    persistConfig();
    if (win && !win.isDestroyed()) win.setAlwaysOnTop(on);
    return { ok: true, alwaysOnTop: on };
  });

  ipcMain.handle('window:minimize', () => {
    win?.minimize();
  });

  ipcMain.handle('window:hide', () => {
    win?.hide();
  });

  ipcMain.handle('window:quit', () => {
    quitting = true;
    app.quit();
  });

  ipcMain.handle('task:create', async (_event, text: unknown) => {
    if (typeof text !== 'string' || !text.trim()) return { ok: false, error: '任务内容为空' };
    return await brain.sendTask(text.trim());
  });
}

/* ------------------------------------------------------------------ */
/* App lifecycle                                                       */
/* ------------------------------------------------------------------ */

async function bootstrap(): Promise<void> {
  loadConfig();
  if (process.platform === 'win32') app.setAppUserModelId(APP_ID);
  installMenu();
  registerIpc();
  registerShortcut(config.shortcut);
  createWindow();
  createTray();
  void brain.start();
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => showMain());

  app.whenReady().then(() => {
    void bootstrap();
  });

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
    else showMain();
  });

  app.on('before-quit', (event) => {
    if (allowQuit) return;
    event.preventDefault();
    if (shuttingDown) return;
    shuttingDown = true;
    void (async () => {
      try {
        globalShortcut.unregisterAll();
      } catch {
        /* ignore */
      }
      try {
        await brain.stop();
      } catch {
        /* ignore */
      }
      try {
        tray?.destroy();
      } catch {
        /* ignore */
      }
      allowQuit = true;
      app.quit();
    })();
  });

  app.on('window-all-closed', () => {
    if (quitting) app.quit();
  });

  process.on('exit', () => brain.killSync());
}
