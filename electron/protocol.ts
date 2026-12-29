/**
 * Reskydive shared protocol: wire types (brain WS v0.2), public config,
 * overlay ops, IPC channel names and the preload API contract.
 *
 * Pure TypeScript (no Node / Electron / DOM imports) so the Electron main
 * process, the preload script and the renderer can all import it.
 */

export const BRAND_NAME = 'Reskydive';
export const PRODUCT_VERSION = '0.4.2';
export const GITHUB_URL = 'https://github.com/dwdpwp/reskydive';

/* ------------------------------------------------------------------ */
/* Config                                                              */
/* ------------------------------------------------------------------ */

export type ThemeMode = 'auto' | 'dark' | 'light';
export type ResolvedTheme = 'dark' | 'light';
export type BarPosition = 'top' | 'bottom';
export type AgentState = 'idle' | 'listening' | 'working' | 'approval' | 'error' | 'locked';
export type BackendState = 'starting' | 'connected' | 'disconnected';
export type VoiceMode = 'local' | 'remote';

export interface LlmConfig {
  baseUrl: string;
  model: string;
  apiKeySet: boolean;
  timeoutS: number;
}

export interface VoiceConfig {
  enabled: boolean;
  asrMode: VoiceMode;
  language: string;
  asrEndpoint: string;
  asrModel: string;
  asrKeySet: boolean;
}

export interface BrainConfig {
  screenMaxEdge: number;
  jpegQuality: number;
  maxSteps: number;
  reflection: boolean;
  inactivityLockS: number;
}

export interface AppearanceConfig {
  theme: ThemeMode;
  position: BarPosition;
}

export interface ShortcutConfig {
  toggle: string;
}

export interface OverlayConfig {
  ttl: number;
}

export interface PublicConfig {
  llm: LlmConfig;
  voice: VoiceConfig;
  brain: BrainConfig;
  appearance: AppearanceConfig;
  shortcut: ShortcutConfig;
  overlay: OverlayConfig;
}

export const DEFAULT_CONFIG: PublicConfig = {
  llm: {
    baseUrl: '',
    model: '',
    apiKeySet: false,
    timeoutS: 120,
  },
  voice: {
    enabled: true,
    asrMode: 'local',
    language: '',
    asrEndpoint: '',
    asrModel: '',
    asrKeySet: false,
  },
  brain: {
    screenMaxEdge: 1280,
    jpegQuality: 72,
    maxSteps: 50,
    reflection: true,
    inactivityLockS: 600,
  },
  appearance: { theme: 'auto', position: 'top' },
  shortcut: { toggle: 'Alt+Space' },
  overlay: { ttl: 60000 },
};

export function cloneDefaultConfig(): PublicConfig {
  return JSON.parse(JSON.stringify(DEFAULT_CONFIG)) as PublicConfig;
}

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function str(value: unknown, fallback: string): string {
  return typeof value === 'string' ? value : fallback;
}

function bool(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function num(value: unknown, fallback: number, min: number, max: number): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, value));
}

