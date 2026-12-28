import {
  Fragment,
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type RefObject,
} from 'react';
import {
  IconArrowUp,
  IconClock,
  IconClose,
  IconHome,
  IconMinus,
  IconMoon,
  IconSettings,
  IconSun,
  Logo,
} from './icons';
import type { BackendSnapshot, TaskCreateResult, Theme, View } from './types';

interface TaskItem {
  id: string;
  text: string;
  status: string;
  createdAt: number;
}

const QUICK_COMMANDS = ['向下滚动', '新建标签页', '打开计算器', '关闭当前窗口'];

const KEY_LABELS: Record<string, string> = {
  Control: 'Ctrl',
  CommandOrControl: 'Ctrl',
  Command: '⌘',
  Super: 'Win',
  Option: 'Alt',
};

function greeting(): string {
  const hour = new Date().getHours();
  if (hour < 5) return '夜深了';
  if (hour < 12) return '早上好';
  if (hour < 18) return '下午好';
  return '晚上好';
}

function today(): string {
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      month: 'long',
      day: 'numeric',
      weekday: 'long',
    }).format(new Date());
  } catch {
    return '';
  }
}

function formatTime(ts: number): string {
  const date = new Date(ts);
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
}

function keyParts(accelerator: string): string[] {
  return accelerator.split('+').map((part) => KEY_LABELS[part] ?? part);
}

function backendLabel(state: BackendSnapshot['state']): string {
  if (state === 'connected') return '已连接';
  if (state === 'starting') return '连接中';
  return '未连接';
}

function taskStatusLabel(status: string): string {
  if (status === 'queued') return '已接收';
  if (status === 'failed') return '发送失败';
  return status;
}

