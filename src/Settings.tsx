/**
 * Settings — Opensky-style stacked pages inside the floating bar window.
 *
 * The main page is a plain list (title, one-line value, chevron) with an ask
 * bar on top. Sub-pages slide in with a round back button; every control is a
 * compact row with hairline dividers instead of cards.
 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import {
  SETTINGS_TITLES,
  themeLabel,
  type Appearance,
  type BarPosition,
  type ConfigPatch,
  type HistoryDetailEvent,
  type PublicConfig,
  type SettingsPage,
  type TestLlmPayload,
  type TestResultEvent,
  type ThemeMode,
  type VoiceEvent,
  type VoiceMode,
} from './types';
import {
  IconBack,
  IconCheck,
  IconChevron,
  IconClose,
  IconExternal,
  IconFolder,
  IconMic,
  IconMicOff,
  IconPower,
  IconRefresh,
  IconTrash,
  IconWarn,
} from './icons';
import { Empty, Logo, Spinner, formatWhen, historyStatusLabel, memoryKindLabel } from './ui';
import { PROVIDER_LINKS, ProviderIcon } from './providers';
import './settings.css';

export interface SettingsHistoryState {
  items: import('./types').HistoryItem[] | null;
  loading: boolean;
  error: string | null;
  detail: HistoryDetailEvent | null;
  detailLoading: boolean;
  detailError: string | null;
}

export interface SettingsMemoryState {
  items: import('./types').MemoryItem[] | null;
  loading: boolean;
  error: string | null;
}

export interface SettingsProps {
  stack: SettingsPage[];
  config: PublicConfig;
  voice: VoiceEvent;
  shortcut: import('./types').ShortcutInfo;
  testResult: TestResultEvent | null;
  history: SettingsHistoryState;
  memory: SettingsMemoryState;
  appearancePreview: Appearance | null;
  productVersion: string;
  githubUrl: string;
  dataDir: string;
  onNavigate: (page: SettingsPage) => void;
  onBack: () => void;
  onClose: () => void;
  onSave: (patch: ConfigPatch) => void;
  onTestLlm: (payload: TestLlmPayload) => void;
  onClearTestResult: () => void;
  onRequestHistory: () => void;
  onRequestHistoryDetail: (id: string) => void;
  onClearHistoryDetail: () => void;
  onClearHistory: () => void;
  onRequestMemory: () => void;
  onDeleteMemory: (id: number) => void;
  onClearMemory: () => void;
  onPreviewAppearance: (appearance: Appearance | null) => void;
  onOpenDataDir: () => void;
  onOpenExternal: (url: string) => void;
  onQuit: () => void;
  /** Send text from the ask bar in the settings header. */
  onAsk: (text: string) => void;
  /** Toggle voice on/off from the microphone button in the header. */
  onToggleVoice: () => void;
}

function voiceStatusInfo(voice: VoiceEvent): { status: string; detail: string } {
  if (!voice.enabled) return { status: 'off', detail: '语音功能已关闭' };
  if (voice.error) return { status: 'error', detail: voice.error };
  if (voice.downloading) {
    return {
      status: 'downloading',
      detail: `正在下载 ${voice.downloading.file} · ${Math.round(voice.downloading.progress * 100)}%`,
    };
  }
  if (voice.asrReady) {
    return { status: 'ready', detail: voice.mode === 'remote' ? '远程识别已就绪' : '离线识别模型已就绪' };
  }
  return { status: 'loading', detail: '正在加载语音模型…' };
}

/* ------------------------------------------------------------------ */
/* Small controls                                                      */
/* ------------------------------------------------------------------ */

function Switch({
  checked,
  onChange,
  label,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      className={`rd-set-switch${checked ? ' is-on' : ''}`}
      onClick={() => onChange(!checked)}
    >
      <span className="rd-set-switch-knob" />
    </button>
  );
}

