/**
 * Reskydive voice pill (main bar window).
 *
 * One glass pill that morphs into sheets (reply / approval / settings) inside
 * the same 400px-wide transparent window. The renderer measures its own
 * height and asks the main process to resize the window accordingly.
 */
import './styles.css';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type MouseEvent as ReactMouseEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
  type CSSProperties,
} from 'react';
import {
  GITHUB_URL,
  PRODUCT_VERSION,
  cloneDefaultConfig,
  normalizeConfig,
  normalizeVoiceEvent,
  type ActionEvent,
  type AgentState,
  type Appearance,
  type ApprovalEvent,
  type BackendSnapshot,
  type BootstrapInfo,
  type ChatMessage,
  type ConfigPatch,
  type HistoryDetailEvent,
  type ImportResultEvent,
  type Notice,
  type Panel,
  type PublicConfig,
  type ReskydiveApi,
  type SettingsPage,
  type ShortcutInfo,
  type StateEvent,
  type TestLlmPayload,
  type TestResultEvent,
  type TranscriptEvent,
  type UiCommand,
  type Unsubscribe,
} from './types';
import { defaultVoice, verbLabel, compactCommand, type VoiceEvent } from './types';
import { SettingsSheet, type SettingsHistoryState, type SettingsMemoryState } from './Settings';
import { getSmokeDemo } from './smoke';
import { audioBus } from './audioBus';
import { Logo, Spinner } from './ui';
import {
  IconClose,
  IconGear,
  IconMic,
  IconMicOff,
  IconPower,
  IconSend,
  IconShield,
  IconStop,
  IconWarn,
} from './icons';

const api: ReskydiveApi = window.reskydive;

interface AgentSnapshot {
  state: AgentState;
  detail: string;
}

const EMPTY_HISTORY: SettingsHistoryState = {
  items: null,
  loading: false,
  error: null,
  detail: null,
  detailLoading: false,
  detailError: null,
};

const EMPTY_MEMORY: SettingsMemoryState = { items: null, loading: false, error: null };

const SETUP_PROMPTS = [
  '帮我把桌面上的会议纪要整理成三条要点',
  '看看我现在屏幕上的这个报错是什么意思',
];

function initialPanelFor(config: { llm: { apiKeySet: boolean } }): Panel {
  if (!config.llm.apiKeySet) return { kind: 'settings', stack: ['ai'], setup: true };
  return { kind: 'none' };
}

function dedupeMessages(list: ChatMessage[], incoming: TranscriptEvent): ChatMessage[] {
  const next: ChatMessage = {
    id: incoming.id,
    role: incoming.role,
    text: incoming.text,
    partial: incoming.partial,
    ts: incoming.ts ?? Date.now(),
  };
  const byId = list.findIndex((m) => m.id === incoming.id);
  if (byId >= 0) {
    const copy = list.slice();
    copy[byId] = next;
    return copy;
  }
  if (incoming.role === 'user') {
    const localIdx = list.findIndex((m) => m.local && m.role === 'user' && m.text === incoming.text);
    if (localIdx >= 0) {
      const copy = list.slice();
      copy[localIdx] = next;
      return copy;
    }
  }
  return [...list, next];
}

/** Optimistic merge of a config patch, so settings reflect changes before the backend replies. */
function applyConfigPatch(config: PublicConfig, patch: ConfigPatch): PublicConfig {
  const next = JSON.parse(JSON.stringify(config)) as PublicConfig;
  if (patch.llm) {
    if (typeof patch.llm.baseUrl === 'string') next.llm.baseUrl = patch.llm.baseUrl;
    if (typeof patch.llm.model === 'string') next.llm.model = patch.llm.model;
    if (typeof patch.llm.timeoutS === 'number') next.llm.timeoutS = patch.llm.timeoutS;
    if (typeof patch.llm.apiKey === 'string' && patch.llm.apiKey.length > 0) next.llm.apiKeySet = true;
  }
  if (patch.voice) {
    if (typeof patch.voice.enabled === 'boolean') next.voice.enabled = patch.voice.enabled;
    if (patch.voice.asrMode) next.voice.asrMode = patch.voice.asrMode;
    if (typeof patch.voice.language === 'string') next.voice.language = patch.voice.language;
    if (typeof patch.voice.asrEndpoint === 'string') next.voice.asrEndpoint = patch.voice.asrEndpoint;
    if (typeof patch.voice.asrModel === 'string') next.voice.asrModel = patch.voice.asrModel;
    if (typeof patch.voice.asrKey === 'string' && patch.voice.asrKey.length > 0) next.voice.asrKeySet = true;
  }
  if (patch.brain) Object.assign(next.brain, patch.brain);
  if (patch.appearance) {
    if (patch.appearance.theme) next.appearance.theme = patch.appearance.theme;
    if (patch.appearance.position) next.appearance.position = patch.appearance.position;
  }
  if (patch.shortcut) Object.assign(next.shortcut, patch.shortcut);
  if (patch.overlay) Object.assign(next.overlay, patch.overlay);
  return next;
}

