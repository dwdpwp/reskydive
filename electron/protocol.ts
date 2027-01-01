/**
 * Reskydive shared protocol: wire types (brain WS v0.2), public config,
 * overlay ops, IPC channel names and the preload API contract.
 *
 * Pure TypeScript (no Node / Electron / DOM imports) so the Electron main
 * process, the preload script and the renderer can all import it.
 */

export const BRAND_NAME = 'Reskydive';
export const PRODUCT_VERSION = '0.5.1';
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
export type LlmProvider =
  | 'custom'
  | 'openai'
  | 'google'
  | 'openrouter'
  | 'trustedrouter'
  | 'vercel'
  | 'deepseek'
  | 'ollama'
  | 'lmstudio';
export type LlmProtocol = 'auto' | 'chat' | 'responses' | 'gemini';
export type RealtimeProvider = 'off' | 'openai' | 'gemini' | 'stream';
export type TtsMode = 'off' | 'local' | 'remote';
export type GuardReviewMode = 'matters' | 'all' | 'never';

/** Value whitelists mirrored from the backend config (v0.5.0). */
export const LLM_PROVIDERS: readonly LlmProvider[] = [
  'custom',
  'openai',
  'google',
  'openrouter',
  'trustedrouter',
  'vercel',
  'deepseek',
  'ollama',
  'lmstudio',
];
export const LLM_PROTOCOLS: readonly LlmProtocol[] = ['auto', 'chat', 'responses', 'gemini'];
export const REALTIME_PROVIDERS: readonly RealtimeProvider[] = ['off', 'openai', 'gemini', 'stream'];
export const TTS_MODES: readonly TtsMode[] = ['off', 'local', 'remote'];
export const GUARD_REVIEW_MODES: readonly GuardReviewMode[] = ['matters', 'all', 'never'];

export interface LlmConfig {
  provider: LlmProvider;
  protocol: LlmProtocol;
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
  realtimeEnabled: boolean;
  realtimeProvider: RealtimeProvider;
  realtimeEndpoint: string;
  realtimeModel: string;
  realtimeKeySet: boolean;
  ttsMode: TtsMode;
  ttsEndpoint: string;
  ttsModel: string;
  ttsVoice: string;
  ttsKeySet: boolean;
  earlyPartial: boolean;
  wakeWord: string;
  /** Active runtime voice provider (mirrors the backend `voice` event, e.g. `local`, `http`). */
  provider: string;
}

export interface BrainConfig {
  screenMaxEdge: number;
  jpegQuality: number;
  /** Backend hard cap: no turn may execute more than 20 steps. */
  maxSteps: number;
  reflection: boolean;
  inactivityLockS: number;
  contextWindowTokens: number;
  contextRolloverPct: number;
  prefillOnRollover: boolean;
  approvalTimeoutS: number;
  proactiveScreenWatch: boolean;
  proactiveIntervalS: number;
  proactiveChangeRatioPct: number;
  proactiveCooldownS: number;
}

export interface BrowserConfig {
  enabled: boolean;
  timeoutS: number;
  maxPages: number;
}

export interface GuardConfig {
  reviewMode: GuardReviewMode;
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
  browser: BrowserConfig;
  guard: GuardConfig;
  appearance: AppearanceConfig;
  shortcut: ShortcutConfig;
  overlay: OverlayConfig;
}

