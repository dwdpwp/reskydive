/**
 * Settings sheet: a list of rows, each opening a sub-page inside the same bar
 * window. Includes the first-run "你的 AI" setup flow.
 */
import { useEffect, useState, type ReactNode } from 'react';
import {
  SETTINGS_TITLES,
  DEFAULT_CONFIG,
  themeLabel,
  type Appearance,
  type BarPosition,
  type ConfigPatch,
  type HistoryDetailEvent,
  type HistoryItem,
  type ImportResultEvent,
  type MemoryItem,
  type PublicConfig,
  type SettingsPage,
  type ShortcutInfo,
  type TestLlmPayload,
  type TestResultEvent,
  type ThemeMode,
  type VoiceEvent,
  type VoiceMode,
} from './types';
import {
  IconBack,
  IconBookmark,
  IconBulb,
  IconCheck,
  IconClose,
  IconExternal,
  IconEye,
  IconFolder,
  IconHistory,
  IconImport,
  IconKeyboard,
  IconMore,
  IconPalette,
  IconRefresh,
  IconSparkles,
  IconTrash,
  IconWarn,
  IconWave,
} from './icons';
import {
  Banner,
  Empty,
  Field,
  Logo,
  Row,
  Segmented,
  Spinner,
  Switch,
  formatWhen,
  historyStatusLabel,
  memoryKindLabel,
} from './ui';

export interface SettingsHistoryState {
  items: HistoryItem[] | null;
  loading: boolean;
  error: string | null;
  detail: HistoryDetailEvent | null;
  detailLoading: boolean;
  detailError: string | null;
}

export interface SettingsMemoryState {
  items: MemoryItem[] | null;
  loading: boolean;
  error: string | null;
}

export interface SettingsProps {
  stack: SettingsPage[];
  setup: boolean;
  config: PublicConfig;
  voice: VoiceEvent;
  shortcut: ShortcutInfo;
  testResult: TestResultEvent | null;
  importResult: ImportResultEvent | null;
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
  onImport: () => void;
  onClearImportResult: () => void;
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
}