function useAudioLevel(): number {
  const snap = useSyncExternalStore(audioBus.subscribe, audioBus.getSnapshot, audioBus.getSnapshot);
  const [shown, setShown] = useState(0);
  useEffect(() => {
    if (snap.at === 0) {
      setShown(0);
      return;
    }
    if (Date.now() - snap.at > 1200) return;
    setShown(snap.level);
  }, [snap]);
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (Date.now() - audioBus.getSnapshot().at > 1200) setShown(0);
    }, 400);
    return () => window.clearInterval(timer);
  }, []);
  return shown;
}

function Waveform({ active = true }: { active?: boolean }) {
  const level = useAudioLevel();
  const amp = Math.min(1, 0.55 + level * 1.4);
  return (
    <span
      className={`rd-wave${active ? '' : ' is-idle'}`}
      style={{ '--rd-amp': String(amp) } as CSSProperties}
      aria-hidden="true"
    >
      {Array.from({ length: 7 }, (_, i) => (
        <span key={i} style={{ animationDelay: `${(i % 5) * 110}ms` }} />
      ))}
    </span>
  );
}

function IconButton(props: {
  label: string;
  title?: string;
  className?: string;
  disabled?: boolean;
  onClick: () => void;
  children: ReactNode;
  dataState?: string;
}) {
  return (
    <button
      type="button"
      className={`rd-icon-btn${props.className ? ` ${props.className}` : ''}`}
      aria-label={props.label}
      title={props.title ?? props.label}
      disabled={props.disabled}
      onClick={props.onClick}
      data-state={props.dataState}
    >
      {props.children}
    </button>
  );
}

function MicButton(props: { voice: VoiceEvent; onToggle: () => void }) {
  const { voice } = props;
  const state = !voice.enabled ? 'off' : voice.error ? 'error' : voice.asrReady ? 'ready' : 'loading';
  let title: string;
  if (!voice.enabled) title = '语音已关闭，点击开启';
  else if (voice.error) title = `语音不可用：${voice.error}`;
  else if (voice.downloading) title = `语音模型下载中 ${Math.round(voice.downloading.progress * 100)}%`;
  else if (voice.asrReady) title = '语音已开启，点击关闭';
  else title = '语音模型加载中…';
  return (
    <IconButton
      label={!voice.enabled ? '开启语音' : '关闭语音'}
      title={title}
      className="rd-mic-btn"
      onClick={props.onToggle}
      dataState={state}
    >
      {state === 'off' ? <IconMicOff size={17} /> : <IconMic size={17} />}
      <span className="rd-mic-dot" aria-hidden="true" />
    </IconButton>
  );
}

function StopButton(props: { onClick: () => void; label?: string }) {
  return (
    <button
      type="button"
      className="rd-stop-btn"
      onClick={props.onClick}
      aria-label={props.label ?? '停止'}
      title={props.label ?? '停止（Esc）'}
    >
      <IconStop size={13} />
    </button>
  );
}

/* ------------------------------------------------------------------ */
/* Bar                                                                 */
/* ------------------------------------------------------------------ */