function Seg<T extends string>({
  value,
  options,
  onChange,
  label,
}: {
  value: T;
  options: Array<{ value: T; label: string }>;
  onChange: (value: T) => void;
  label: string;
}) {
  return (
    <div className="rd-set-seg" role="radiogroup" aria-label={label}>
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={active}
            className={`rd-set-seg-btn${active ? ' is-active' : ''}`}
            onClick={() => onChange(option.value)}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

function SaveBar({
  dirty,
  saved,
  error,
  onSave,
}: {
  dirty: boolean;
  saved: boolean;
  error?: string | null;
  onSave: () => void;
}) {
  return (
    <div className="rd-set-savebar">
      <span
        className={`rd-set-save-status${error ? ' is-err' : saved && !dirty ? ' is-ok' : ''}`}
        role="status"
      >
        {error ? (
          <>
            <IconWarn size={12} /> {error}
          </>
        ) : saved && !dirty ? (
          <>
            <IconCheck size={12} /> 已保存
          </>
        ) : dirty ? (
          '有未保存的修改'
        ) : (
          ''
        )}
      </span>
      <button
        type="button"
        className="rd-set-save-btn"
        onClick={onSave}
        disabled={!dirty || Boolean(error)}
      >
        保存并生效
      </button>
    </div>
  );
}

function NavRow({
  title,
  sub,
  value,
  onClick,
  danger,
}: {
  title: string;
  sub?: string;
  value?: ReactNode;
  onClick: () => void;
  danger?: boolean;
}) {
  return (
    <button
      type="button"
      className={`rd-set-row${danger ? ' rd-set-row--danger' : ''}`}
      onClick={onClick}
    >
      <span className="rd-set-row-main">
        <span className="rd-set-row-title">{title}</span>
        {sub ? <span className="rd-set-row-sub">{sub}</span> : null}
      </span>
      {value !== undefined ? <span className="rd-set-row-value">{value}</span> : null}
      <span className="rd-set-row-chevron" aria-hidden="true">
        <IconChevron size={15} />
      </span>
    </button>
  );
}

function ToggleRow({
  title,
  sub,
  checked,
  onChange,
  label,
}: {
  title: string;
  sub?: string;
  checked: boolean;
  onChange: (next: boolean) => void;
  label?: string;
}) {
  return (
    <div className="rd-set-row rd-set-row--static">
      <span className="rd-set-row-main">
        <span className="rd-set-row-title">{title}</span>
        {sub ? <span className="rd-set-row-sub">{sub}</span> : null}
      </span>
      <Switch checked={checked} onChange={onChange} label={label ?? title} />
    </div>
  );
}

function Field({
  label,
  htmlFor,
  hint,
  children,
}: {
  label: string;
  htmlFor?: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <div className="rd-set-field">
      <label className="rd-set-field-label" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
      {hint ? <span className="rd-set-field-hint">{hint}</span> : null}
    </div>
  );
}

function NumberRow({
  title,
  sub,
  id,
  value,
  onChange,
  min,
  max,
  step,
  unit,
}: {
  title: string;
  sub?: string;
  id: string;
  value: string;
  onChange: (next: string) => void;
  min: number;
  max: number;
  step: number;
  unit: string;
}) {
  return (
    <div className="rd-set-row rd-set-row--static">
      <span className="rd-set-row-main">
        <span className="rd-set-row-title">{title}</span>
        {sub ? <span className="rd-set-row-sub">{sub}</span> : null}
      </span>
      <span className="rd-set-num">
        <input
          id={id}
          className="rd-set-input rd-set-input--num"
          type="number"
          min={min}
          max={max}
          step={step}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
        <span className="rd-set-num-unit">{unit}</span>
      </span>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Shell                                                               */
/* ------------------------------------------------------------------ */

export function SettingsSheet(props: SettingsProps) {
  const page = props.stack[props.stack.length - 1] ?? 'main';
  const isRoot = page === 'main';
  const navRef = useRef<{
    len: number;
    page: SettingsPage;
    dir: 'fwd' | 'back' | 'none';
  }>({ len: props.stack.length, page, dir: 'none' });
  let dir: 'fwd' | 'back' | 'none' = 'none';
  if (page !== navRef.current.page) {
    dir = props.stack.length >= navRef.current.len ? 'fwd' : 'back';
  } else {
    dir = navRef.current.dir;
  }
  navRef.current = { len: props.stack.length, page, dir };

  return (
    <div className="rd-set" data-page={page}>
      {isRoot ? (
        <HomeHeader {...props} />
      ) : (
        <div className="rd-set-head" key={`head-${page}`}>
          <button type="button" className="rd-set-round" onClick={props.onBack} aria-label="返回" title="返回">
            <IconBack size={16} />
          </button>
          <h2 className="rd-set-title">{SETTINGS_TITLES[page]}</h2>
        </div>
      )}
      <div className={`rd-set-pages rd-set-pages--${dir}`} key={page}>
        {page === 'main' && <SettingsHome {...props} />}
        {page === 'ai' && <AiPage {...props} />}
        {page === 'voice' && <VoicePage {...props} />}
        {page === 'thinking' && <ThinkingPage {...props} />}
        {page === 'appearance' && <AppearancePage {...props} />}
        {page === 'shortcut' && <ShortcutPage {...props} />}
        {page === 'memory' && <MemoryPage {...props} />}
        {page === 'history' && <HistoryPage {...props} />}
        {page === 'more' && <MorePage {...props} />}
      </div>
    </div>
  );
}

function HomeHeader(props: SettingsProps) {
  const [ask, setAsk] = useState('');
  const send = (): void => {
    const text = ask.trim();
    if (!text) return;
    setAsk('');
    props.onAsk(text);
  };
  return (
    <div className="rd-set-ask">
      <Logo size={26} />
      <input
        className="rd-set-ask-input"
        type="text"
        value={ask}
        placeholder="问问 Reskydive…"
        aria-label="输入指令"
        onChange={(e) => setAsk(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            send();
          }
          if (e.key === 'Escape') {
            e.preventDefault();
            props.onClose();
          }
        }}
        autoComplete="off"
        spellCheck={false}
      />
      <button
        type="button"
        className={`rd-set-mic${props.voice.enabled ? ' is-on' : ''}`}
        onClick={props.onToggleVoice}
        aria-label={props.voice.enabled ? '关闭语音' : '开启语音'}
        title={props.voice.enabled ? '关闭语音' : '开启语音'}
      >
        {props.voice.enabled ? <IconMic size={16} /> : <IconMicOff size={16} />}
      </button>
      <button
        type="button"
        className="rd-set-close"
        onClick={props.onClose}
        aria-label="收起设置"
        title="收起（Esc）"
      >
        <IconClose size={13} />
      </button>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Main page                                                           */
/* ------------------------------------------------------------------ */

function SettingsHome(props: SettingsProps) {
  const { config, voice, shortcut, history, memory } = props;
  const theme = themeLabel(config.appearance.theme);
  const position = config.appearance.position === 'bottom' ? '底部' : '顶部';
  const keys = shortcut.shortcut
    .split('+')
    .map((part) => part.trim())
    .filter(Boolean)
    .map((key) => (key === 'Space' ? '空格' : key))
    .join(' + ');
  const voiceSummary = !voice.enabled
    ? '已关闭'
    : voice.error
      ? '需要检查'
      : voice.asrReady
        ? `已开启 · ${voice.mode === 'remote' ? '远程识别' : '离线识别'}`
        : '正在准备模型';

  const rows: Array<{ page: SettingsPage; title: string; sub?: string; value?: string }> = [
    { page: 'ai', title: '你的 AI', sub: config.llm.apiKeySet ? config.llm.model || '已配置' : '尚未配置' },
    { page: 'voice', title: '语音', sub: voiceSummary },
    {
      page: 'thinking',
      title: '思考',
      sub: config.brain.reflection
        ? `最多 ${config.brain.maxSteps} 步 · 结束前反思`
        : `最多 ${config.brain.maxSteps} 步`,
    },
    { page: 'appearance', title: '外观', sub: `${theme} · 浮条在${position}` },
    { page: 'shortcut', title: '快捷键', sub: keys ? `${keys} 呼出 / 收起` : undefined },
    { page: 'memory', title: '记忆', sub: memory.items ? `${memory.items.length} 条` : '常用与习惯' },
    {
      page: 'history',
      title: '历史记录',
      sub: history.items ? `${history.items.length} 条` : '回看每一次任务',
    },
    { page: 'more', title: '更多', value: `版本 ${props.productVersion}` },
  ];

  return (
    <div className="rd-set-home">
      <div className="rd-set-list rd-set-list--home">
        {rows.map((row) => (
          <button key={row.page} type="button" className="rd-set-row" onClick={() => props.onNavigate(row.page)}>
            <span className="rd-set-row-main">
              <span className="rd-set-row-title">{row.title}</span>
              {row.sub ? <span className="rd-set-row-sub">{row.sub}</span> : null}
            </span>
            {row.value ? <span className="rd-set-row-value">{row.value}</span> : null}
            <span className="rd-set-row-chevron" aria-hidden="true">
              <IconChevron size={15} />
            </span>
          </button>
        ))}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 你的 AI                                                             */
/* ------------------------------------------------------------------ */

function AiPage(props: SettingsProps) {
  const { config } = props;
  const [baseUrl, setBaseUrl] = useState(config.llm.baseUrl);
  const [model, setModel] = useState(config.llm.model);
  const [apiKey, setApiKey] = useState('');
  const [timeoutS, setTimeoutS] = useState(String(config.llm.timeoutS));
  const [showKey, setShowKey] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [saved, setSaved] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testError, setTestError] = useState<string | null>(null);

  useEffect(() => {
    if (props.testResult) {
      setTesting(false);
      setTestError(null);
    }
  }, [props.testResult]);

  useEffect(() => {
    if (!testing) return;
    const timer = window.setTimeout(() => {
      setTesting(false);
      setTestError('测试超时：本地服务没有响应 test_llm。');
    }, 15000);
    return () => window.clearTimeout(timer);
  }, [testing]);

  const touch = (): void => {
    setDirty(true);
    setSaved(false);
  };

  const timeoutNumber = Math.round(Number(timeoutS));
  const timeoutValid = Number.isFinite(timeoutNumber) && timeoutNumber >= 5 && timeoutNumber <= 600;
  const urlValid = baseUrl.trim().length > 0;
  const modelValid = model.trim().length > 0;
  const validation = !urlValid
    ? '请填写接口地址'
    : !modelValid
      ? '请填写模型名'
      : !timeoutValid
        ? '超时需在 5–600 秒之间'
        : null;

  const save = (): void => {
    if (validation) return;
    const llm: NonNullable<ConfigPatch['llm']> = {
      baseUrl: baseUrl.trim(),
      model: model.trim(),
      timeoutS: timeoutNumber,
    };
    if (apiKey.trim()) llm.apiKey = apiKey.trim();
    props.onSave({ llm });
    setDirty(false);
    setSaved(true);
    setApiKey('');
  };

  const test = (): void => {
    if (testing || !urlValid || !modelValid) return;
    setTesting(true);
    setTestError(null);
    props.onClearTestResult();
    props.onTestLlm({
      baseUrl: baseUrl.trim(),
      model: model.trim(),
      ...(apiKey.trim() ? { apiKey: apiKey.trim() } : {}),
    });
  };

  return (
    <div className="rd-set-page rd-set-page--form">
      <p className="rd-set-lead">支持各类密钥，以下模型可点击前往对应平台获取。</p>
      <div className="rd-providers">
        <div className="rd-provider-grid">
          {PROVIDER_LINKS.map((provider) => (
            <button
              key={provider.id}
              type="button"
              className="rd-provider-btn"
              onClick={() => props.onOpenExternal(provider.url)}
              title={`前往 ${provider.name} 平台获取 API Key`}
            >
              <ProviderIcon id={provider.id} size={22} />
              <span className="rd-provider-name">{provider.name}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="rd-set-form">
        <Field label="接口地址" htmlFor="rd-ai-url">
          <input
            id="rd-ai-url"
            className="rd-set-input"
            type="text"
            value={baseUrl}
            placeholder="https://api.example.com/v1"
            onChange={(e) => {
              setBaseUrl(e.target.value);
              touch();
            }}
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
        <div className="rd-set-form-row">
          <Field label="模型" htmlFor="rd-ai-model">
            <input
              id="rd-ai-model"
              className="rd-set-input"
              type="text"
              value={model}
              placeholder="deepseek-v4.1-flash"
              onChange={(e) => {
                setModel(e.target.value);
                touch();
              }}
              autoComplete="off"
              spellCheck={false}
            />
          </Field>
          <Field label="超时" htmlFor="rd-ai-timeout">
            <div className="rd-set-input-row">
              <input
                id="rd-ai-timeout"
                className="rd-set-input"
                type="number"
                min={5}
                max={600}
                step={5}
                value={timeoutS}
                onChange={(e) => {
                  setTimeoutS(e.target.value);
                  touch();
                }}
              />
              <span className="rd-set-input-suffix">秒</span>
            </div>
          </Field>
        </div>
        <Field label="API Key" htmlFor="rd-ai-key">
          <div className="rd-set-input-row">
            <input
              id="rd-ai-key"
              className="rd-set-input"
              type={showKey ? 'text' : 'password'}
              value={apiKey}
              placeholder={config.llm.apiKeySet ? '已保存，留空保持不变' : '粘贴 API Key'}
              onChange={(e) => {
                setApiKey(e.target.value);
                touch();
              }}
              autoComplete="off"
              spellCheck={false}
            />
            <button
              type="button"
              className="rd-set-ghost rd-set-ghost--sm"
              onClick={() => setShowKey((v) => !v)}
              aria-label={showKey ? '隐藏 API Key' : '显示 API Key'}
            >
              {showKey ? '隐藏' : '显示'}
            </button>
          </div>
        </Field>
      </div>

      <div className="rd-set-tester">
        <button type="button" className="rd-set-ghost" onClick={test} disabled={testing || !urlValid || !modelValid}>
          {testing ? '测试中…' : '测试连接'}
        </button>
        {testing ? (
          <span className="rd-set-test-result" role="status">
            <Spinner size={12} /> 正在测试连接…
          </span>
        ) : props.testResult ? (
          <span
            className={`rd-set-test-result${props.testResult.ok ? ' is-ok' : ' is-err'}`}
            role="status"
          >
            {props.testResult.ok ? <IconCheck size={12} /> : <IconWarn size={12} />}
            {props.testResult.message || (props.testResult.ok ? '连接成功' : '连接失败')}
          </span>
        ) : testError ? (
          <span className="rd-set-test-result is-err" role="alert">
            <IconWarn size={12} /> {testError}
          </span>
        ) : null}
      </div>

      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 语音                                                                */
/* ------------------------------------------------------------------ */

function VoicePage(props: SettingsProps) {
  const { config, voice } = props;
  const [enabled, setEnabled] = useState(config.voice.enabled);
  const [mode, setMode] = useState<VoiceMode>(config.voice.asrMode);
  const [language, setLanguage] = useState(['zh', 'en'].includes(config.voice.language) ? config.voice.language : '');
  const [endpoint, setEndpoint] = useState(config.voice.asrEndpoint);
  const [asrModel, setAsrModel] = useState(config.voice.asrModel);
  const [asrKey, setAsrKey] = useState('');
  const [dirty, setDirty] = useState(false);
  const [saved, setSaved] = useState(false);
  const status = voiceStatusInfo(voice);

  const touch = (): void => {
    setDirty(true);
    setSaved(false);
  };

  const remoteInvalid = mode === 'remote' && (!endpoint.trim() || !asrModel.trim());
  const validation = remoteInvalid ? '远程识别需要填写接口地址与模型' : null;

  const save = (): void => {
    if (validation) return;
    const patch: NonNullable<ConfigPatch['voice']> = {
      enabled,
      asrMode: mode,
      language,
    };
    if (mode === 'remote') {
      patch.asrEndpoint = endpoint.trim();
      patch.asrModel = asrModel.trim();
      if (asrKey.trim()) patch.asrKey = asrKey.trim();
    }
    props.onSave({ voice: patch });
    setDirty(false);
    setSaved(true);
    setAsrKey('');
  };

  return (
    <div className="rd-set-page">
      <div className="rd-set-list">
        <ToggleRow
          title="语音"
          sub="打字不方便时，直接说。"
          checked={enabled}
          onChange={(next) => {
            setEnabled(next);
            touch();
          }}
          label="启用语音"
        />
        <div className="rd-set-row rd-set-row--static">
          <span className="rd-set-row-main">
            <span className="rd-set-row-title">听写方式</span>
            <span className="rd-set-row-sub">
              {mode === 'local' ? '离线识别，录音不离开本机。' : '远程识别，使用你配置的语音接口。'}
            </span>
          </span>
          <Seg<VoiceMode>
            label="识别方式"
            value={mode}
            options={[
              { value: 'local', label: '离线' },
              { value: 'remote', label: '远程' },
            ]}
            onChange={(next) => {
              setMode(next);
              touch();
            }}
          />
        </div>
        <div className="rd-set-row rd-set-row--static">
          <span className="rd-set-row-main">
            <span className="rd-set-row-title">识别语言</span>
            <span className="rd-set-row-sub">自动判断中文和英文。</span>
          </span>
          <select
            id="rd-voice-lang"
            className="rd-set-select"
            aria-label="识别语言"
            value={language}
            onChange={(e) => {
              setLanguage(e.target.value);
              touch();
            }}
          >
            <option value="">自动</option>
            <option value="zh">中文</option>
            <option value="en">English</option>
          </select>
        </div>
      </div>

      <div className="rd-set-status">
        <span className="rd-set-status-dot" data-status={status.status} aria-hidden="true" />
        <span className="rd-set-status-text">{status.detail}</span>
      </div>
      {voice.downloading ? (
        <div className="rd-set-progress" aria-hidden="true">
          <span style={{ width: `${Math.round(voice.downloading.progress * 100)}%` }} />
        </div>
      ) : null}

      {mode === 'remote' ? (
        <div className="rd-set-form">
          <Field label="语音接口地址" htmlFor="rd-voice-endpoint" hint="OpenAI 兼容的 /audio/transcriptions 地址。">
            <input
              id="rd-voice-endpoint"
              className="rd-set-input"
              type="text"
              value={endpoint}
              onChange={(e) => {
                setEndpoint(e.target.value);
                touch();
              }}
              placeholder="https://api.example.com/v1/audio/transcriptions"
              autoComplete="off"
              spellCheck={false}
            />
          </Field>
          <div className="rd-set-form-row">
            <Field label="语音模型" htmlFor="rd-voice-model">
              <input
                id="rd-voice-model"
                className="rd-set-input"
                type="text"
                value={asrModel}
                onChange={(e) => {
                  setAsrModel(e.target.value);
                  touch();
                }}
                placeholder="whisper-1"
                autoComplete="off"
                spellCheck={false}
              />
            </Field>
            <Field label="语音 API Key" htmlFor="rd-voice-key">
              <input
                id="rd-voice-key"
                className="rd-set-input"
                type="password"
                value={asrKey}
                onChange={(e) => {
                  setAsrKey(e.target.value);
                  touch();
                }}
                placeholder={config.voice.asrKeySet ? '已保存，留空不变' : '粘贴语音服务的 Key'}
                autoComplete="off"
                spellCheck={false}
              />
            </Field>
          </div>
        </div>
      ) : null}

      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 思考                                                                */
/* ------------------------------------------------------------------ */

function ThinkingPage(props: SettingsProps) {
  const { config } = props;
  const [reflection, setReflection] = useState(config.brain.reflection);
  const [maxSteps, setMaxSteps] = useState(String(config.brain.maxSteps));
  const [screenMaxEdge, setScreenMaxEdge] = useState(String(config.brain.screenMaxEdge));
  const [dirty, setDirty] = useState(false);
  const [saved, setSaved] = useState(false);

  const touch = (): void => {
    setDirty(true);
    setSaved(false);
  };

  const stepsNum = Math.round(Number(maxSteps));
  const edgeNum = Math.round(Number(screenMaxEdge));
  const stepsValid = Number.isFinite(stepsNum) && stepsNum >= 1 && stepsNum <= 200;
  const edgeValid = Number.isFinite(edgeNum) && edgeNum >= 320 && edgeNum <= 4096;
  const validation = !stepsValid ? '最多步数需在 1–200 之间' : !edgeValid ? '屏幕边长需在 320–4096 之间' : null;

  const save = (): void => {
    if (validation) return;
    props.onSave({ brain: { reflection, maxSteps: stepsNum, screenMaxEdge: edgeNum } });
    setDirty(false);
    setSaved(true);
  };

  return (
    <div className="rd-set-page">
      <div className="rd-set-list">
        <ToggleRow
          title="结束前反思验证"
          sub="任务结束前回头看一眼，确认结果符合要求。"
          checked={reflection}
          onChange={(next) => {
            setReflection(next);
            touch();
          }}
          label="结束前反思验证"
        />
        <NumberRow
          title="最多步数"
          sub="一次任务最多执行多少步操作，防止陷入循环。"
          id="rd-think-steps"
          value={maxSteps}
          min={1}
          max={200}
          step={1}
          unit="步"
          onChange={(next) => {
            setMaxSteps(next);
            touch();
          }}
        />
        <NumberRow
          title="屏幕边长"
          sub="截图按这个边长等比缩放后发送，越大越准，也越费 token。"
          id="rd-think-edge"
          value={screenMaxEdge}
          min={320}
          max={4096}
          step={64}
          unit="像素"
          onChange={(next) => {
            setScreenMaxEdge(next);
            touch();
          }}
        />
      </div>
      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 外观                                                                */
/* ------------------------------------------------------------------ */

function AppearancePage(props: SettingsProps) {
  const current = props.appearancePreview ?? props.config.appearance;
  const [theme, setTheme] = useState<ThemeMode>(current.theme);
  const [position, setPosition] = useState<BarPosition>(current.position);
  const [dirty, setDirty] = useState(false);
  const [saved, setSaved] = useState(false);

  const update = (next: Partial<Appearance>): void => {
    const merged: Appearance = {
      theme: next.theme ?? theme,
      position: next.position ?? position,
    };
    setTheme(merged.theme);
    setPosition(merged.position);
    setDirty(true);
    setSaved(false);
    props.onPreviewAppearance(merged);
  };

  const save = (): void => {
    props.onSave({ appearance: { theme, position } });
    setDirty(false);
    setSaved(true);
  };

  return (
    <div className="rd-set-page">
      <div className="rd-set-list">
        <div className="rd-set-row rd-set-row--static">
          <span className="rd-set-row-main">
            <span className="rd-set-row-title">主题</span>
            <span className="rd-set-row-sub">跟随系统时随 Windows 深浅色切换。</span>
          </span>
          <Seg<ThemeMode>
            label="主题"
            value={theme}
            options={[
              { value: 'auto', label: '自动' },
              { value: 'dark', label: '深色' },
              { value: 'light', label: '浅色' },
            ]}
            onChange={(next) => update({ theme: next })}
          />
        </div>
        <div className="rd-set-row rd-set-row--static">
          <span className="rd-set-row-main">
            <span className="rd-set-row-title">浮条位置</span>
            <span className="rd-set-row-sub">按住浮条拖动可以改位置，偏移会记在本机。</span>
          </span>
          <Seg<BarPosition>
            label="浮条位置"
            value={position}
            options={[
              { value: 'top', label: '顶部' },
              { value: 'bottom', label: '底部' },
            ]}
            onChange={(next) => update({ position: next })}
          />
        </div>
      </div>
      <p className="rd-set-hint">画面上的批注由透明叠加层绘制，不会出现在截图里。</p>
      <SaveBar dirty={dirty} saved={saved} onSave={save} />
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 快捷键                                                              */
/* ------------------------------------------------------------------ */

function ShortcutPage(props: SettingsProps) {
  const { shortcut } = props;
  const keys = shortcut.shortcut
    .split('+')
    .map((part) => part.trim())
    .filter(Boolean);
  const configuredKeys = shortcut.configured
    .split('+')
    .map((part) => part.trim())
    .filter(Boolean);
  const hint = shortcut.registered
    ? '当前生效的系统级快捷键，任何窗口下都能按。'
    : shortcut.shortcut !== shortcut.configured
      ? `${shortcut.configured} 被其他应用占用，已改用 ${shortcut.shortcut}。`
      : `${shortcut.configured} 注册失败，可能被其他应用占用；可从托盘菜单显示浮条。`;

  return (
    <div className="rd-set-page">
      <div className="rd-set-list">
        <div className="rd-set-row rd-set-row--static">
          <span className="rd-set-row-main">
            <span className="rd-set-row-title">显示 / 隐藏浮条</span>
            <span className="rd-set-row-sub">{hint}</span>
          </span>
          <span className="rd-set-kbd-row">
            {keys.map((key, index) => (
              <span key={`${key}-${index}`} className="rd-set-kbd-group">
                {index > 0 ? <span className="rd-set-kbd-plus">+</span> : null}
                <kbd className="rd-set-kbd">{key === 'Space' ? '空格' : key}</kbd>
              </span>
            ))}
          </span>
        </div>
        {shortcut.shortcut !== shortcut.configured ? (
          <div className="rd-set-row rd-set-row--static">
            <span className="rd-set-row-main">
              <span className="rd-set-row-title">默认快捷键</span>
              <span className="rd-set-row-sub">未被占用时会优先使用这一组。</span>
            </span>
            <span className="rd-set-kbd-row">
              {configuredKeys.map((key, index) => (
                <span key={`${key}-${index}`} className="rd-set-kbd-group">
                  {index > 0 ? <span className="rd-set-kbd-plus">+</span> : null}
                  <kbd className="rd-set-kbd">{key === 'Space' ? '空格' : key}</kbd>
                </span>
              ))}
            </span>
          </div>
        ) : null}
        <div className="rd-set-row rd-set-row--static">
          <span className="rd-set-row-main">
            <span className="rd-set-row-title">中止或收起</span>
            <span className="rd-set-row-sub">先停掉当前任务；空闲时收起浮条。</span>
          </span>
          <span className="rd-set-kbd-row">
            <kbd className="rd-set-kbd">Esc</kbd>
          </span>
        </div>
      </div>
      <p className="rd-set-hint">审批时按 Esc 等同不允许。浮条隐藏后，右键托盘图标可以重新显示它。</p>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 记忆                                                                */
/* ------------------------------------------------------------------ */

function MemoryPage(props: SettingsProps) {
  const { memory } = props;
  const [confirmClear, setConfirmClear] = useState(false);

  useEffect(() => {
    props.onRequestMemory();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!confirmClear) return;
    const timer = window.setTimeout(() => setConfirmClear(false), 4000);
    return () => window.clearTimeout(timer);
  }, [confirmClear]);

  const items = memory.items ?? [];
  const shown = items.slice(0, 5);

  return (
    <div className="rd-set-page">
      <p className="rd-set-lead">
        记住常用说法、发送对象和习惯，下次直接接着用。密码、密钥和验证码不会被记下来。
      </p>
      {memory.loading && !memory.items ? (
        <div className="rd-set-loading" role="status">
          <Spinner size={13} /> 正在读取记忆…
        </div>
      ) : memory.error && !memory.items ? (
        <div className="rd-set-error" role="alert">
          <IconWarn size={13} /> {memory.error}
        </div>
      ) : shown.length === 0 ? (
        <Empty>还没有任何记忆。完成几次任务后，值得记住的事会放在这里。</Empty>
      ) : (
        <div className="rd-set-mem-list">
          {shown.map((item) => (
            <div key={item.id} className="rd-set-mem">
              <span className="rd-set-mem-main">
                <span className="rd-set-mem-text">{item.text}</span>
                <span className="rd-set-mem-meta">
                  {memoryKindLabel(item.kind)}
                  {item.createdAt ? ` · ${formatWhen(item.createdAt)}` : ''}
                </span>
              </span>
              <button
                type="button"
                className="rd-set-icon-btn"
                onClick={() => props.onDeleteMemory(item.id)}
                aria-label="删除这条记忆"
                title="删除这条记忆"
              >
                <IconTrash size={14} />
              </button>
            </div>
          ))}
        </div>
      )}
      {items.length > 5 ? <p className="rd-set-hint">仅显示最近 5 条，共 {items.length} 条。</p> : null}
      <div className="rd-set-actions">
        <button
          type="button"
          className="rd-set-ghost"
          onClick={() => {
            setConfirmClear(false);
            props.onRequestMemory();
          }}
        >
          <IconRefresh size={13} /> 刷新
        </button>
        <button
          type="button"
          className={`rd-set-ghost${confirmClear ? ' is-danger' : ''}`}
          onClick={() => {
            if (!confirmClear) {
              setConfirmClear(true);
              return;
            }
            setConfirmClear(false);
            props.onClearMemory();
          }}
          disabled={!memory.items || memory.items.length === 0}
        >
          {confirmClear ? '再点一次确认清空' : '清空记忆'}
        </button>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 历史记录                                                            */
/* ------------------------------------------------------------------ */

function HistoryPage(props: SettingsProps) {
  const { history } = props;
  const [confirmClear, setConfirmClear] = useState(false);

  useEffect(() => {
    if (history.items === null && !history.loading) props.onRequestHistory();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!confirmClear) return;
    const timer = window.setTimeout(() => setConfirmClear(false), 4000);
    return () => window.clearTimeout(timer);
  }, [confirmClear]);

  if (history.detail || history.detailLoading || history.detailError) {
    return (
      <div className="rd-set-page">
        <button
          type="button"
          className="rd-set-back-link"
          onClick={() => {
            props.onClearHistoryDetail();
          }}
        >
          <IconBack size={13} /> 返回列表
        </button>
        {history.detailLoading && !history.detail ? (
          <div className="rd-set-loading" role="status">
            <Spinner size={13} /> 正在读取详情…
          </div>
        ) : history.detailError && !history.detail ? (
          <div className="rd-set-error" role="alert">
            <IconWarn size={13} /> {history.detailError}
          </div>
        ) : history.detail ? (
          <HistoryDetailView detail={history.detail} />
        ) : null}
      </div>
    );
  }

  const items = history.items;
  return (
    <div className="rd-set-page">
      {history.loading && items === null ? (
        <div className="rd-set-loading" role="status">
          <Spinner size={13} /> 正在读取历史记录…
        </div>
      ) : history.error && items === null ? (
        <div className="rd-set-error" role="alert">
          <IconWarn size={13} /> {history.error}
        </div>
      ) : !items || items.length === 0 ? (
        <Empty>还没有历史记录。每次任务结束后，可以在这里回看当时问了什么、做了什么。</Empty>
      ) : (
        <div className="rd-set-history">
          {items.map((item) => (
            <button
              key={item.id}
              type="button"
              className="rd-set-history-item"
              onClick={() => props.onRequestHistoryDetail(item.id)}
            >
              <span className="rd-set-row-main">
                <span className="rd-set-row-title">{item.title || '未命名任务'}</span>
                <span className="rd-set-row-sub">{item.userText || item.assistantText || '（没有摘要）'}</span>
              </span>
              <span className="rd-set-history-side">
                <span className={`rd-set-chip rd-set-chip--${item.status}`}>{historyStatusLabel(item.status)}</span>
                <span className="rd-set-history-meta">
                  {item.steps ? `${item.steps} 步 · ` : ''}
                  {formatWhen(item.updatedAt)}
                </span>
              </span>
            </button>
          ))}
        </div>
      )}
      <div className="rd-set-actions">
        <button
          type="button"
          className="rd-set-ghost"
          onClick={() => {
            setConfirmClear(false);
            props.onRequestHistory();
          }}
        >
          <IconRefresh size={13} /> 刷新
        </button>
        <button
          type="button"
          className={`rd-set-ghost${confirmClear ? ' is-danger' : ''}`}
          onClick={() => {
            if (!confirmClear) {
              setConfirmClear(true);
              return;
            }
            setConfirmClear(false);
            props.onClearHistory();
          }}
          disabled={!items || items.length === 0}
        >
          {confirmClear ? '再点一次确认清空' : '清空历史记录'}
        </button>
      </div>
    </div>
  );
}

function HistoryDetailView({ detail }: { detail: HistoryDetailEvent }) {
  const session = detail.session;
  const messages = Array.isArray(detail.messages) ? detail.messages : [];
  const actions = Array.isArray(detail.actions) ? detail.actions : [];
  const updatedAt = session?.updatedAt ?? messages[messages.length - 1]?.ts ?? Date.now();
  return (
    <div className="rd-set-history-detail">
      <h3 className="rd-set-detail-title">{session?.title || '任务详情'}</h3>
      <div className="rd-set-detail-meta">
        {session ? <span className={`rd-set-chip rd-set-chip--${session.status}`}>{historyStatusLabel(session.status)}</span> : null}
        {session?.steps ? <span>{session.steps} 步</span> : null}
        <span>{formatWhen(updatedAt)}</span>
      </div>

      <div className="rd-set-detail-section">
        <div className="rd-set-detail-label">对话</div>
        {messages.length === 0 ? (
          <p className="rd-set-hint">这次任务没有留下对话内容。</p>
        ) : (
          <div className="rd-set-detail-messages">
            {messages.map((message, index) => (
              <div key={`${message.ts ?? index}-${index}`} className={`rd-set-detail-msg rd-set-detail-msg--${message.role}`}>
                <span className="rd-set-detail-who">{message.role === 'user' ? '你' : 'Reskydive'}</span>
                <p className="rd-set-detail-text">{message.text}</p>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="rd-set-detail-section">
        <div className="rd-set-detail-label">动作</div>
        {actions.length === 0 ? (
          <p className="rd-set-hint">这次任务没有执行动作。</p>
        ) : (
          <ol className="rd-set-detail-actions">
            {actions.map((action, index) => (
              <li key={`${action.ts ?? index}-${index}`}>
                <code>{action.command || action.detail || '动作'}</code>
                <span className="rd-set-detail-action-status">
                  {action.status === 'failed'
                    ? '失败'
                    : action.status === 'done' || action.status === 'ok'
                      ? '完成'
                      : action.status}
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 更多                                                                */
/* ------------------------------------------------------------------ */

function MorePage(props: SettingsProps) {
  return (
    <div className="rd-set-page">
      <div className="rd-set-list">
        <NavRow title="打开数据目录" sub={props.dataDir} value={<IconFolder size={14} />} onClick={props.onOpenDataDir} />
        <NavRow
          title="项目主页"
          sub="GitHub · dwdpwp/reskydive"
          value={<IconExternal size={14} />}
          onClick={() => props.onOpenExternal(props.githubUrl)}
        />
        <NavRow
          title="退出 Reskydive"
          sub="浮条和托盘图标都会消失。"
          danger
          onClick={props.onQuit}
        />
      </div>
      <div className="rd-set-about">
        <Logo size={30} />
        <div className="rd-set-about-text">
          <b>Reskydive</b>
          <span>版本 {props.productVersion}</span>
        </div>
      </div>
      <p className="rd-set-hint">
        屏幕内容交由你配置的模型理解，语音按设置在本机或你指定的服务识别。API Key 只保存在本机数据目录。
      </p>
    </div>
  );
}

// Keep the imported icon referenced so the power glyph is available for future
// row-level actions without tripping unused-import bookkeeping.
void IconPower;