function voiceSubtitle(voice: VoiceEvent): string {
  if (!voice.enabled) return '已关闭 · 点击开启后再用语音';
  if (voice.error) return `不可用：${voice.error}`;
  if (voice.downloading) return `模型下载中 ${Math.round(voice.downloading.progress * 100)}%`;
  if (voice.asrReady) return `已就绪 · ${voice.mode === 'remote' ? '远程识别' : '离线识别'}`;
  return '模型加载中…';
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
/* Shell                                                               */
/* ------------------------------------------------------------------ */

export function SettingsSheet(props: SettingsProps) {
  const page = props.stack[props.stack.length - 1] ?? 'main';
  const isRoot = page === 'main';
  const liveAppearance = props.appearancePreview ?? props.config.appearance;
  return (
    <div className="rd-sheet rd-settings">
      <div className="rd-sheet-head">
        {isRoot ? (
          <span className="rd-sheet-mark" aria-hidden="true">
            <IconSparkles size={15} />
          </span>
        ) : (
          <button type="button" className="rd-icon-btn" onClick={props.onBack} aria-label="返回" title="返回">
            <IconBack size={16} />
          </button>
        )}
        <div className="rd-sheet-title">{SETTINGS_TITLES[page]}</div>
        {props.setup && page === 'ai' ? <span className="rd-chip rd-chip-accent">首次设置</span> : null}
        <span className="rd-spacer" />
        <button type="button" className="rd-icon-btn" onClick={props.onClose} aria-label="收起设置" title="收起（Esc）">
          <IconClose size={15} />
        </button>
      </div>
      <div className="rd-sheet-body">
        {page === 'main' && <SettingsHome {...props} appearance={liveAppearance} />}
        {page === 'ai' && <AiPage {...props} />}
        {page === 'voice' && <VoicePage {...props} />}
        {page === 'watch' && <WatchPage {...props} />}
        {page === 'thinking' && <ThinkingPage {...props} />}
        {page === 'appearance' && <AppearancePage {...props} />}
        {page === 'shortcut' && <ShortcutPage {...props} />}
        {page === 'import' && <ImportPage {...props} />}
        {page === 'memory' && <MemoryPage {...props} />}
        {page === 'history' && <HistoryPage {...props} />}
        {page === 'more' && <MorePage {...props} />}
      </div>
    </div>
  );
}

function SettingsHome(props: SettingsProps & { appearance: Appearance }) {
  const { config, voice, shortcut, history, memory, appearance } = props;
  const rows: Array<{ page: SettingsPage; icon: ReactNode; title: string; sub: string }> = [
    {
      page: 'ai',
      icon: <IconSparkles />,
      title: '你的 AI',
      sub: `${config.llm.model || '尚未配置模型'}${config.llm.apiKeySet ? ' · API Key 已保存' : ' · 尚未填写 API Key'}`,
    },
    { page: 'voice', icon: <IconWave />, title: '语音', sub: voiceSubtitle(voice) },
    {
      page: 'watch',
      icon: <IconEye />,
      title: '主动监控',
      sub: config.brain.proactiveWatch
        ? `已开启 · 每 ${config.brain.watchIntervalS} 秒观察一次屏幕`
        : '已关闭 · 只在你说“开始”时观察屏幕',
    },
    {
      page: 'thinking',
      icon: <IconBulb />,
      title: '思考',
      sub: `结束前反思验证${config.brain.reflection ? '已开启' : '已关闭'} · 最多 ${config.brain.maxSteps} 步`,
    },
    {
      page: 'appearance',
      icon: <IconPalette />,
      title: '外观',
      sub: `${themeLabel(appearance.theme)} · 浮条在${appearance.position === 'bottom' ? '底部' : '顶部'}`,
    },
    {
      page: 'shortcut',
      icon: <IconKeyboard />,
      title: '快捷键',
      sub: shortcut.registered ? `按 ${shortcut.shortcut} 显示 / 隐藏浮条` : '快捷键未生效（可能被占用）',
    },
    { page: 'import', icon: <IconImport />, title: '本机导入', sub: '从本机 Skydive / OpenClaw 导入 API Key 与设置' },
    {
      page: 'memory',
      icon: <IconBookmark />,
      title: '记忆',
      sub: memory.items
        ? memory.items.length
          ? `已记住 ${memory.items.length} 条，可逐条删除`
          : '还没有记忆'
        : '查看与管理记住的事',
    },
    {
      page: 'history',
      icon: <IconHistory />,
      title: '历史记录',
      sub: history.items
        ? history.items.length
          ? `共 ${history.items.length} 条任务记录`
          : '还没有历史记录'
        : '查看过去的任务与步骤',
    },
    { page: 'more', icon: <IconMore />, title: '更多', sub: '打开数据目录、查看版本与退出' },
  ];
  return (
    <>
      <div className="rd-rows">
        {rows.map((row) => (
          <Row
            key={row.page}
            icon={row.icon}
            title={row.title}
            sub={row.sub}
            onClick={() => props.onNavigate(row.page)}
          />
        ))}
      </div>
      <div className="rd-settings-foot">Reskydive {props.productVersion}</div>
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Shared save footer                                                  */
/* ------------------------------------------------------------------ */

function SaveBar({
  dirty,
  saved,
  error,
  note,
  onSave,
}: {
  dirty: boolean;
  saved: boolean;
  error?: string | null;
  note?: string;
  onSave: () => void;
}) {
  return (
    <div className="rd-savebar">
      <span
        className={`rd-save-status${saved && !dirty && !error ? ' is-ok' : error ? ' is-err' : ''}`}
        role="status"
      >
        {error ? (
          <span className="rd-save-err">
            <IconWarn size={13} /> {error}
          </span>
        ) : saved && !dirty ? (
          <>
            <IconCheck size={13} /> 已保存，已生效
          </>
        ) : dirty ? (
          '有未保存的修改'
        ) : (
          note ?? ''
        )}
      </span>
      <button type="button" className="rd-btn rd-btn-primary" onClick={onSave} disabled={!dirty || Boolean(error)}>
        保存并生效
      </button>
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
  const validation = !urlValid ? '请填写接口地址' : !modelValid ? '请填写模型名' : !timeoutValid ? '超时需在 5–600 秒之间' : null;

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
    <>
      {!config.llm.apiKeySet ? (
        <Banner tone="info">
          <b>{props.setup ? '先连接你的 AI 模型' : '还没有可用的 API Key'}</b>
          <span>
            {props.setup
              ? 'Reskydive 还没有可用的 API Key。填好接口地址、模型名和 API Key，点“保存并生效”，本地服务就会用这套配置理解屏幕并执行操作。'
              : '填好 API Key 后点“保存并生效”，Reskydive 才能理解屏幕并执行操作。'}
          </span>
        </Banner>
      ) : null}

      <div className="rd-form">
        <Field label="接口地址" htmlFor="rd-ai-url" hint="可以是 OpenAI 兼容接口，或 OpenCode Go 的 /v1 地址。">
          <input
            id="rd-ai-url"
            className="rd-input"
            type="text"
            value={baseUrl}
            onChange={(e) => {
              setBaseUrl(e.target.value);
              touch();
            }}
            placeholder={DEFAULT_CONFIG.llm.baseUrl}
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
        <Field label="模型" htmlFor="rd-ai-model" hint="例如 deepseek-v4.1-flash、gpt-5 等。">
          <input
            id="rd-ai-model"
            className="rd-input"
            type="text"
            value={model}
            onChange={(e) => {
              setModel(e.target.value);
              touch();
            }}
            placeholder={DEFAULT_CONFIG.llm.model}
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
        <Field
          label="API Key"
          htmlFor="rd-ai-key"
          hint={config.llm.apiKeySet ? '已保存 API Key；留空表示保持不变。' : '只保存在本机的数据目录里。'}
        >
          <div className="rd-input-row">
            <input
              id="rd-ai-key"
              className="rd-input"
              type={showKey ? 'text' : 'password'}
              value={apiKey}
              onChange={(e) => {
                setApiKey(e.target.value);
                touch();
              }}
              placeholder={config.llm.apiKeySet ? '已保存（留空保持不变）' : '粘贴你的 API Key'}
              autoComplete="off"
              spellCheck={false}
            />
            <button
              type="button"
              className="rd-btn rd-btn-ghost rd-btn-sm"
              onClick={() => setShowKey((v) => !v)}
              aria-label={showKey ? '隐藏 API Key' : '显示 API Key'}
            >
              {showKey ? '隐藏' : '显示'}
            </button>
          </div>
        </Field>
        <Field label="超时" htmlFor="rd-ai-timeout" hint="模型单次请求的最长等待时间。">
          <div className="rd-input-row">
            <input
              id="rd-ai-timeout"
              className="rd-input rd-input-narrow"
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
            <span className="rd-input-suffix">秒</span>
          </div>
        </Field>
      </div>

      <div className="rd-actions">
        <button type="button" className="rd-btn" onClick={test} disabled={testing || !urlValid || !modelValid}>
          {testing ? '测试中…' : '测试连接'}
        </button>
        <button
          type="button"
          className="rd-btn rd-btn-ghost"
          onClick={() => props.onOpenExternal('https://opencode.ai/go')}
        >
          获取 API Key <IconExternal size={12} />
        </button>
      </div>

      {testing ? (
        <div className="rd-result rd-result-info" role="status">
          <Spinner size={12} /> 正在测试连接…
        </div>
      ) : props.testResult ? (
        <div className={`rd-result ${props.testResult.ok ? 'rd-result-ok' : 'rd-result-err'}`} role="status">
          {props.testResult.ok ? <IconCheck size={13} /> : <IconWarn size={13} />}
          <span>{props.testResult.message || (props.testResult.ok ? '连接成功' : '连接失败')}</span>
        </div>
      ) : testError ? (
        <div className="rd-result rd-result-err" role="alert">
          <IconWarn size={13} />
          <span>{testError}</span>
        </div>
      ) : null}

      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </>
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
    <>
      <div className="rd-status-card">
        <div className="rd-status-line">
          <span className="rd-status-dot" data-status={status.status} aria-hidden="true" />
          <b>{voice.enabled ? '语音已开启' : '语音已关闭'}</b>
          <span className="rd-status-detail">{status.detail}</span>
        </div>
        {voice.downloading ? (
          <>
            <div className="rd-progress" aria-hidden="true">
              <span style={{ width: `${Math.round(voice.downloading.progress * 100)}%` }} />
            </div>
            <div className="rd-field-hint">
              正在下载 {voice.downloading.file} · {Math.round(voice.downloading.progress * 100)}%
            </div>
          </>
        ) : null}
        {voice.error ? (
          <div className="rd-result rd-result-err" role="alert">
            <IconWarn size={13} />
            <span>{voice.error}</span>
          </div>
        ) : null}
      </div>

      <div className="rd-form">
        <div className="rd-switch-row">
          <div className="rd-switch-text">
            <span className="rd-switch-title">启用语音</span>
            <span className="rd-switch-sub">关闭后浮条不再聆听，仍可打字。</span>
          </div>
          <Switch
            checked={enabled}
            label="启用语音"
            onChange={(next) => {
              setEnabled(next);
              touch();
            }}
          />
        </div>

        <Field label="识别方式" hint="离线识别不需要网络，首次使用会先下载模型。">
          <Segmented<VoiceMode>
            label="识别方式"
            value={mode}
            options={[
              { value: 'local', label: '离线识别' },
              { value: 'remote', label: '远程识别' },
            ]}
            onChange={(next) => {
              setMode(next);
              touch();
            }}
          />
        </Field>

        <Field label="识别语言" htmlFor="rd-voice-lang">
          <select
            id="rd-voice-lang"
            className="rd-input rd-select"
            value={language}
            onChange={(e) => {
              setLanguage(e.target.value);
              touch();
            }}
          >
            <option value="">自动（中文 / English）</option>
            <option value="zh">中文</option>
            <option value="en">English</option>
          </select>
        </Field>

        {mode === 'remote' ? (
          <>
            <Field label="语音接口地址" htmlFor="rd-voice-endpoint" hint="OpenAI 兼容的 /audio/transcriptions 地址。">
              <input
                id="rd-voice-endpoint"
                className="rd-input"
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
            <Field label="语音模型" htmlFor="rd-voice-model" hint="例如 whisper-1、gpt-4o-mini-transcribe。">
              <input
                id="rd-voice-model"
                className="rd-input"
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
            <Field
              label="语音 API Key"
              htmlFor="rd-voice-key"
              hint={config.voice.asrKeySet ? '已保存语音 Key；留空表示保持不变。' : '只保存在本机的数据目录里。'}
            >
              <input
                id="rd-voice-key"
                className="rd-input"
                type="password"
                value={asrKey}
                onChange={(e) => {
                  setAsrKey(e.target.value);
                  touch();
                }}
                placeholder={config.voice.asrKeySet ? '已保存（留空保持不变）' : '粘贴语音服务的 API Key'}
                autoComplete="off"
                spellCheck={false}
              />
            </Field>
          </>
        ) : (
          <div className="rd-hint">
            本地识别模型由本地服务自动下载，无需填写密钥。
            {config.voice.language === '' ? ' 识别语言留空时会自动在中文与英文之间判断。' : ''}
          </div>
        )}
      </div>

      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </>
  );
}

/* ------------------------------------------------------------------ */
/* 主动监控                                                            */
/* ------------------------------------------------------------------ */

function WatchPage(props: SettingsProps) {
  const { config } = props;
  const [proactiveWatch, setProactiveWatch] = useState(config.brain.proactiveWatch);
  const [intervalS, setIntervalS] = useState(String(config.brain.watchIntervalS));
  const [dirty, setDirty] = useState(false);
  const [saved, setSaved] = useState(false);

  const touch = (): void => {
    setDirty(true);
    setSaved(false);
  };

  const numberValue = Math.round(Number(intervalS));
  const valid = Number.isFinite(numberValue) && numberValue >= 2 && numberValue <= 300;
  const validation = !valid ? '观察间隔需在 2–300 秒之间' : null;

  const save = (): void => {
    if (validation) return;
    props.onSave({ brain: { proactiveWatch, watchIntervalS: numberValue } });
    setDirty(false);
    setSaved(true);
  };

  return (
    <>
      <div className="rd-form">
        <div className="rd-switch-row">
          <div className="rd-switch-text">
            <span className="rd-switch-title">主动监控</span>
            <span className="rd-switch-sub">打开后，装上这个工具的那一刻就在观察屏幕；不用一直说“开始”。</span>
          </div>
          <Switch
            checked={proactiveWatch}
            label="主动监控"
            onChange={(next) => {
              setProactiveWatch(next);
              touch();
            }}
          />
        </div>
        <Field label="观察间隔" htmlFor="rd-watch-interval" hint="每隔多少秒醒来观察一次屏幕，范围 2–300 秒。">
          <div className="rd-input-row">
            <input
              id="rd-watch-interval"
              className="rd-input rd-input-narrow"
              type="number"
              min={2}
              max={300}
              step={1}
              value={intervalS}
              onChange={(e) => {
                setIntervalS(e.target.value);
                touch();
              }}
            />
            <span className="rd-input-suffix">秒</span>
          </div>
        </Field>
        <div className="rd-hint">操作电脑烧的是 token。主动监控不需要一直说话，但会按间隔消耗一些额度。</div>
      </div>
      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </>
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
    <>
      <div className="rd-form">
        <div className="rd-switch-row">
          <div className="rd-switch-text">
            <span className="rd-switch-title">结束前反思验证</span>
            <span className="rd-switch-sub">任务结束前回头检查结果，只有真的满足要求才会结束。</span>
          </div>
          <Switch
            checked={reflection}
            label="结束前反思验证"
            onChange={(next) => {
              setReflection(next);
              touch();
            }}
          />
        </div>
        <Field label="最多步数" htmlFor="rd-think-steps" hint="一次任务最多执行多少步操作，防止失控循环。">
          <div className="rd-input-row">
            <input
              id="rd-think-steps"
              className="rd-input rd-input-narrow"
              type="number"
              min={1}
              max={200}
              step={1}
              value={maxSteps}
              onChange={(e) => {
                setMaxSteps(e.target.value);
                touch();
              }}
            />
            <span className="rd-input-suffix">步</span>
          </div>
        </Field>
        <Field label="屏幕边长" htmlFor="rd-think-edge" hint="截图会按这个边长等比缩放后再发给模型，越大越准但越费 token。">
          <div className="rd-input-row">
            <input
              id="rd-think-edge"
              className="rd-input rd-input-narrow"
              type="number"
              min={320}
              max={4096}
              step={64}
              value={screenMaxEdge}
              onChange={(e) => {
                setScreenMaxEdge(e.target.value);
                touch();
              }}
            />
            <span className="rd-input-suffix">像素</span>
          </div>
        </Field>
      </div>
      <SaveBar dirty={dirty} saved={saved} error={validation} onSave={save} />
    </>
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
    <>
      <div className="rd-form">
        <Field label="主题" hint="跟随系统会随 Windows 的浅色 / 深色自动切换，浮条的配色立即预览。">
          <Segmented<ThemeMode>
            label="主题"
            value={theme}
            options={[
              { value: 'auto', label: '跟随系统' },
              { value: 'dark', label: '深色' },
              { value: 'light', label: '浅色' },
            ]}
            onChange={(next) => update({ theme: next })}
          />
        </Field>
        <Field label="浮条位置" hint="浮条默认贴在工作区顶部居中，可拖动；选择底部后会移到底部并记住偏移。">
          <Segmented<BarPosition>
            label="浮条位置"
            value={position}
            options={[
              { value: 'top', label: '顶部' },
              { value: 'bottom', label: '底部' },
            ]}
            onChange={(next) => update({ position: next })}
          />
        </Field>
        <div className="rd-hint">
          提示：按住浮条左侧拖动即可换位置，拖动后的偏移会保存在本机。画面上的批注由透明 overlay 绘制，截图里不会出现。
        </div>
      </div>
      <SaveBar dirty={dirty} saved={saved} onSave={save} />
    </>
  );
}

/* ------------------------------------------------------------------ */
/* 快捷键                                                              */
/* ------------------------------------------------------------------ */

function ShortcutPage(props: SettingsProps) {
  const { shortcut } = props;
  const keys = shortcut.shortcut.split('+').map((part) => part.trim()).filter(Boolean);
  const configuredKeys = shortcut.configured.split('+').map((part) => part.trim()).filter(Boolean);
  return (
    <>
      <div className="rd-form">
        <div className="rd-card">
          <div className="rd-card-title">显示 / 隐藏浮条</div>
          <div className="rd-kbd-row">
            {keys.map((key, index) => (
              <span key={`${key}-${index}`} className="rd-kbd-group">
                {index > 0 ? <span className="rd-kbd-plus">+</span> : null}
                <kbd className="rd-kbd">{key === 'Space' ? 'Space' : key}</kbd>
              </span>
            ))}
          </div>
          <div className="rd-field-hint">
            {shortcut.registered
              ? '这是当前生效的系统级快捷键，任何窗口下都能按。'
              : shortcut.shortcut !== shortcut.configured
                ? `${shortcut.configured} 被其他应用占用，已自动改用 ${shortcut.shortcut}。`
                : `${shortcut.configured} 注册失败，可能被其他应用占用；可改用托盘菜单显示浮条。`}
          </div>
          {shortcut.shortcut !== shortcut.configured ? (
            <div className="rd-kbd-row rd-kbd-row-muted">
              <span className="rd-kbd-label">原快捷键</span>
              {configuredKeys.map((key, index) => (
                <span key={`${key}-${index}`} className="rd-kbd-group">
                  {index > 0 ? <span className="rd-kbd-plus">+</span> : null}
                  <kbd className="rd-kbd">{key === 'Space' ? 'Space' : key}</kbd>
                </span>
              ))}
            </div>
          ) : null}
        </div>
        <div className="rd-hint">
          快捷键不可用时，可在右下角托盘图标上右键 → “显示浮条”。Esc 用于：审批时点“不允许”并收起；收起回复、设置、历史；中止聆听或正在进行的任务；空闲时隐藏浮条。
        </div>
      </div>
    </>
  );
}

/* ------------------------------------------------------------------ */
/* 本机导入                                                            */
/* ------------------------------------------------------------------ */

function ImportPage(props: SettingsProps) {
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    if (props.importResult) {
      setBusy(false);
      setLocalError(null);
    }
  }, [props.importResult]);

  useEffect(() => {
    if (!busy) return;
    const timer = window.setTimeout(() => {
      setBusy(false);
      setLocalError('导入超时：本地服务没有响应 import_external。');
    }, 25000);
    return () => window.clearTimeout(timer);
  }, [busy]);

  const start = (): void => {
    if (busy) return;
    setBusy(true);
    setLocalError(null);
    props.onClearImportResult();
    props.onImport();
  };

  return (
    <>
      <div className="rd-form">
        <div className="rd-card">
          <div className="rd-card-title">从本机其他应用导入</div>
          <p className="rd-card-text">
            从本机已安装的 Skydive 配置（%APPDATA%\Skydive\config.json）和 OpenClaw 的环境变量里读取 API Key、接口地址与模型名，自动填进 Reskydive 的设置。空值不会覆盖已有配置。
          </p>
          <ul className="rd-list">
            <li>Skydive 配置里的 API Key、接口地址与模型名</li>
            <li>OpenClaw 环境变量里的 Key 与地址</li>
            <li>导入完成后立即保存并生效，无需重启</li>
          </ul>
        </div>

        <div className="rd-actions">
          <button type="button" className="rd-btn rd-btn-primary" onClick={start} disabled={busy}>
            {busy ? (
              <>
                <Spinner size={12} /> 导入中…
              </>
            ) : (
              '从本机导入配置'
            )}
          </button>
        </div>

        {props.importResult ? (
          <div className={`rd-result ${props.importResult.ok ? 'rd-result-ok' : 'rd-result-err'}`} role="status">
            {props.importResult.ok ? <IconCheck size={13} /> : <IconWarn size={13} />}
            <span>{props.importResult.message || (props.importResult.ok ? '导入完成' : '导入失败')}</span>
          </div>
        ) : localError ? (
          <div className="rd-result rd-result-err" role="alert">
            <IconWarn size={13} />
            <span>{localError}</span>
          </div>
        ) : (
          <div className="rd-hint">只是一次性读取，不会修改 Skydive 或 OpenClaw 的配置。</div>
        )}
      </div>
    </>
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
    <>
      <div className="rd-form">
        <div className="rd-card">
          <div className="rd-card-title">Reskydive 记住的事</div>
          <p className="rd-card-text">
            跨会话记住关于你和电脑的长期信息，比如常用说法、发送对象和习惯。每次开始新任务时它会自动翻出来；不会保存密码、密钥和验证码。
          </p>
        </div>

        {memory.loading && !memory.items ? (
          <div className="rd-loading" role="status">
            <Spinner size={13} /> 正在读取记忆…
          </div>
        ) : memory.error && !memory.items ? (
          <div className="rd-result rd-result-err" role="alert">
            <IconWarn size={13} />
            <span>{memory.error}</span>
          </div>
        ) : shown.length === 0 ? (
          <Empty>还没有任何记忆。完成几次任务后，Reskydive 会把值得记住的事放在这里。</Empty>
        ) : (
          <>
            <div className="rd-items">
              {shown.map((item) => (
                <div key={item.id} className="rd-item-card">
                  <div className="rd-item-main">
                    <div className="rd-item-text">{item.text}</div>
                    <div className="rd-item-meta">
                      {memoryKindLabel(item.kind)}
                      {item.createdAt ? ` · ${formatWhen(item.createdAt)}` : ''}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="rd-icon-btn rd-icon-btn-sm"
                    onClick={() => props.onDeleteMemory(item.id)}
                    aria-label="删除这条记忆"
                    title="删除这条记忆"
                  >
                    <IconTrash size={14} />
                  </button>
                </div>
              ))}
            </div>
            {items.length > 5 ? <div className="rd-hint">仅显示最近 5 条，共 {items.length} 条。</div> : null}
          </>
        )}

        <div className="rd-actions rd-actions-spread">
          <button
            type="button"
            className="rd-btn rd-btn-ghost"
            onClick={() => {
              setConfirmClear(false);
              props.onRequestMemory();
            }}
          >
            <IconRefresh size={13} /> 刷新
          </button>
          <button
            type="button"
            className={`rd-btn ${confirmClear ? 'rd-btn-danger' : 'rd-btn-ghost'}`}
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
    </>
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
      <div className="rd-form">
        <button
          type="button"
          className="rd-detail-back"
          onClick={() => {
            props.onClearHistoryDetail();
          }}
        >
          <IconBack size={13} /> 返回列表
        </button>
        {history.detailLoading && !history.detail ? (
          <div className="rd-loading" role="status">
            <Spinner size={13} /> 正在读取详情…
          </div>
        ) : history.detailError && !history.detail ? (
          <div className="rd-result rd-result-err" role="alert">
            <IconWarn size={13} />
            <span>{history.detailError}</span>
          </div>
        ) : history.detail ? (
          <HistoryDetailView detail={history.detail} />
        ) : null}
      </div>
    );
  }

  const items = history.items;
  return (
    <>
      <div className="rd-form">
        {history.loading && items === null ? (
          <div className="rd-loading" role="status">
            <Spinner size={13} /> 正在读取历史记录…
          </div>
        ) : history.error && items === null ? (
          <div className="rd-result rd-result-err" role="alert">
            <IconWarn size={13} />
            <span>{history.error}</span>
          </div>
        ) : !items || items.length === 0 ? (
          <Empty>还没有历史记录。每次任务结束后，你可以在这里回看当时问了什么、做了什么。</Empty>
        ) : (
          <div className="rd-history-list">
            {items.map((item) => (
              <button
                key={item.id}
                type="button"
                className="rd-history-item"
                onClick={() => props.onRequestHistoryDetail(item.id)}
              >
                <span className="rd-history-main">
                  <span className="rd-history-title">{item.title || '未命名任务'}</span>
                  <span className="rd-history-snippet">{item.userText || item.assistantText || '（没有摘要）'}</span>
                </span>
                <span className="rd-history-side">
                  <span className={`rd-chip rd-chip-${item.status}`}>{historyStatusLabel(item.status)}</span>
                  <span className="rd-history-meta">
                    {item.steps ? `${item.steps} 步 · ` : ''}
                    {formatWhen(item.updatedAt)}
                  </span>
                </span>
              </button>
            ))}
          </div>
        )}

        <div className="rd-actions rd-actions-spread">
          <button
            type="button"
            className="rd-btn rd-btn-ghost"
            onClick={() => {
              setConfirmClear(false);
              props.onRequestHistory();
            }}
          >
            <IconRefresh size={13} /> 刷新
          </button>
          <button
            type="button"
            className={`rd-btn ${confirmClear ? 'rd-btn-danger' : 'rd-btn-ghost'}`}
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
        {items && items.length > 0 ? <div className="rd-hint">清空后不可恢复。</div> : null}
      </div>
    </>
  );
}