export default function App() {
  const [version, setVersion] = useState('0.1.0');
  const [view, setView] = useState<View>('home');
  const [theme, setTheme] = useState<Theme>('dark');
  const [backend, setBackend] = useState<BackendSnapshot>({
    state: 'starting',
    latencyMs: null,
    port: null,
  });
  const [shortcut, setShortcut] = useState('Alt+Space');
  const [recording, setRecording] = useState(false);
  const [alwaysOnTop, setAlwaysOnTop] = useState(true);
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const toastTimer = useRef<number | null>(null);

  const notify = useCallback((message: string) => {
    setToast(message);
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 3200);
  }, []);

  useEffect(() => {
    const api = window.reskydive;
    let alive = true;
    api
      .bootstrap()
      .then((info) => {
        if (!alive) return;
        setVersion(info.version);
        setTheme(info.theme);
        setShortcut(info.shortcut);
        setAlwaysOnTop(info.alwaysOnTop);
        setBackend(info.backend);
        if (info.initialView) setView(info.initialView);
        if (!info.shortcutRegistered) {
          notify(`呼出快捷键 ${keyParts(info.shortcut).join(' + ')} 已被占用，可在设置中修改`);
        }
      })
      .catch(() => undefined);
    const offStatus = api.onBackendStatus((snapshot) => setBackend(snapshot));
    const offNavigate = api.onNavigate((next) => setView(next));
    return () => {
      alive = false;
      offStatus();
      offNavigate();
    };
  }, [notify]);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  useEffect(() => {
    if (!recording) return;
    const onKeyDown = (event: KeyboardEvent) => {
      event.preventDefault();
      event.stopPropagation();
      if (event.key === 'Escape') {
        setRecording(false);
        void window.reskydive.resumeShortcut();
        return;
      }
      if (['Control', 'Alt', 'Shift', 'Meta'].includes(event.key)) return;

      const parts: string[] = [];
      if (event.ctrlKey) parts.push('Control');
      if (event.altKey) parts.push('Alt');
      if (event.shiftKey) parts.push('Shift');
      if (event.metaKey) parts.push('Super');

      const aliases: Record<string, string> = {
        ' ': 'Space',
        ArrowUp: 'Up',
        ArrowDown: 'Down',
        ArrowLeft: 'Left',
        ArrowRight: 'Right',
        Escape: 'Esc',
        Enter: 'Return',
        Tab: 'Tab',
        Backspace: 'Backspace',
        Delete: 'Delete',
        '+': 'Plus',
      };
      let key = aliases[event.key] ?? event.key;
      if (key.length === 1) key = key.toUpperCase();

      if (/^F\d{1,2}$/.test(key)) {
        parts.push(key);
      } else {
        if (parts.length === 0) return;
        parts.push(key);
      }

      const accelerator = parts.join('+');
      setRecording(false);
      void window.reskydive.setShortcut(accelerator).then((result) => {
        if (result.ok) {
          setShortcut(result.shortcut ?? accelerator);
          notify('呼出快捷键已更新');
        } else {
          setShortcut(result.shortcut ?? shortcut);
          notify(result.error ?? '快捷键不可用');
        }
      });
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [recording, notify, shortcut]);

  const changeTheme = useCallback(
    (next: Theme) => {
      if (next === theme) return;
      setTheme(next);
      void window.reskydive.setTheme(next);
    },
    [theme],
  );

  const startRecording = useCallback(() => {
    void window.reskydive.suspendShortcut();
    setRecording(true);
  }, []);

  const changeAlwaysOnTop = useCallback((value: boolean) => {
    setAlwaysOnTop(value);
    void window.reskydive.setAlwaysOnTop(value);
  }, []);

  const send = useCallback(
    async (raw: string) => {
      const text = raw.trim();
      if (!text || sending) return;
      setSending(true);
      setInput('');
      try {
        const result: TaskCreateResult = await window.reskydive.createTask(text);
        if (result.ok && result.task) {
          const ack = result.task;
          setTasks((prev) => [
            {
              id: ack.id,
              text: ack.text || text,
              status: ack.status || 'queued',
              createdAt: ack.receivedAt || Date.now(),
            },
            ...prev,
          ]);
        } else {
          const message = result.error ?? '任务发送失败';
          setTasks((prev) => [
            { id: `local_${Date.now()}`, text, status: 'failed', createdAt: Date.now() },
            ...prev,
          ]);
          notify(message);
        }
      } catch {
        notify('任务发送失败');
      } finally {
        setSending(false);
        inputRef.current?.focus();
      }
    },
    [sending, notify],
  );

  const onComposerKeyDown = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      void send(input);
    }
  };

  return (
    <div className="app">
      <header className="titlebar">
        <div className="brand">
          <span className="brand-mark">
            <Logo size={22} />
          </span>
          <span className="brand-name">Reskydive</span>
        </div>
        <div className="drag" />
        <div className="titlebar-actions">
          <button
            className="icon-btn"
            onClick={() => changeTheme(theme === 'dark' ? 'light' : 'dark')}
            aria-label="切换主题"
            title="切换主题"
          >
            {theme === 'dark' ? <IconSun /> : <IconMoon />}
          </button>
          <span className="titlebar-sep" />
          <button
            className="icon-btn"
            onClick={() => void window.reskydive.minimize()}
            aria-label="最小化"
            title="最小化"
          >
            <IconMinus />
          </button>
          <button
            className="icon-btn close"
            onClick={() => void window.reskydive.hide()}
            aria-label="关闭到托盘"
            title="关闭到托盘"
          >
            <IconClose />
          </button>
        </div>
      </header>

      <div className="app-body">
        <aside className="sidebar">
          <nav className="nav" aria-label="主导航">
            <div className="nav-label">工作台</div>
            <button
              className={`nav-item${view === 'home' ? ' active' : ''}`}
              onClick={() => setView('home')}
            >
              <IconHome />
              <span>主页</span>
            </button>
            <button
              className={`nav-item${view === 'tasks' ? ' active' : ''}`}
              onClick={() => setView('tasks')}
            >
              <IconClock />
              <span>任务记录</span>
            </button>
            <div className="nav-spacer" />
            <button
              className={`nav-item${view === 'settings' ? ' active' : ''}`}
              onClick={() => setView('settings')}
            >
              <IconSettings />
              <span>设置</span>
            </button>
          </nav>
          <div
            className="service-card"
            title={backend.port ? `端口 ${backend.port}` : undefined}
          >
            <span className={`dot ${backend.state}`} />
            <span className="service-name">本地服务</span>
            <span className="service-value">
              {backend.state === 'connected'
                ? backend.latencyMs !== null
                  ? `${backend.latencyMs} ms`
                  : '已连接'
                : backendLabel(backend.state)}
            </span>
          </div>
        </aside>

        <main className="main">
          {view === 'home' && (
            <HomeView
              tasks={tasks}
              input={input}
              sending={sending}
              inputRef={inputRef}
              onInput={setInput}
              onSend={(text) => void send(text)}
              onKeyDown={onComposerKeyDown}
            />
          )}
          {view === 'tasks' && <TasksView tasks={tasks} />}
          {view === 'settings' && (
            <SettingsView
              theme={theme}
              onTheme={changeTheme}
              shortcut={shortcut}
              recording={recording}
              onRecord={startRecording}
              alwaysOnTop={alwaysOnTop}
              onAlwaysOnTop={changeAlwaysOnTop}
              backend={backend}
              version={version}
            />
          )}
        </main>
      </div>

      {toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}
    </div>
  );
}