export function normalizeConfig(raw: unknown): PublicConfig {
  const root = asRecord(raw);
  const llmRaw = asRecord(root.llm);
  const voiceRaw = asRecord(root.voice);
  const brainRaw = asRecord(root.brain);
  const appearanceRaw = asRecord(root.appearance);
  const shortcutRaw = asRecord(root.shortcut);
  const overlayRaw = asRecord(root.overlay);
  const d = DEFAULT_CONFIG;
  const theme = appearanceRaw.theme;
  return {
    llm: {
      baseUrl: str(llmRaw.baseUrl, d.llm.baseUrl),
      model: str(llmRaw.model, d.llm.model),
      apiKeySet: bool(llmRaw.apiKeySet, d.llm.apiKeySet),
      timeoutS: num(llmRaw.timeoutS, d.llm.timeoutS, 5, 600),
    },
    voice: {
      enabled: bool(voiceRaw.enabled, d.voice.enabled),
      asrMode: voiceRaw.asrMode === 'remote' ? 'remote' : 'local',
      language: str(voiceRaw.language, d.voice.language),
      asrEndpoint: str(voiceRaw.asrEndpoint, d.voice.asrEndpoint),
      asrModel: str(voiceRaw.asrModel, d.voice.asrModel),
      asrKeySet: bool(voiceRaw.asrKeySet, d.voice.asrKeySet),
    },
    brain: {
      screenMaxEdge: num(brainRaw.screenMaxEdge, d.brain.screenMaxEdge, 320, 4096),
      jpegQuality: num(brainRaw.jpegQuality, d.brain.jpegQuality, 20, 100),
      maxSteps: num(brainRaw.maxSteps, d.brain.maxSteps, 1, 200),
      reflection: bool(brainRaw.reflection, d.brain.reflection),
      inactivityLockS: num(brainRaw.inactivityLockS, d.brain.inactivityLockS, 0, 86400),
    },
    appearance: {
      theme: theme === 'light' || theme === 'dark' || theme === 'auto' ? theme : d.appearance.theme,
      position: appearanceRaw.position === 'bottom' ? 'bottom' : 'top',
    },
    shortcut: {
      toggle: str(shortcutRaw.toggle, d.shortcut.toggle) || d.shortcut.toggle,
    },
    overlay: {
      ttl: num(overlayRaw.ttl, d.overlay.ttl, 500, 600000),
    },
  };
}

/** Nested patch accepted by `set_config`; empty apiKey/asrKey means "unchanged". */
export interface ConfigPatch {
  llm?: {
    baseUrl?: string;
    model?: string;
    apiKey?: string;
    timeoutS?: number;
  };
  voice?: {
    enabled?: boolean;
    asrMode?: VoiceMode;
    language?: string;
    asrEndpoint?: string;
    asrModel?: string;
    asrKey?: string;
  };
  brain?: Partial<BrainConfig>;
  appearance?: Partial<AppearanceConfig>;
  shortcut?: Partial<ShortcutConfig>;
  overlay?: Partial<OverlayConfig>;
}

export interface TestLlmPayload {
  baseUrl?: string;
  model?: string;
  apiKey?: string;
}

/* ------------------------------------------------------------------ */
/* Overlay                                                             */
/* ------------------------------------------------------------------ */

export type OverlayColor =
  | 'coral'
  | 'rose'
  | 'amber'
  | 'gold'
  | 'sky'
  | 'mint'
  | 'violet'
  | 'white'
  | 'ink';

export type CursorKind = 'move' | 'click' | 'double' | 'right' | 'drag';

export interface PenOp {
  op: 'pen' | 'marker';
  points: [number, number][];
  color?: OverlayColor;
  width?: number;
  ttl?: number;
}

export interface CircleOp {
  op: 'circle';
  cx: number;
  cy: number;
  r: number;
  color?: OverlayColor;
  width?: number;
  ttl?: number;
}

export interface EllipseOp {
  op: 'ellipse';
  cx: number;
  cy: number;
  rx: number;
  ry: number;
  angle?: number;
  color?: OverlayColor;
  width?: number;
  ttl?: number;
}

export interface LabelOp {
  op: 'label';
  x: number;
  y: number;
  text: string;
  color?: OverlayColor;
  bg?: boolean;
  ttl?: number;
}

export interface CaptionOp {
  op: 'caption';
  text: string;
  ttl?: number;
}

export interface ClearOp {
  op: 'clear';
}

export interface CursorOp {
  op: 'cursor';
  x: number;
  y: number;
  kind?: CursorKind;
  down?: boolean;
}

export type OverlayOp = PenOp | CircleOp | EllipseOp | LabelOp | CaptionOp | ClearOp | CursorOp;

/* ------------------------------------------------------------------ */
/* Brain → client events                                               */
/* ------------------------------------------------------------------ */

export interface StateEvent {
  type: 'state';
  state: AgentState;
  detail?: string;
  since?: number;
}

export interface TranscriptEvent {
  type: 'transcript';
  id: string;
  role: 'user' | 'assistant';
  text: string;
  partial: boolean;
  ts?: number;
}

export interface ActionEvent {
  type: 'action';
  id: string;
  command: string;
  verb: string;
  status: 'running' | 'done' | 'failed' | 'skipped';
  detail?: string;
  ts?: number;
}