function HistoryDetailView({ detail }: { detail: HistoryDetailEvent }) {
  const session = detail.session;
  const messages = Array.isArray(detail.messages) ? detail.messages : [];
  const actions = Array.isArray(detail.actions) ? detail.actions : [];
  const updatedAt = session?.updatedAt ?? messages[messages.length - 1]?.ts ?? Date.now();
  return (
    <div className="rd-history-detail">
      <h3 className="rd-detail-title">{session?.title || '任务详情'}</h3>
      <div className="rd-detail-meta">
        {session ? (
          <span className={`rd-chip rd-chip-${session.status}`}>{historyStatusLabel(session.status)}</span>
        ) : null}
        {session?.steps ? <span>{session.steps} 步</span> : null}
        <span>{formatWhen(updatedAt)}</span>
      </div>

      <div className="rd-detail-section">
        <div className="rd-detail-label">对话</div>
        {messages.length === 0 ? (
          <div className="rd-hint">这次任务没有留下对话内容。</div>
        ) : (
          <div className="rd-detail-messages">
            {messages.map((message, index) => (
              <div key={`${message.ts ?? index}-${index}`} className={`rd-detail-msg rd-detail-msg-${message.role}`}>
                <span className="rd-detail-who">{message.role === 'user' ? '你' : 'Reskydive'}</span>
                <p className="rd-detail-text">{message.text}</p>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="rd-detail-section">
        <div className="rd-detail-label">动作</div>
        {actions.length === 0 ? (
          <div className="rd-hint">这次任务没有执行动作。</div>
        ) : (
          <ol className="rd-detail-actions">
            {actions.map((action, index) => (
              <li key={`${action.ts ?? index}-${index}`}>
                <code>{action.command || action.detail || '动作'}</code>
                <span className="rd-detail-action-status">
                  {action.status === 'failed' ? '失败' : action.status === 'done' || action.status === 'ok' ? '完成' : action.status}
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
    <>
      <div className="rd-rows">
        <Row
          icon={<IconFolder size={16} />}
          title="打开数据目录"
          sub={props.dataDir}
          onClick={props.onOpenDataDir}
        />
        <Row
          icon={<IconExternal size={16} />}
          title="项目主页"
          sub="GitHub · dwdpwp/reskydive"
          onClick={() => props.onOpenExternal(props.githubUrl)}
        />
      </div>
      <div className="rd-more-card">
        <div className="rd-more-brand">
          <Logo size={26} />
          <div className="rd-more-brand-text">
            <b>Reskydive</b>
            <span>版本 {props.productVersion} · 语音助手浮条</span>
          </div>
        </div>
        <p className="rd-hint">
          Reskydive 只在本机运行：屏幕理解与操作由本地 brain 服务完成，API Key 保存在本机数据目录。所有点击与输入都会在执行前征得你的确认。
        </p>
      </div>
      <div className="rd-actions rd-actions-spread">
        <span className="rd-hint">退出后浮条和托盘图标都会消失。</span>
        <button type="button" className="rd-btn rd-btn-danger" onClick={props.onQuit}>
          退出 Reskydive
        </button>
      </div>
    </>
  );
}