function HomeView(props: {
  tasks: TaskItem[];
  input: string;
  sending: boolean;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  onInput: (value: string) => void;
  onSend: (text: string) => void;
  onKeyDown: (event: ReactKeyboardEvent<HTMLTextAreaElement>) => void;
}) {
  const { tasks, input, sending, inputRef, onInput, onSend, onKeyDown } = props;
  return (
    <div className="home">
      <div className="home-head">
        <div className="eyebrow">{today()}</div>
        <h1>{greeting()}</h1>
        <p className="lead">描述任务，Reskydive 会替你操作电脑。</p>
      </div>

      <div className="composer">
        <textarea
          ref={inputRef}
          value={input}
          onChange={(event) => onInput(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder="描述你要完成的任务"
          rows={2}
          spellCheck={false}
          autoFocus
        />
        <div className="composer-foot">
          <span className="hint">Enter 发送，Shift + Enter 换行</span>
          <button
            className="send"
            onClick={() => onSend(input)}
            disabled={sending || !input.trim()}
            aria-label="发送"
          >
            <IconArrowUp />
          </button>
        </div>
      </div>

      <div className="quick-row">
        <span className="quick-label">常用</span>
        {QUICK_COMMANDS.map((command) => (
          <button
            key={command}
            className="chip"
            onClick={() => {
              onInput(command);
              inputRef.current?.focus();
            }}
          >
            {command}
          </button>
        ))}
      </div>

      {tasks.length > 0 && (
        <div className="thread">
          <div className="thread-head">本次会话</div>
          {tasks.map((task) => (
            <div className="task-line" key={task.id}>
              <div className="task-q">{task.text}</div>
              <div className="task-meta">
                <span className={`dot ${task.status}`} />
                <span>{taskStatusLabel(task.status)}</span>
                <span className="task-time">{formatTime(task.createdAt)}</span>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function TasksView({ tasks }: { tasks: TaskItem[] }) {
  return (
    <div className="view">
      <div className="view-head">
        <h1>任务记录</h1>
      </div>
      {tasks.length === 0 ? (
        <div className="empty">
          <div className="empty-title">暂无任务</div>
          <div className="empty-sub">在主页输入指令后，记录会出现在这里</div>
        </div>
      ) : (
        <div className="task-list">
          {tasks.map((task) => (
            <div className="task-row" key={task.id}>
              <div className="task-row-main">
                <div className="task-row-text">{task.text}</div>
                <div className="task-row-meta">{formatTime(task.createdAt)}</div>
              </div>
              <span className={`status-pill ${task.status}`}>{taskStatusLabel(task.status)}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function SettingsView(props: {
  theme: Theme;
  onTheme: (theme: Theme) => void;
  shortcut: string;
  recording: boolean;
  onRecord: () => void;
  alwaysOnTop: boolean;
  onAlwaysOnTop: (value: boolean) => void;
  backend: BackendSnapshot;
  version: string;
}) {
  const {
    theme,
    onTheme,
    shortcut,
    recording,
    onRecord,
    alwaysOnTop,
    onAlwaysOnTop,
    backend,
    version,
  } = props;
  return (
    <div className="view">
      <div className="view-head">
        <h1>设置</h1>
      </div>
      <div className="settings">
        <section>
          <div className="section-title">外观</div>
          <div className="section">
            <div className="row">
              <div className="row-label">主题</div>
              <div className="segmented" role="group" aria-label="主题">
                <button
                  className={theme === 'dark' ? 'active' : ''}
                  onClick={() => onTheme('dark')}
                >
                  深色
                </button>
                <button
                  className={theme === 'light' ? 'active' : ''}
                  onClick={() => onTheme('light')}
                >
                  浅色
                </button>
              </div>
            </div>
          </div>
        </section>

        <section>
          <div className="section-title">呼出与窗口</div>
          <div className="section">
            <div className="row">
              <div className="row-label">全局呼出快捷键</div>
              <div className="row-value">
                {recording ? (
                  <span className="recording">按下组合键 · Esc 取消</span>
                ) : (
                  <button className="key-btn" onClick={onRecord} title="点击修改">
                    {keyParts(shortcut).map((part, index) => (
                      <Fragment key={`${part}-${index}`}>
                        {index > 0 && <span className="key-plus">+</span>}
                        <kbd>{part}</kbd>
                      </Fragment>
                    ))}
                  </button>
                )}
              </div>
            </div>
            <div className="row">
              <div className="row-label">窗口置顶</div>
              <button
                role="switch"
                aria-checked={alwaysOnTop}
                aria-label="窗口置顶"
                className={`switch${alwaysOnTop ? ' on' : ''}`}
                onClick={() => onAlwaysOnTop(!alwaysOnTop)}
              />
            </div>
          </div>
        </section>

        <section>
          <div className="section-title">本地服务</div>
          <div className="section">
            <div className="row">
              <div className="row-label">连接状态</div>
              <div className="row-value">
                <span className={`dot ${backend.state}`} />
                <span>{backendLabel(backend.state)}</span>
              </div>
            </div>
            <div className="row">
              <div className="row-label">心跳延迟</div>
              <div className="row-value">
                {backend.state === 'connected' && backend.latencyMs !== null
                  ? `${backend.latencyMs} ms`
                  : '—'}
              </div>
            </div>
            <div className="row">
              <div className="row-label">本地端口</div>
              <div className="row-value mono">{backend.port ?? '—'}</div>
            </div>
          </div>
        </section>

        <section>
          <div className="section-title">关于</div>
          <div className="section">
            <div className="row">
              <div className="row-label">Reskydive</div>
              <div className="row-value">版本 {version}</div>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