export default function Bar() {
  const [productVersion, setProductVersion] = useState(PRODUCT_VERSION);
  const [version, setVersion] = useState('');
  const [dataDir, setDataDir] = useState('');
  const [githubUrl, setGithubUrl] = useState(GITHUB_URL);
  const [backend, setBackend] = useState<BackendSnapshot>({ state: 'starting', latencyMs: null, port: null });
  const [shortcut, setShortcut] = useState<ShortcutInfo>({ shortcut: 'Alt+Space', configured: 'Alt+Space', registered: true });
  const [appearance, setAppearance] = useState<Appearance>({ theme: 'dark', position: 'top' });
  const [preview, setPreview] = useState<Appearance | null>(null);
  const [config, setConfig] = useState(() => cloneDefaultConfig());
  const [voice, setVoice] = useState<VoiceEvent>(() => defaultVoice());
  const [agent, setAgent] = useState<AgentSnapshot>({ state: 'idle', detail: '' });
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [lastAction, setLastAction] = useState<ActionEvent | null>(null);
  const [approval, setApproval] = useState<ApprovalEvent | null>(null);
  const [panel, setPanel] = useState<Panel>({ kind: 'none' });
  const [input, setInput] = useState('');
  const [notices, setNotices] = useState<Notice[]>([]);
  const [history, setHistory] = useState<SettingsHistoryState>(EMPTY_HISTORY);
  const [memory, setMemory] = useState<SettingsMemoryState>(EMPTY_MEMORY);
  const [testResult, setTestResult] = useState<TestResultEvent | null>(null);
  const [importResult, setImportResult] = useState<ImportResultEvent | null>(null);
  const [smokeView, setSmokeView] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const [configKnown, setConfigKnown] = useState(false);

  const stageRef = useRef<HTMLDivElement | null>(null);
  const replyScrollRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const composingRef = useRef(false);
  const noticeSeq = useRef(0);
  const noticeTimers = useRef<number[]>([]);
  const localMsgSeq = useRef(0);
  const userAskedRef = useRef(false);
  const panelRef = useRef<Panel>(panel);
  const agentRef = useRef<AgentSnapshot>(agent);
  const approvalRef = useRef<ApprovalEvent | null>(approval);
  const backendRef = useRef<BackendSnapshot>(backend);
  const historyRef = useRef<SettingsHistoryState>(history);
  const memoryRef = useRef<SettingsMemoryState>(memory);
  const setupShownRef = useRef(false);
  const smokeRef = useRef<string | null>(null);
  const loadedRef = useRef(false);
  const voiceRef = useRef<VoiceEvent>(voice);

  panelRef.current = panel;
  agentRef.current = agent;
  approvalRef.current = approval;
  backendRef.current = backend;
  historyRef.current = history;
  memoryRef.current = memory;
  smokeRef.current = smokeView;
  voiceRef.current = voice;

  const pushNotice = useCallback((level: Notice['level'], message: string) => {
    if (!message) return;
    const id = ++noticeSeq.current;
    setNotices((prev) => [...prev.slice(-2), { id, level, message }]);
    const timer = window.setTimeout(() => {
      setNotices((prev) => prev.filter((n) => n.id !== id));
    }, 4800);
    noticeTimers.current.push(timer);
  }, []);

  /* ---------------- menu / sheet actions ---------------- */

  const closePanel = useCallback(() => {
    setPreview(null);
    setPanel({ kind: 'none' });
  }, []);

  const openSettings = useCallback((page: SettingsPage = 'main') => {
    setPreview(null);
    setPanel({ kind: 'settings', stack: page === 'main' ? ['main'] : ['main', page] });
    if (page === 'memory' && !memoryRef.current.items && !memoryRef.current.loading) {
      memoryRef.current = { ...memoryRef.current, loading: true, error: null };
      setMemory(memoryRef.current);
      api.getMemory();
    }
    if (page === 'history' && !historyRef.current.items && !historyRef.current.loading) {
      historyRef.current = { ...historyRef.current, loading: true, error: null };
      setHistory(historyRef.current);
      api.getHistory(50);
    }
  }, []);

  const openHistory = useCallback(() => {
    openSettings('history');
  }, [openSettings]);

  const currentPage: SettingsPage | null = useMemo(() => {
    if (panel.kind !== 'settings') return null;
    return panel.stack[panel.stack.length - 1] ?? 'main';
  }, [panel]);

  const requestHistory = useCallback(() => {
    setHistory((prev) => ({ ...prev, loading: true, error: null }));
    api.getHistory(50);
    // safety: stop the spinner even if an old backend never answers
    window.setTimeout(() => {
      setHistory((prev) => (prev.loading ? { ...prev, loading: false, error: prev.items ? null : '没有收到历史记录' } : prev));
    }, 2500);
  }, []);

  const requestHistoryDetail = useCallback((id: string) => {
    setHistory((prev) => ({ ...prev, detail: null, detailError: null, detailLoading: true }));
    api.getHistoryDetail(id);
    window.setTimeout(() => {
      setHistory((prev) => (prev.detailLoading ? { ...prev, detailLoading: false, detailError: '读取会话详情超时' } : prev));
    }, 3000);
  }, []);

  const clearHistory = useCallback(() => {
    api.clearHistory();
    setHistory((prev) => ({ ...prev, items: [], detail: null, detailError: null, error: null }));
  }, []);

  const requestMemory = useCallback(() => {
    setMemory((prev) => ({ ...prev, loading: true, error: null }));
    api.getMemory();
    window.setTimeout(() => {
      setMemory((prev) => (prev.loading ? { ...prev, loading: false, error: prev.items ? null : '没有收到记忆列表' } : prev));
    }, 2500);
  }, []);

  const deleteMemory = useCallback((id: number) => {
    api.deleteMemory(id);
    setMemory((prev) => (prev.items ? { ...prev, items: prev.items.filter((m) => m.id !== id) } : prev));
  }, []);

  const clearMemory = useCallback(() => {
    api.clearMemory();
    setMemory((prev) => ({ ...prev, items: [], error: null }));
  }, []);

  const saveConfig = useCallback((patch: ConfigPatch) => {
    setConfig((prev) => applyConfigPatch(prev, patch));
    if (patch.appearance) {
      setAppearance((prev) => ({
        theme: patch.appearance?.theme ?? prev.theme,
        position: patch.appearance?.position ?? prev.position,
      }));
      setPreview(null);
    }
    api.setConfig(patch);
  }, []);

  const testLlm = useCallback((payload: TestLlmPayload) => {
    setTestResult(null);
    api.testLlm(payload);
  }, []);

  const importExternal = useCallback(() => {
    setImportResult(null);
    api.importExternal();
  }, []);

  const toggleVoice = useCallback(() => {
    setVoice((prev) => {
      const next = !prev.enabled;
      api.setConfig({ voice: { enabled: next } });
      setConfig((cfg) => ({ ...cfg, voice: { ...cfg.voice, enabled: next } }));
      return { ...prev, enabled: next };
    });
  }, []);

  const stop = useCallback(() => {
    api.stop();
  }, []);

  const respondApproval = useCallback((allow: boolean) => {
    const current = approvalRef.current;
    if (!current) {
      setPanel((p) => (p.kind === 'approval' ? { kind: 'none' } : p));
      return;
    }
    api.respondApproval(current.id, allow);
    approvalRef.current = null;
    setApproval(null);
    setPanel((p) => (p.kind === 'approval' ? { kind: 'none' } : p));
  }, []);

  const submitAsk = useCallback((text: string) => {
    const value = text.trim();
    if (!value || agentRef.current.state === 'working') return;
    localMsgSeq.current += 1;
    const local: ChatMessage = {
      id: `local-${Date.now()}-${localMsgSeq.current}`,
      role: 'user',
      text: value,
      partial: false,
      ts: Date.now(),
      local: true,
    };
    setMessages((prev) => [...prev, local]);
    userAskedRef.current = true;
    setInput('');
    setPreview(null);
    setPanel({ kind: 'reply' });
    api.sendUserText(value);
  }, []);

  const sendText = useCallback(() => {
    if (composingRef.current) return;
    const value = input.trim();
    if (!value) return;
    if (agentRef.current.state === 'working') return;
    localMsgSeq.current += 1;
    const local: ChatMessage = {
      id: `local-${Date.now()}-${localMsgSeq.current}`,
      role: 'user',
      text: value,
      partial: false,
      ts: Date.now(),
      local: true,
    };
    setMessages((prev) => [...prev, local]);
    userAskedRef.current = true;
    setInput('');
    if (panelRef.current.kind === 'settings') {
      setPreview(null);
      setPanel({ kind: 'reply' });
    }
    api.sendUserText(value);
  }, [input]);

  /* ---------------- bootstrap + backend events ---------------- */

  useEffect(() => {
    let disposed = false;
    const unsubs: Unsubscribe[] = [];

    const applyBootstrap = (info: BootstrapInfo) => {
      if (info.productVersion) setProductVersion(info.productVersion);
      if (info.version) setVersion(info.version);
      if (info.dataDir) setDataDir(info.dataDir);
      if (info.githubUrl) setGithubUrl(info.githubUrl);
      if (info.smoke) {
        // Screenshots must show the connected state; the real connection is
        // still exercised by main (payload.connected), but the visual state in
        // smoke mode is fixed so captures are deterministic.
        const fake: BackendSnapshot = { state: 'connected', latencyMs: 12, port: 53123 };
        setBackend(fake);
        backendRef.current = fake;
      } else {
        setBackend(info.backend ?? { state: 'starting', latencyMs: null, port: null });
        backendRef.current = info.backend ?? backendRef.current;
      }
      setShortcut({
        shortcut: info.shortcut || 'Alt+Space',
        configured: info.config?.shortcut?.toggle ?? 'Alt+Space',
        registered: info.shortcutRegistered,
      });
      setAppearance(info.appearance ?? { theme: 'dark', position: 'top' });

      let cfg = info.config ? normalizeConfig(info.config) : cloneDefaultConfig();
      const demo = info.smoke ? getSmokeDemo(info.smoke.view, cfg) : null;
      if (demo) {
        cfg = demo.config;
        setSmokeView(info.smoke!.view);
        smokeRef.current = info.smoke!.view;
        document.documentElement.dataset.smoke = '1';
        const rootTheme = info.smoke!.theme;
        document.documentElement.dataset.theme = rootTheme;
      } else {
        document.documentElement.dataset.theme = (info.smoke?.theme ?? info.appearance?.theme ?? cfg.appearance.theme);
      }
      setConfig(cfg);
      setVoice(info.voice ? normalizeVoiceEvent(info.voice, cfg.voice.enabled) : { ...defaultVoice(), enabled: cfg.voice.enabled, mode: cfg.voice.asrMode });
      const bootAgent: AgentSnapshot = info.agent
        ? { state: info.agent.state, detail: info.agent.detail ?? '' }
        : { state: 'idle', detail: '' };
      setAgent(bootAgent);
      if (demo) {
        setMessages(demo.messages);
        setLastAction(demo.lastAction);
        setApproval(demo.approval);
        setPanel(demo.panel);
        setHistory((prev) => ({ ...prev, items: demo.historyItems }));
        setMemory((prev) => ({ ...prev, items: demo.memoryItems }));
        setAgent({ state: demo.agent.state, detail: demo.agent.detail ?? '' });
        setupShownRef.current = true;
      } else {
        // The backend config can arrive slightly after bootstrap. Only open the
        // first-run setup page once we actually know no API key is configured.
        if (info.config) {
          setConfigKnown(true);
          const basePanel = initialPanelFor(cfg);
          setPanel(basePanel);
          if (basePanel.kind === 'settings') setupShownRef.current = true;
        }
      }
      setReady(true);
    };

    const wire = () => {
      unsubs.push(
        api.onState((e: StateEvent) => {
          if (disposed || smokeRef.current) return;
          const next: AgentSnapshot = { state: e.state, detail: e.detail ?? '' };
          agentRef.current = next;
          setAgent(next);
          setPanel((prev) => {
            if (e.state === 'working') {
              if (prev.kind === 'settings') return prev;
              if (prev.kind === 'approval') return prev;
              return { kind: 'none' };
            }
            if (e.state === 'idle') {
              if (userAskedRef.current && prev.kind !== 'settings' && prev.kind !== 'approval') {
                userAskedRef.current = false;
                return { kind: 'reply' };
              }
              return prev;
            }
            if (e.state === 'error' || e.state === 'locked') {
              return prev.kind === 'settings' || prev.kind === 'approval' ? prev : { kind: 'none' };
            }
            return prev;
          });
        }),
        api.onTranscript((e: TranscriptEvent) => {
          if (disposed || smokeRef.current) return;
          setMessages((prev) => dedupeMessages(prev, e));
          if (e.role === 'assistant' && !e.partial) {
            const current = panelRef.current;
            const asked = userAskedRef.current;
            if (current.kind === 'approval') {
              // never disturb a pending approval
            } else if (current.kind === 'settings') {
              if (asked) {
                setPreview(null);
                setPanel({ kind: 'reply' });
              }
            } else if (current.kind === 'none') {
              setPanel({ kind: 'reply' });
            }
            userAskedRef.current = false;
          }
        }),
        api.onAction((e: ActionEvent) => {
          if (disposed || smokeRef.current) return;
          setLastAction(e);
        }),
        api.onApproval((e: ApprovalEvent) => {
          if (disposed || smokeRef.current) return;
          approvalRef.current = e;
          setApproval(e);
          setPanel({ kind: 'approval' });
        }),
        api.onConfig((e) => {
          if (disposed || smokeRef.current) return;
          const cfg = normalizeConfig(e.config);
          setConfigKnown(true);
          setConfig(cfg);
          setVoice((v) => ({ ...v, enabled: cfg.voice.enabled }));
          // If the backend reports a configured key while the auto-opened
          // first-run setup sheet is showing, close it and return to the pill.
          setPanel((prev) =>
            prev.kind === 'settings' && prev.setup && cfg.llm.apiKeySet ? { kind: 'none' } : prev,
          );
        }),
        api.onHistory((e) => {
          if (disposed || smokeRef.current) return;
          setHistory((prev) => ({ ...prev, items: e.items ?? [], loading: false, error: null }));
        }),
        api.onHistoryDetail((e: HistoryDetailEvent) => {
          if (disposed || smokeRef.current) return;
          setHistory((prev) => ({ ...prev, detail: e, detailLoading: false, detailError: null }));
        }),
        api.onMemory((e) => {
          if (disposed || smokeRef.current) return;
          setMemory((prev) => ({ ...prev, items: e.items ?? [], loading: false, error: null }));
        }),
        api.onAudio((e) => {
          if (disposed || smokeRef.current) return;
          audioBus.push(e.level, e.speaking);
        }),
        api.onVoice((e) => {
          if (disposed || smokeRef.current) return;
          const v = normalizeVoiceEvent(e, voiceRef.current?.enabled ?? true);
          setVoice(v);
          setConfig((cfg) => ({ ...cfg, voice: { ...cfg.voice, enabled: v.enabled } }));
        }),
        api.onError((e) => {
          if (disposed || smokeRef.current) return;
          pushNotice('error', e.message || '出现未知错误');
        }),
        api.onNotice((e) => {
          if (disposed || smokeRef.current) return;
          pushNotice(e.level, e.message);
        }),
        api.onImportResult((e) => {
          if (disposed || smokeRef.current) return;
          setImportResult(e);
          if (e.config) setConfig(normalizeConfig(e.config));
          const p = panelRef.current;
          const onImportPage = p.kind === 'settings' && p.stack[p.stack.length - 1] === 'import';
          if (!onImportPage) pushNotice(e.ok ? 'info' : 'warn', e.message || (e.ok ? '导入完成' : '导入失败'));
        }),
        api.onTestResult((e) => {
          if (disposed || smokeRef.current) return;
          setTestResult(e);
        }),
        api.onBackend((snap: BackendSnapshot) => {
          if (disposed || smokeRef.current) return;
          const prev = backendRef.current;
          backendRef.current = snap;
          setBackend(snap);
          if (prev.state !== snap.state) {
            if (snap.state === 'disconnected') pushNotice('warn', '本地服务已断开，正在自动重连…');
            else if (snap.state === 'connected' && prev.state !== 'starting') pushNotice('info', '本地服务已重新连接');
          }
        }),
        api.onAppearance((a: Appearance) => {
          if (disposed || smokeRef.current) return;
          setAppearance(a);
          setPreview(null);
        }),
        api.onShortcut((info: ShortcutInfo) => {
          if (disposed || smokeRef.current) return;
          setShortcut(info);
        }),
        api.onUiCommand((command: UiCommand) => {
          if (disposed || smokeRef.current) return;
          if (command === 'open-settings') openSettings('main');
          else if (command === 'open-history') openHistory();
        }),
      );
    };

    (async () => {
      let info: BootstrapInfo | null = null;
      try {
        info = await api.bootstrap();
      } catch {
        info = null;
      }
      if (disposed) return;
      loadedRef.current = true;
      if (info) applyBootstrap(info);
      const smoke = info?.smoke ?? null;
      if (smoke) {
        wire();
        const markReady = async () => {
          try {
            await document.fonts.ready;
          } catch {
            /* ignore */
          }
          await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
          await new Promise<void>((resolve) => window.setTimeout(resolve, 360));
          if (!disposed) api.smokeReady();
        };
        void markReady();
        return;
      }
      wire();
    })();

    return () => {
      disposed = true;
      for (const off of unsubs) {
        try {
          off();
        } catch {
          /* ignore */
        }
      }
      for (const timer of noticeTimers.current) window.clearTimeout(timer);
      noticeTimers.current = [];
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* ---------------- effects: theme, resize, setup, scroll, esc ---------------- */

  useEffect(() => {
    const theme = smokeView === 'idle-light' ? 'light' : (preview ?? appearance).theme;
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.position = appearance.position;
  }, [appearance, preview, smokeView]);

  useEffect(() => {
    const el = stageRef.current;
    if (!el) return;
    let last = 0;
    let raf = 0;
    const report = () => {
      const height = Math.ceil(el.getBoundingClientRect().height);
      if (height > 0 && Math.abs(height - last) >= 1) {
        last = height;
        api.resizeBar(height);
      }
    };
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(report);
    });
    observer.observe(el);
    const timer = window.setTimeout(report, 60);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(raf);
      window.clearTimeout(timer);
    };
  }, []);

  // First run without an API key: open the AI setup page once config is known.
  useEffect(() => {
    if (!ready || !configKnown || smokeView) return;
    if (setupShownRef.current) return;
    if (config.llm.apiKeySet === false && panelRef.current.kind === 'none' && agentRef.current.state === 'idle') {
      setupShownRef.current = true;
      setPanel({ kind: 'settings', stack: ['ai'], setup: true });
    } else if (config.llm.apiKeySet !== false) {
      setupShownRef.current = true;
    }
  }, [ready, configKnown, smokeView, config.llm.apiKeySet]);

  // Auto-scroll the reply sheet.
  useEffect(() => {
    if (panel.kind !== 'reply') return;
    const el = replyScrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [panel.kind, messages, agent.state, agent.detail]);

  // Focus the pill input when the reply sheet opens.
  useEffect(() => {
    if (panel.kind === 'reply') {
      const timer = window.setTimeout(() => {
        if (panelRef.current.kind === 'reply') inputRef.current?.focus();
      }, 30);
      return () => window.clearTimeout(timer);
    }
    return undefined;
  }, [panel.kind]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.isComposing || e.defaultPrevented) return;
      const active = document.activeElement;
      const isEditable =
        active instanceof HTMLElement &&
        (active.tagName === 'INPUT' ||
          active.tagName === 'TEXTAREA' ||
          active.tagName === 'SELECT' ||
          active.isContentEditable);
      // Esc inside the input must not hide the window (or close the sheet).
      if (isEditable) {
        active.blur();
        e.preventDefault();
        return;
      }
      const p = panelRef.current;
      if (p.kind === 'approval') {
        // Esc = 不允许，并收起。必须走审批回调，绝不触发允许。
        respondApproval(false);
        e.preventDefault();
        return;
      }
      if (p.kind === 'reply' || p.kind === 'settings') {
        setPreview(null);
        setPanel({ kind: 'none' });
        e.preventDefault();
        return;
      }
      const st = agentRef.current.state;
      if (st === 'listening' || st === 'working') {
        api.stop();
        e.preventDefault();
        return;
      }
      if (st === 'locked') return;
      api.hideBar();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [respondApproval]);

  /* ---------------- derived values ---------------- */

  const backendConnected = backend.state === 'connected';
  const partialUser = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const m = messages[i];
      if (m.partial) return m.text;
    }
    return '';
  }, [messages]);

  const workingText = useMemo(() => {
    if (agent.detail) return agent.detail;
    if (lastAction && lastAction.status === 'running') {
      const verb = verbLabel(lastAction.verb);
      if (lastAction.verb === 'type') return '正在输入文字…';
      if (lastAction.detail) return `正在${verb}：${compactCommand(lastAction.detail, 26)}`;
      if (lastAction.command) return `正在${verb}：${compactCommand(lastAction.command, 26)}`;
      return `正在${verb}…`;
    }
    return '正在处理…';
  }, [agent.detail, lastAction]);

  const microphone = (
    <MicButton voice={voice} onToggle={toggleVoice} />
  );

  /* ---------------- render helpers ---------------- */

  const renderPill = () => {
    if (agent.state === 'listening') {
      return (
        <div className="rd-pill rd-pill--listening" role="group" aria-label="正在聆听">
          <Logo size={22} active />
          <Waveform />
          <div className="rd-pill-text">
            <span className={`rd-listening-text${partialUser ? '' : ' is-hint'}`}>
              {partialUser || '正在聆听…'}
            </span>
          </div>
          <StopButton onClick={stop} label="停止聆听" />
          <IconButton label="退出 Reskydive" title="退出 Reskydive" onClick={() => api.quitApp()}>
            <IconPower size={16} />
          </IconButton>
        </div>
      );
    }
    if (agent.state === 'working') {
      return (
        <div className="rd-pill rd-pill--working" role="group" aria-label="正在执行">
          <Logo size={22} active />
          <Spinner size={14} />
          <div className="rd-pill-text">
            <span className="rd-working-text">{workingText}</span>
          </div>
          <StopButton onClick={stop} label="停止执行" />
          <IconButton label="退出 Reskydive" title="退出 Reskydive" onClick={() => api.quitApp()}>
            <IconPower size={16} />
          </IconButton>
        </div>
      );
    }
    return (
      <div className="rd-pill" role="group" aria-label="Reskydive">
        <span className="rd-logo-slot">
          <Logo size={22} active={agent.state !== 'locked'} />
          {!backendConnected ? (
            <span className="rd-net-dot" data-state={backend.state} title={backend.state === 'starting' ? '本地服务启动中…' : '本地服务未连接'} />
          ) : null}
        </span>
        <input
          ref={inputRef}
          className="rd-input"
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            composingRef.current = false;
          }}
          onKeyDown={(e: ReactKeyboardEvent<HTMLInputElement>) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              if (composingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
              e.preventDefault();
              sendText();
            }
          }}
          placeholder="告诉 Reskydive 要做什么…"
          aria-label="告诉 Reskydive 要做什么"
          autoComplete="off"
          spellCheck={false}
        />
        {input.trim() ? (
          <IconButton label="发送" title="发送（Enter）" className="rd-send-btn" onClick={sendText}>
            <IconSend size={15} />
          </IconButton>
        ) : null}
        {microphone}
        <IconButton label="打开设置" title="设置" onClick={() => openSettings('main')}>
          <IconGear size={17} />
        </IconButton>
        <IconButton label="退出 Reskydive" title="退出 Reskydive" onClick={() => api.quitApp()}>
          <IconPower size={16} />
        </IconButton>
      </div>
    );
  };

  const renderReplyHeader = () => (
    <div className="rd-sheet-head rd-sheet-head--reply">
      <Logo size={20} active />
      <input
        ref={inputRef}
        className="rd-input rd-input--reply"
        type="text"
        value={input}
        onChange={(e) => setInput(e.target.value)}
        onCompositionStart={() => {
          composingRef.current = true;
        }}
        onCompositionEnd={() => {
          composingRef.current = false;
        }}
        onKeyDown={(e: ReactKeyboardEvent<HTMLInputElement>) => {
          if (e.key === 'Enter' && !e.shiftKey) {
            if (composingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
            e.preventDefault();
            sendText();
          }
        }}
        placeholder="继续追问…"
        aria-label="继续追问"
        autoComplete="off"
        spellCheck={false}
      />
      {microphone}
      <IconButton label="收起回复" title="收起（Esc）" onClick={closePanel}>
        <IconClose size={15} />
      </IconButton>
    </div>
  );

  const renderApprovalHeader = () => (
    <div className="rd-sheet-head rd-sheet-head--approval">
      <span className="rd-sheet-mark rd-sheet-mark--warn" aria-hidden="true">
        <IconShield size={15} />
      </span>
      <div className="rd-sheet-title">{approval?.title || '需要你的确认'}</div>
      <span className="rd-spacer" />
      <IconButton label="不允许并收起" title="不允许并收起（Esc）" onClick={() => respondApproval(false)}>
        <IconClose size={15} />
      </IconButton>
    </div>
  );

  const renderReplyBody = () => {
    const hasConversation = messages.length > 0;
    const listening = agent.state === 'listening';
    return (
      <div className="rd-sheet rd-reply" aria-label="回复">
        {renderReplyHeader()}
        <div className="rd-sheet-body rd-reply-body" ref={replyScrollRef}>
          {hasConversation ? (
            <div className="rd-messages">
              {messages.map((m) => (
                <MessageBubble key={m.id} message={m} />
              ))}
            </div>
          ) : (
            <div className="rd-reply-empty">
              <div className="rd-reply-empty-title">有什么可以帮你？</div>
              <div className="rd-reply-empty-sub">描述你想在电脑上完成的事，Reskydive 会先观察再动手。</div>
              <div className="rd-suggestions">
                {SETUP_PROMPTS.map((p) => (
                  <button key={p} type="button" className="rd-suggestion" onClick={() => submitAsk(p)}>
                    {p}
                  </button>
                ))}
              </div>
            </div>
          )}
          {listening ? (
            <div className="rd-listening-strip" role="status">
              <Waveform />
              <span className={`rd-listening-text${partialUser ? '' : ' is-hint'}`}>
                {partialUser || '正在聆听…'}
              </span>
              <StopButton onClick={stop} label="停止聆听" />
            </div>
          ) : null}
          {agent.state === 'working' ? (
            <div className="rd-working-strip" role="status">
              <Spinner size={13} />
              <span className="rd-working-text">{workingText}</span>
              <StopButton onClick={stop} label="停止执行" />
            </div>
          ) : null}
        </div>
      </div>
    );
  };

  const renderApprovalBody = () => {
    if (!approval) return null;
    return (
      <div className="rd-sheet rd-approval" aria-label="操作确认">
        {renderApprovalHeader()}
        <div className="rd-sheet-body rd-approval-body">
          <p className="rd-approval-msg">{approval.message}</p>
          {approval.detail ? <div className="rd-approval-detail">{approval.detail}</div> : null}
          <div className="rd-approval-actions">
            <button
              type="button"
              className="rd-btn rd-btn--ghost"
              onClick={(e: ReactMouseEvent<HTMLButtonElement>) => {
                if (e.detail === 0) {
                  e.preventDefault();
                  return;
                }
                respondApproval(false);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') e.preventDefault();
              }}
              aria-label="不允许"
              title="不允许（仅支持鼠标点击）"
            >
              不允许
            </button>
            <button
              type="button"
              className="rd-btn rd-btn--primary"
              onClick={(e: ReactMouseEvent<HTMLButtonElement>) => {
                if (e.detail === 0) {
                  e.preventDefault();
                  return;
                }
                respondApproval(true);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') e.preventDefault();
              }}
              aria-label="允许"
              title="允许（仅支持鼠标点击）"
            >
              允许
            </button>
          </div>
          <div className="rd-approval-note">
            语音与键盘无法代为批准，请点击按钮确认；Esc 等同“不允许”。
          </div>
        </div>
      </div>
    );
  };

  /* ---------------- render ---------------- */

  const isSmoke = smokeView !== null;
  const panelOpen = panel.kind !== 'none';

  return (
    <div className={`rd-app${isSmoke ? ' rd-app--smoke' : ''}`} data-panel={panel.kind} data-state={agent.state}>
      <div className="rd-stage" ref={stageRef}>
        <div className={`rd-bar${panelOpen ? ' is-open' : ''}`} data-panel={panel.kind} data-state={agent.state}>
          {panel.kind === 'none' ? renderPill() : null}
          {panel.kind === 'reply' ? renderReplyBody() : null}
          {panel.kind === 'approval' && approval ? renderApprovalBody() : null}
          {panel.kind === 'approval' && !approval ? (
            <div className="rd-sheet rd-approval">
              {renderApprovalHeader()}
              <div className="rd-sheet-body rd-approval-body">
                <p className="rd-approval-msg">等待确认信息…</p>
              </div>
            </div>
          ) : null}
          {panel.kind === 'settings' ? (
            <SettingsSheet
              stack={panel.stack}
              setup={Boolean(panel.setup)}
              config={config}
              voice={voice}
              shortcut={shortcut}
              testResult={testResult}
              importResult={importResult}
              history={history}
              memory={memory}
              appearancePreview={preview}
              productVersion={productVersion}
              githubUrl={githubUrl}
              dataDir={dataDir}
              onNavigate={(page: SettingsPage) => {
                setPanel((p) => (p.kind === 'settings' ? { ...p, stack: [...p.stack, page] } : p));
                if (page === 'history' && !historyRef.current.items && !historyRef.current.loading) requestHistory();
                if (page === 'memory' && !memoryRef.current.items && !memoryRef.current.loading) requestMemory();
              }}
              onBack={() => {
                setPreview(null);
                setPanel((p) => {
                  if (p.kind !== 'settings') return p;
                  if (p.stack.length <= 1) return { kind: 'none' };
                  return { ...p, stack: p.stack.slice(0, -1) };
                });
              }}
              onClose={closePanel}
              onSave={saveConfig}
              onTestLlm={testLlm}
              onClearTestResult={() => setTestResult(null)}
              onImport={importExternal}
              onClearImportResult={() => setImportResult(null)}
              onRequestHistory={requestHistory}
              onRequestHistoryDetail={requestHistoryDetail}
              onClearHistoryDetail={() =>
                setHistory((prev) => ({ ...prev, detail: null, detailError: null, detailLoading: false }))
              }
              onClearHistory={clearHistory}
              onRequestMemory={requestMemory}
              onDeleteMemory={deleteMemory}
              onClearMemory={clearMemory}
              onPreviewAppearance={(a) => setPreview(a)}
              onOpenDataDir={() => api.openDataDir()}
              onOpenExternal={(url) => api.openExternal(url)}
              onQuit={() => api.quitApp()}
            />
          ) : null}
        </div>

        {notices.length > 0 ? (
          <div className="rd-notices" aria-live="polite">
            {notices.map((n) => (
              <div key={n.id} className={`rd-notice rd-notice--${n.level}`}>
                {n.level !== 'info' ? <IconWarn size={13} /> : null}
                <span>{n.message}</span>
              </div>
            ))}
          </div>
        ) : null}

        {isSmoke ? (
          <div className="rd-smoke-caption" aria-hidden="true">
            <span className="rd-smoke-dot" data-connected={String(backendConnected)} />
            {backendConnected ? '本地服务已连接' : '本地服务连接中…'}
            <span className="rd-smoke-sep">·</span>
            {shortcut.shortcut.replace('Space', ' 空格')}
            <span className="rd-smoke-sep">·</span>
            {productVersion.replace(/^v/, '')}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Small pieces                                                        */
/* ------------------------------------------------------------------ */

function MessageBubble({ message }: { message: ChatMessage }) {
  if (message.role === 'user') {
    return (
      <div className="rd-msg rd-msg--user">
        <div className="rd-bubble rd-bubble--user">
          {message.text}
          {message.partial ? <span className="rd-caret" aria-hidden="true" /> : null}
        </div>
      </div>
    );
  }
  return (
    <div className="rd-msg rd-msg--assistant">
      <div className="rd-bubble rd-bubble--assistant">
        {message.text}
        {message.partial ? <span className="rd-caret" aria-hidden="true" /> : null}
      </div>
    </div>
  );
}