export interface ApprovalEvent {
  type: 'approval';
  id: string;
  title?: string;
  message: string;
  detail?: string;
  ts?: number;
}

export interface ConfigEvent {
  type: 'config';
  config: PublicConfig;
}

export type HistoryStatus = 'done' | 'stopped' | 'failed';

export interface HistoryItem {
  id: string;
  title: string;
  createdAt?: number;
  updatedAt: number;
  status: HistoryStatus;
  steps?: number;
  userText?: string;
  assistantText?: string;
}

export interface HistoryEvent {
  type: 'history';
  items: HistoryItem[];
}

export interface HistoryMessage {
  role: 'user' | 'assistant';
  text: string;
  ts?: number;
}

export interface HistoryAction {
  command: string;
  status: string;
  detail?: string;
  ts?: number;
}

export interface HistoryDetailEvent {
  type: 'history_detail';
  session?: HistoryItem | null;
  messages: HistoryMessage[];
  actions: HistoryAction[];
}

export interface MemoryItem {
  id: number;
  text: string;
  kind?: string;
  createdAt?: number;
}

export interface MemoryEvent {
  type: 'memory';
  items: MemoryItem[];
}

export interface AudioEvent {
  type: 'audio';
  level: number;
  speaking?: boolean;
}

export interface VoiceDownload {
  file: string;
  progress: number;
}

export interface VoiceEvent {
  type: 'voice';
  enabled: boolean;
  asrReady: boolean;
  mode?: VoiceMode;
  downloading?: VoiceDownload | null;
  error?: string | null;
}

export interface TestResultEvent {
  type: 'test_result';
  ok: boolean;
  message: string;
}

export interface NoticeEvent {
  type: 'notice';
  level: 'info' | 'warn' | 'error';
  message: string;
}

export interface ErrorEvent {
  type: 'error';
  message: string;
  fatal?: boolean;
}

/* ------------------------------------------------------------------ */
/* Bootstrap / window plumbing                                         */
/* ------------------------------------------------------------------ */

export type SmokeView =
  | 'idle'
  | 'listening'
  | 'working'
  | 'reply'
  | 'approval'
  | 'settings'
  | 'history'
  | 'onboarding'
  | 'idle-light';

export interface SmokeInfo {
  view: SmokeView;
  theme: ResolvedTheme;
}

export interface BackendSnapshot {
  state: BackendState;
  latencyMs: number | null;
  port: number | null;
}

export interface Appearance {
  theme: ThemeMode;
  position: BarPosition;
}

export interface ShortcutInfo {
  shortcut: string;
  configured: string;
  registered: boolean;
}

export interface DisplayInfo {
  /** physical pixel rect of the primary display */
  originX: number;
  originY: number;
  width: number;
  height: number;
  scaleFactor: number;
}

export interface BootstrapInfo {
  productVersion: string;
  version: string;
  appVersion: string;
  backend: BackendSnapshot;
  shortcut: string;
  shortcutRegistered: boolean;
  smoke: SmokeInfo | null;
  appearance: Appearance;
  onboardingDone: boolean;
  dataDir: string;
  githubUrl: string;
  config: PublicConfig | null;
  voice: VoiceEvent | null;
  agent: { state: AgentState; detail?: string } | null;
  display: DisplayInfo;
}

export type UiCommand = 'open-settings' | 'open-history';

/* ------------------------------------------------------------------ */
/* Preload API                                                         */
/* ------------------------------------------------------------------ */

export type Unsubscribe = () => void;

export interface ReskydiveApi {
  bootstrap(): Promise<BootstrapInfo>;
  sendUserText(text: string): void;
  stop(): void;
  respondApproval(id: string, allow: boolean): void;
  setConfig(patch: ConfigPatch): void;
  getConfig(): void;
  getHistory(limit?: number): void;
  getHistoryDetail(id: string): void;
  clearHistory(): void;
  getMemory(): void;
  clearMemory(): void;
  deleteMemory(id: number): void;
  testLlm(payload?: TestLlmPayload): void;
  ping(): void;
  resizeBar(height: number): void;
  hideBar(): void;
  openDataDir(): void;
  openExternal(url: string): void;
  quitApp(): void;
  completeOnboarding(patch?: ConfigPatch): void;
  showOnboarding(): void;
  dismissOnboarding(): void;
  overlayReady(): void;
  smokeReady(): void;