export const DEFAULT_CONFIG: PublicConfig = {
  llm: {
    provider: 'custom',
    protocol: 'auto',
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
    realtimeEnabled: false,
    realtimeProvider: 'openai',
    realtimeEndpoint: '',
    realtimeModel: '',
    realtimeKeySet: false,
    ttsMode: 'off',
    ttsEndpoint: '',
    ttsModel: '',
    ttsVoice: '',
    ttsKeySet: false,
    earlyPartial: false,
    wakeWord: '',
    provider: 'local',
  },
  brain: {
    screenMaxEdge: 1280,
    jpegQuality: 72,
    maxSteps: 20,
    reflection: true,
    inactivityLockS: 600,
    contextWindowTokens: 131072,
    contextRolloverPct: 85,
    prefillOnRollover: true,
    approvalTimeoutS: 120,
    proactiveScreenWatch: false,
    proactiveIntervalS: 5,
    proactiveChangeRatioPct: 3,
    proactiveCooldownS: 30,
  },
  browser: { enabled: true, timeoutS: 20, maxPages: 1 },
  guard: { reviewMode: 'matters' },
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

function clampNum(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function asPlainObject(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function pickOneOf<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return typeof value === 'string' && (allowed as readonly string[]).includes(value) ? (value as T) : null;
}

/** Backend-known `voice.realtimeProvider` values plus legacy aliases (audio.py / realtime.py). */
function canonicalRealtimeProvider(value: unknown): RealtimeProvider | null {
  if (typeof value !== 'string') return null;
  switch (value.trim().toLowerCase()) {
    case 'off':
    case 'none':
    case 'disabled':
    case 'false':
      return 'off';
    case 'openai':
    case 'openai-realtime':
    case 'openai_realtime':
    case 'openai_realtime_transcription':
      return 'openai';
    case 'gemini':
    case 'gemini-live':
    case 'gemini_live':
    case 'google':
    case 'google-gemini-live':
      return 'gemini';
    case 'stream':
    case 'websocket':
    case 'ws':
    case 'generic':
      return 'stream';
    default:
      return null;
  }
}

export function normalizeConfig(raw: unknown): PublicConfig {
  const root = asRecord(raw);
  const llmRaw = asRecord(root.llm);
  const voiceRaw = asRecord(root.voice);
  const brainRaw = asRecord(root.brain);
  const browserRaw = asRecord(root.browser);
  const guardRaw = asRecord(root.guard);
  const appearanceRaw = asRecord(root.appearance);
  const shortcutRaw = asRecord(root.shortcut);
  const overlayRaw = asRecord(root.overlay);
  const d = DEFAULT_CONFIG;
  const theme = appearanceRaw.theme;
  const asrRaw = typeof voiceRaw.asrMode === 'string' ? voiceRaw.asrMode.trim().toLowerCase() : '';
  const ttsRaw = typeof voiceRaw.ttsMode === 'string' ? voiceRaw.ttsMode.trim().toLowerCase() : '';
  const voiceProviderRaw = typeof voiceRaw.provider === 'string' ? voiceRaw.provider.trim() : '';
  const llmProviderRaw = typeof llmRaw.provider === 'string' ? llmRaw.provider.trim() : llmRaw.provider;
  const llmProtocolRaw = typeof llmRaw.protocol === 'string' ? llmRaw.protocol.trim() : llmRaw.protocol;
  return {
    llm: {
      provider: pickOneOf(llmProviderRaw, LLM_PROVIDERS) ?? d.llm.provider,
      protocol: pickOneOf(llmProtocolRaw, LLM_PROTOCOLS) ?? d.llm.protocol,
      baseUrl: str(llmRaw.baseUrl, d.llm.baseUrl),
      model: str(llmRaw.model, d.llm.model),
      apiKeySet: bool(llmRaw.apiKeySet, d.llm.apiKeySet),
      timeoutS: num(llmRaw.timeoutS, d.llm.timeoutS, 5, 600),
    },
    voice: {
      enabled: bool(voiceRaw.enabled, d.voice.enabled),
      // Legacy `http` is the backend alias of `remote`; anything else falls back to `local`.
      asrMode: asrRaw === 'remote' || asrRaw === 'http' ? 'remote' : 'local',
      language: str(voiceRaw.language, d.voice.language),
      asrEndpoint: str(voiceRaw.asrEndpoint, d.voice.asrEndpoint),
      asrModel: str(voiceRaw.asrModel, d.voice.asrModel),
      asrKeySet: bool(voiceRaw.asrKeySet, d.voice.asrKeySet),
      realtimeEnabled: bool(voiceRaw.realtimeEnabled, d.voice.realtimeEnabled),
      realtimeProvider: canonicalRealtimeProvider(voiceRaw.realtimeProvider) ?? d.voice.realtimeProvider,
      realtimeEndpoint: str(voiceRaw.realtimeEndpoint, d.voice.realtimeEndpoint),
      realtimeModel: str(voiceRaw.realtimeModel, d.voice.realtimeModel),
      realtimeKeySet: bool(voiceRaw.realtimeKeySet, d.voice.realtimeKeySet),
      ttsMode: pickOneOf(ttsRaw, TTS_MODES) ?? d.voice.ttsMode,
      ttsEndpoint: str(voiceRaw.ttsEndpoint, d.voice.ttsEndpoint),
      ttsModel: str(voiceRaw.ttsModel, d.voice.ttsModel),
      ttsVoice: str(voiceRaw.ttsVoice, d.voice.ttsVoice),
      ttsKeySet: bool(voiceRaw.ttsKeySet, d.voice.ttsKeySet),
      earlyPartial: bool(voiceRaw.earlyPartial, d.voice.earlyPartial),
      wakeWord: str(voiceRaw.wakeWord, d.voice.wakeWord).slice(0, 80),
      provider: voiceProviderRaw || d.voice.provider,
    },
    brain: {
      screenMaxEdge: num(brainRaw.screenMaxEdge, d.brain.screenMaxEdge, 320, 3840),
      jpegQuality: num(brainRaw.jpegQuality, d.brain.jpegQuality, 30, 95),
      maxSteps: num(brainRaw.maxSteps, d.brain.maxSteps, 1, 20),
      reflection: bool(brainRaw.reflection, d.brain.reflection),
      inactivityLockS: num(brainRaw.inactivityLockS, d.brain.inactivityLockS, 0, 86400),
      contextWindowTokens: num(brainRaw.contextWindowTokens, d.brain.contextWindowTokens, 4096, 2000000),
      contextRolloverPct: num(brainRaw.contextRolloverPct, d.brain.contextRolloverPct, 50, 90),
      prefillOnRollover: bool(brainRaw.prefillOnRollover, d.brain.prefillOnRollover),
      approvalTimeoutS: num(brainRaw.approvalTimeoutS, d.brain.approvalTimeoutS, 1, 600),
      proactiveScreenWatch: bool(brainRaw.proactiveScreenWatch, d.brain.proactiveScreenWatch),
      proactiveIntervalS: num(brainRaw.proactiveIntervalS, d.brain.proactiveIntervalS, 1, 300),
      proactiveChangeRatioPct: num(brainRaw.proactiveChangeRatioPct, d.brain.proactiveChangeRatioPct, 1, 100),
      proactiveCooldownS: num(brainRaw.proactiveCooldownS, d.brain.proactiveCooldownS, 0, 3600),
    },
    browser: {
      enabled: bool(browserRaw.enabled, d.browser.enabled),
      timeoutS: num(browserRaw.timeoutS, d.browser.timeoutS, 1, 120),
      maxPages: num(browserRaw.maxPages, d.browser.maxPages, 1, 4),
    },
    guard: {
      reviewMode: pickOneOf(guardRaw.reviewMode, GUARD_REVIEW_MODES) ?? d.guard.reviewMode,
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
    provider?: LlmProvider;
    protocol?: LlmProtocol;
    baseUrl?: string;
    model?: string;
    apiKey?: string;
    timeoutS?: number;
    /** Backend-only tuning fields; never returned by the public config. */
    maxTokensFast?: number;
    maxTokensSlow?: number;
    reasoningEffort?: string;
  };
  voice?: {
    enabled?: boolean;
    /** `http` is accepted at runtime as the legacy alias of `remote`. */
    asrMode?: VoiceMode;
    language?: string;
    asrEndpoint?: string;
    asrModel?: string;
    asrKey?: string;
    realtimeEnabled?: boolean;
    realtimeProvider?: RealtimeProvider;
    realtimeEndpoint?: string;
    realtimeModel?: string;
    realtimeKey?: string;
    ttsMode?: TtsMode;
    ttsEndpoint?: string;
    ttsModel?: string;
    ttsVoice?: string;
    ttsKey?: string;
    earlyPartial?: boolean;
    wakeWord?: string;
  };
  brain?: Partial<BrainConfig>;
  browser?: Partial<BrowserConfig>;
  guard?: Partial<GuardConfig>;
  appearance?: Partial<AppearanceConfig>;
  shortcut?: Partial<ShortcutConfig>;
  overlay?: Partial<OverlayConfig>;
}

/**
 * Single whitelist + normalization gate for `set_config` patches (renderer,
 * onboarding, tray). Unknown fields are dropped; every known backend field is
 * forwarded and numeric values are clamped to the backend bounds.
 */
export function normalizeConfigPatch(input: unknown): ConfigPatch | null {
  const src = asPlainObject(input);
  if (!src) return null;
  const patch: ConfigPatch = {};

  const llm = asPlainObject(src.llm);
  if (llm) {
    const out: NonNullable<ConfigPatch['llm']> = {};
    if (typeof llm.provider === 'string') {
      const value = pickOneOf(llm.provider.trim(), LLM_PROVIDERS);
      if (value) out.provider = value;
    }
    if (typeof llm.protocol === 'string') {
      const value = pickOneOf(llm.protocol.trim(), LLM_PROTOCOLS);
      if (value) out.protocol = value;
    }
    if (typeof llm.baseUrl === 'string') out.baseUrl = llm.baseUrl.trim();
    if (typeof llm.model === 'string') out.model = llm.model.trim();
    if (typeof llm.apiKey === 'string') out.apiKey = llm.apiKey;
    if (typeof llm.timeoutS === 'number' && Number.isFinite(llm.timeoutS)) {
      out.timeoutS = clampNum(llm.timeoutS, 5, 600);
    }
    if (typeof llm.maxTokensFast === 'number' && Number.isFinite(llm.maxTokensFast)) {
      out.maxTokensFast = clampNum(llm.maxTokensFast, 64, 8192);
    }
    if (typeof llm.maxTokensSlow === 'number' && Number.isFinite(llm.maxTokensSlow)) {
      out.maxTokensSlow = clampNum(llm.maxTokensSlow, 64, 16384);
    }
    if (typeof llm.reasoningEffort === 'string') out.reasoningEffort = llm.reasoningEffort.trim();
    if (Object.keys(out).length > 0) patch.llm = out;
  }

  const voice = asPlainObject(src.voice);
  if (voice) {
    const out: NonNullable<ConfigPatch['voice']> = {};
    if (typeof voice.enabled === 'boolean') out.enabled = voice.enabled;
    if (typeof voice.asrMode === 'string') {
      const mode = voice.asrMode.trim().toLowerCase();
      if (mode === 'local') out.asrMode = 'local';
      else if (mode === 'remote' || mode === 'http') out.asrMode = 'remote';
    }
    if (typeof voice.language === 'string') out.language = voice.language.trim();
    if (typeof voice.asrEndpoint === 'string') out.asrEndpoint = voice.asrEndpoint.trim();
    if (typeof voice.asrModel === 'string') out.asrModel = voice.asrModel.trim();
    if (typeof voice.asrKey === 'string') out.asrKey = voice.asrKey;
    if (typeof voice.realtimeEnabled === 'boolean') out.realtimeEnabled = voice.realtimeEnabled;
    const realtimeProvider = canonicalRealtimeProvider(voice.realtimeProvider);
    if (realtimeProvider) out.realtimeProvider = realtimeProvider;
    if (typeof voice.realtimeEndpoint === 'string') out.realtimeEndpoint = voice.realtimeEndpoint.trim();
    if (typeof voice.realtimeModel === 'string') out.realtimeModel = voice.realtimeModel.trim();
    if (typeof voice.realtimeKey === 'string') out.realtimeKey = voice.realtimeKey;
    const ttsMode = pickOneOf(
      typeof voice.ttsMode === 'string' ? voice.ttsMode.trim().toLowerCase() : voice.ttsMode,
      TTS_MODES,
    );
    if (ttsMode) out.ttsMode = ttsMode;
    if (typeof voice.ttsEndpoint === 'string') out.ttsEndpoint = voice.ttsEndpoint.trim();
    if (typeof voice.ttsModel === 'string') out.ttsModel = voice.ttsModel.trim();
    if (typeof voice.ttsVoice === 'string') out.ttsVoice = voice.ttsVoice.trim();
    if (typeof voice.ttsKey === 'string') out.ttsKey = voice.ttsKey;
    if (typeof voice.earlyPartial === 'boolean') out.earlyPartial = voice.earlyPartial;
    if (typeof voice.wakeWord === 'string') out.wakeWord = voice.wakeWord.trim().slice(0, 80);
    if (Object.keys(out).length > 0) patch.voice = out;
  }

  const brain = asPlainObject(src.brain);
  if (brain) {
    const out: Partial<BrainConfig> = {};
    const takeNumber = (
      key:
        | 'screenMaxEdge'
        | 'jpegQuality'
        | 'maxSteps'
        | 'inactivityLockS'
        | 'contextWindowTokens'
        | 'contextRolloverPct'
        | 'approvalTimeoutS'
        | 'proactiveIntervalS'
        | 'proactiveChangeRatioPct'
        | 'proactiveCooldownS',
      min: number,
      max: number,
    ): void => {
      const value = brain[key];
      if (typeof value === 'number' && Number.isFinite(value)) out[key] = clampNum(value, min, max);
    };
    takeNumber('screenMaxEdge', 320, 3840);
    takeNumber('jpegQuality', 30, 95);
    takeNumber('maxSteps', 1, 20);
    takeNumber('inactivityLockS', 0, 86400);
    takeNumber('contextWindowTokens', 4096, 2000000);
    takeNumber('contextRolloverPct', 50, 90);
    takeNumber('approvalTimeoutS', 1, 600);
    takeNumber('proactiveIntervalS', 1, 300);
    takeNumber('proactiveChangeRatioPct', 1, 100);
    takeNumber('proactiveCooldownS', 0, 3600);
    if (typeof brain.reflection === 'boolean') out.reflection = brain.reflection;
    if (typeof brain.prefillOnRollover === 'boolean') out.prefillOnRollover = brain.prefillOnRollover;
    if (typeof brain.proactiveScreenWatch === 'boolean') out.proactiveScreenWatch = brain.proactiveScreenWatch;
    if (Object.keys(out).length > 0) patch.brain = out;
  }

  const browser = asPlainObject(src.browser);
  if (browser) {
    const out: Partial<BrowserConfig> = {};
    if (typeof browser.enabled === 'boolean') out.enabled = browser.enabled;
    if (typeof browser.timeoutS === 'number' && Number.isFinite(browser.timeoutS)) {
      out.timeoutS = clampNum(browser.timeoutS, 1, 120);
    }
    if (typeof browser.maxPages === 'number' && Number.isFinite(browser.maxPages)) {
      out.maxPages = clampNum(browser.maxPages, 1, 4);
    }
    if (Object.keys(out).length > 0) patch.browser = out;
  }

  const guard = asPlainObject(src.guard);
  if (guard) {
    const out: Partial<GuardConfig> = {};
    const reviewMode = pickOneOf(
      typeof guard.reviewMode === 'string' ? guard.reviewMode.trim().toLowerCase() : guard.reviewMode,
      GUARD_REVIEW_MODES,
    );
    if (reviewMode) out.reviewMode = reviewMode;
    if (Object.keys(out).length > 0) patch.guard = out;
  }

  const appearance = asPlainObject(src.appearance);
  if (appearance) {
    const out: Partial<AppearanceConfig> = {};
    if (appearance.theme === 'auto' || appearance.theme === 'dark' || appearance.theme === 'light') {
      out.theme = appearance.theme;
    }
    if (appearance.position === 'top' || appearance.position === 'bottom') out.position = appearance.position;
    if (Object.keys(out).length > 0) patch.appearance = out;
  }

  const shortcut = asPlainObject(src.shortcut);
  if (shortcut && typeof shortcut.toggle === 'string' && shortcut.toggle.trim()) {
    patch.shortcut = { toggle: shortcut.toggle.trim() };
  }

  const overlay = asPlainObject(src.overlay);
  if (overlay) {
    const out: Partial<OverlayConfig> = {};
    if (typeof overlay.ttl === 'number' && Number.isFinite(overlay.ttl)) {
      out.ttl = clampNum(overlay.ttl, 500, 600000);
    }
    if (Object.keys(out).length > 0) patch.overlay = out;
  }

  return Object.keys(patch).length > 0 ? patch : null;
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
  /** Active backend voice provider (e.g. `local`, `http`, `openai-realtime`, `gemini-live`, `stream`). */
  provider?: string;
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
    provider: typeof root.provider === 'string' && root.provider.trim() ? root.provider.trim() : 'local',
    downloading,
    error: typeof root.error === 'string' && root.error ? root.error : null,
  };
}