  onState(cb: (e: StateEvent) => void): Unsubscribe;
  onTranscript(cb: (e: TranscriptEvent) => void): Unsubscribe;
  onAction(cb: (e: ActionEvent) => void): Unsubscribe;
  onApproval(cb: (e: ApprovalEvent) => void): Unsubscribe;
  onConfig(cb: (e: ConfigEvent) => void): Unsubscribe;
  onHistory(cb: (e: HistoryEvent) => void): Unsubscribe;
  onHistoryDetail(cb: (e: HistoryDetailEvent) => void): Unsubscribe;
  onMemory(cb: (e: MemoryEvent) => void): Unsubscribe;
  onAudio(cb: (e: AudioEvent) => void): Unsubscribe;
  onVoice(cb: (e: VoiceEvent) => void): Unsubscribe;
  onError(cb: (e: ErrorEvent) => void): Unsubscribe;
  onNotice(cb: (e: NoticeEvent) => void): Unsubscribe;
  onTestResult(cb: (e: TestResultEvent) => void): Unsubscribe;
  onBackend(cb: (snapshot: BackendSnapshot) => void): Unsubscribe;
  onAppearance(cb: (appearance: Appearance) => void): Unsubscribe;
  onShortcut(cb: (info: ShortcutInfo) => void): Unsubscribe;
  onUiCommand(cb: (command: UiCommand) => void): Unsubscribe;

  /* overlay window only */
  onOverlay(cb: (op: OverlayOp) => void): Unsubscribe;
  onOverlaySync(cb: (ops: OverlayOp[]) => void): Unsubscribe;
  onDisplay(cb: (display: DisplayInfo) => void): Unsubscribe;
}

/* ------------------------------------------------------------------ */
/* IPC channels                                                        */
/* ------------------------------------------------------------------ */

export const IPC = {
  bootstrap: 'rd:bootstrap',
  cmd: 'rd:cmd',
  barResize: 'rd:bar-resize',
  barHide: 'rd:bar-hide',
  openDataDir: 'rd:open-data-dir',
  openExternal: 'rd:open-external',
  quit: 'rd:quit',
  onboardingComplete: 'rd:onboarding-complete',
  showOnboarding: 'rd:show-onboarding',
  onboardingDismiss: 'rd:onboarding-dismiss',
  overlayReady: 'rd:overlay-ready',
  smokeReady: 'rd:smoke-ready',
  event: 'rd:event',
  overlay: 'rd:overlay',
  overlaySync: 'rd:overlay-sync',
  overlayDisplay: 'rd:overlay-display',
} as const;

export const AGENT_STATES: AgentState[] = ['idle', 'listening', 'working', 'approval', 'error', 'locked'];

export function isAgentState(value: unknown): value is AgentState {
  return typeof value === 'string' && (AGENT_STATES as string[]).includes(value);
}

export const SMOKE_VIEWS: SmokeView[] = [
  'idle',
  'listening',
  'working',
  'reply',
  'approval',
  'settings',
  'history',
  'onboarding',
  'idle-light',
];

export function normalizeVoiceEvent(raw: unknown, fallbackEnabled = true): VoiceEvent {
  const root = asRecord(raw);
  const downloadingRaw = root.downloading;
  let downloading: VoiceDownload | null = null;
  if (downloadingRaw && typeof downloadingRaw === 'object') {
    const d = downloadingRaw as Record<string, unknown>;
    downloading = {
      file: str(d.file, '语音模型'),
      progress: num(d.progress, 0, 0, 1),
    };
  }
  return {
    type: 'voice',
    enabled: bool(root.enabled, fallbackEnabled),
    asrReady: bool(root.asrReady, false),
    mode: root.mode === 'remote' ? 'remote' : root.mode === 'local' ? 'local' : undefined,
    downloading,
    error: typeof root.error === 'string' && root.error ? root.error : null,
  };
}
