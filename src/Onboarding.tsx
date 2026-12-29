/**
 * First-run onboarding wizard (own frameless window).
 *
 * Six steps, modeled on the flow users already know from Opensky:
 * welcome → connect AI → microphone → shortcut → safety/privacy → ready.
 */
import './onboarding.css';
import appIconUrl from '../assets/icon.png';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { PRODUCT_VERSION, type BootstrapInfo, type ConfigPatch, type ReskydiveApi } from './types';
import { BrandIcon, PROVIDER_LINKS } from './providers';
import {
  IconBack,
  IconCheck,
  IconClose,
  IconEyeOff,
  IconKeyboard,
  IconMic,
  IconShield,
  IconSparkles,
  IconWarn,
} from './icons';
import { Spinner } from './ui';

const api: ReskydiveApi = window.reskydive;

const TOTAL_STEPS = 6;

const STEP_TITLES = [
  '欢迎使用 Reskydive',
  '连接你的 AI 模型',
  '让我听见你',
  '随时叫我',
  '安全保障',
  '一切就绪',
] as const;

export interface OnboardingDraft {
  baseUrl: string;
  model: string;
  apiKey: string;
  voiceEnabled: boolean;
}

export default function Onboarding() {
  const [step, setStep] = useState(0);
  const [dir, setDir] = useState<'next' | 'back'>('next');
  const [info, setInfo] = useState<BootstrapInfo | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);
  const [backend, setBackend] = useState<BootstrapInfo['backend'] | null>(null);
  const [baseUrl, setBaseUrl] = useState('');
  const [model, setModel] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [showKey, setShowKey] = useState(false);
  const [voiceEnabled, setVoiceEnabled] = useState(true);
  const [apiKeySaved, setApiKeySaved] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testOk, setTestOk] = useState<boolean | null>(null);
  const [testMsg, setTestMsg] = useState('');
  const [finishing, setFinishing] = useState(false);

  useEffect(() => {
    let disposed = false;
    const offs: Array<() => void> = [];
    void api
      .bootstrap()
      .then((boot) => {
        if (disposed) return;
        setInfo(boot);
        setBackend(boot.backend);
        const cfg = boot.config;
        if (cfg) {
          setBaseUrl(cfg.llm.baseUrl);
          setModel(cfg.llm.model);
          setApiKeySaved(cfg.llm.apiKeySet);
          setVoiceEnabled(cfg.voice.enabled);
        }
        if (boot.voice) setVoiceEnabled(boot.voice.enabled);
      })
      .catch((err) => {
        if (!disposed) setBootError(err instanceof Error ? err.message : String(err));
      });
    offs.push(api.onBackend((snap) => setBackend(snap)));
    offs.push(api.onTestResult((e) => {
      setTesting(false);
      setTestOk(e.ok);
      setTestMsg(e.message || (e.ok ? '连接成功' : '连接失败'));
    }));
    offs.push(api.onConfig((e) => {
      if (e.config) {
        setApiKeySaved(e.config.llm.apiKeySet);
        // Never clobber text the user already typed (the backend's first
        // config event can arrive a moment after they start filling the form).
        setBaseUrl((prev) => prev || e.config.llm.baseUrl);
        setModel((prev) => prev || e.config.llm.model);
      }
    }));
    offs.push(api.onError((e) => {
      setTesting(false);
      setTestOk(false);
      setTestMsg(e.message || '出现未知错误');
    }));
    return () => {
      disposed = true;
      for (const off of offs) {
        try {
          off();
        } catch {
          /* ignore */
        }
      }
    };
  }, []);

  const connected = backend?.state === 'connected';

  const trimmedUrl = baseUrl.trim();
  const trimmedModel = model.trim();
  const trimmedKey = apiKey.trim();
  const hasKey = apiKeySaved || trimmedKey.length > 0;
  const aiValid = trimmedUrl.length > 0 && trimmedModel.length > 0 && hasKey;

  const canContinue = useMemo(() => {
    if (step === 1) return aiValid && connected;
    return true;
  }, [step, aiValid, connected]);

  const testConnection = useCallback(() => {
    if (!connected || testing || !trimmedUrl || !trimmedModel) return;
    setTesting(true);
    setTestOk(null);
    setTestMsg('');
    api.testLlm({
      baseUrl: trimmedUrl,
      model: trimmedModel,
      ...(trimmedKey ? { apiKey: trimmedKey } : {}),
    });
  }, [connected, testing, trimmedUrl, trimmedModel, trimmedKey]);

  const complete = useCallback(() => {
    if (finishing) return;
    setFinishing(true);
    const patch: ConfigPatch = {
      voice: { enabled: voiceEnabled },
    };
    if (aiValid) {
      patch.llm = {
        baseUrl: trimmedUrl,
        model: trimmedModel,
        ...(trimmedKey ? { apiKey: trimmedKey } : {}),
      };
    }
    api.completeOnboarding(patch);
  }, [finishing, voiceEnabled, aiValid, trimmedUrl, trimmedModel, trimmedKey]);

  const next = (): void => {
    if (step >= TOTAL_STEPS - 1) {
      complete();
      return;
    }
    setDir('next');
    setStep((s) => Math.min(TOTAL_STEPS - 1, s + 1));
  };

  const back = (): void => {
    setTestOk(null);
    setTestMsg('');
    setDir('back');
    setStep((s) => Math.max(0, s - 1));
  };

  if (bootError) {
    return (
      <div className="rd-onb">
        <div className="rd-onb-card rd-onb-error">
          <IconWarn size={28} />
          <b>初始化失败</b>
          <span>{bootError}</span>
        </div>
      </div>
    );
  }

  if (!info) {
    return (
      <div className="rd-onb">
        <div className="rd-onb-card rd-onb-loading">
          <Spinner size={18} />
          <span>正在准备…</span>
        </div>
      </div>
    );
  }

  const themeBackground = info.appearance.theme === 'light' ? 'rd-onb--light' : '';

  const welcomeStep = (
    <>
      <h1>你好，我是 Reskydive</h1>
      <p className="rd-onb-lead">说句话，我帮你在电脑上把事办好。</p>
      <div className="rd-onb-hero">
        <img src={appIconUrl} alt="" className="rd-onb-hero-icon" />
      </div>
      <div className="rd-onb-pillars">
        <div className="rd-onb-pillar">
          <IconSparkles size={18} />
          <b>看见屏幕</b>
          <span>实时看懂你正在做什么</span>
        </div>
        <div className="rd-onb-pillar">
          <IconMic size={18} />
          <b>听懂你</b>
          <span>直接说话，也可以打字</span>
        </div>
        <div className="rd-onb-pillar">
          <IconKeyboard size={18} />
          <b>动手操作</b>
          <span>点击、输入、打开应用</span>
        </div>
      </div>
    </>
  );

  return (
    <div className={`rd-onb ${themeBackground}`}>
      <div className="rd-onb-ridge" aria-hidden="true">
        <svg viewBox="0 0 800 320" preserveAspectRatio="none" focusable="false">
          <path
            d="M0 250 L70 190 L140 226 L220 132 L300 214 L380 150 L470 232 L560 168 L650 224 L730 178 L800 236 L800 320 L0 320 Z"
            fill="rgba(118, 160, 255, 0.10)"
          />
          <path
            d="M0 284 L90 228 L180 264 L280 196 L370 252 L460 210 L560 268 L660 222 L740 258 L800 232 L800 320 L0 320 Z"
            fill="rgba(86, 128, 232, 0.14)"
          />
          <path
            d="M0 308 L120 268 L240 290 L360 250 L480 286 L600 262 L720 292 L800 274 L800 320 L0 320 Z"
            fill="rgba(52, 88, 190, 0.2)"
          />
        </svg>
      </div>
      <button
        type="button"
        className="rd-onb-close"
        aria-label="关闭"
        title="关闭"
        onClick={() => api.dismissOnboarding()}
      >
        <IconClose size={15} />
      </button>
      <div className="rd-onb-progress" aria-label={`第 ${step + 1} 步，共 ${TOTAL_STEPS} 步`}>
        {Array.from({ length: TOTAL_STEPS }).map((_, index) => (
          <span
            key={index}
            className={`rd-onb-progress-seg${index < step ? ' is-done' : ''}${index === step ? ' is-current' : ''}`}
          />
        ))}
      </div>

      <main className="rd-onb-body">
        <section
          key={step}
          className={`rd-onb-step rd-onb-step--${dir}${step === 0 ? ' rd-onb-welcome' : ''}${step === 5 ? ' rd-onb-ready' : ''}`}
        >
          {step === 0 ? welcomeStep : null}

          {step === 1 ? (
            <>
              <h1>{STEP_TITLES[1]}</h1>
              <p className="rd-onb-lead">支持各类密钥，以下模型可点击前往对应平台获取。</p>
              <div className="rd-onb-providers">
                {PROVIDER_LINKS.map((provider) => (
                  <button
                    key={provider.id}
                    type="button"
                    className="rd-onb-provider"
                    onClick={() => api.openExternal(provider.url)}
                    title={`前往 ${provider.name} 获取 API Key`}
                  >
                    <BrandIcon provider={provider} size={22} />
                    <span>{provider.name}</span>
                  </button>
                ))}
              </div>
              <div className="rd-onb-form">
                <label className="rd-onb-field">
                  <span>接口地址</span>
                  <input
                    className="rd-onb-input"
                    type="text"
                    value={baseUrl}
                    onChange={(e) => setBaseUrl(e.target.value)}
                    autoComplete="off"
                    spellCheck={false}
                  />
                </label>
                <label className="rd-onb-field">
                  <span>模型</span>
                  <input
                    className="rd-onb-input"
                    type="text"
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    autoComplete="off"
                    spellCheck={false}
                  />
                </label>
                <label className="rd-onb-field">
                  <span>API Key</span>
                  <div className="rd-onb-key-row">
                    <input
                      className="rd-onb-input"
                      type={showKey ? 'text' : 'password'}
                      value={apiKey}
                      onChange={(e) => setApiKey(e.target.value)}
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <button
                      type="button"
                      className="rd-onb-mini"
                      onClick={() => setShowKey((v) => !v)}
                    >
                      {showKey ? '隐藏' : '显示'}
                    </button>
                  </div>
                </label>
              </div>
              <div className="rd-onb-test-row">
                <button
                  type="button"
                  className="rd-onb-btn rd-onb-btn-ghost"
                  disabled={!connected || testing || !trimmedUrl || !trimmedModel}
                  onClick={testConnection}
                >
                  {testing ? '测试中…' : '测试连接'}
                </button>
                {!connected ? (
                  <span className="rd-onb-status">
                    <Spinner size={12} /> 本地服务连接中…
                  </span>
                ) : testOk === true ? (
                  <span className="rd-onb-status is-ok">
                    <IconCheck size={13} /> {testMsg || '连接成功'}
                  </span>
                ) : testOk === false ? (
                  <span className="rd-onb-status is-err">
                    <IconWarn size={13} /> {testMsg || '连接失败'}
                  </span>
                ) : null}
              </div>
              {!connected ? (
                <p className="rd-onb-note">本地服务就绪后即可保存并继续。</p>
              ) : null}
            </>
          ) : null}

          {step === 2 ? (
            <>
              <h1>{STEP_TITLES[2]}</h1>
              <p className="rd-onb-lead">按 Alt + 空格 唤起浮条，点麦克风或直接打字，我就会开始工作。</p>
              <div className="rd-onb-mic-demo">
                <span className="rd-onb-mic-ring" aria-hidden="true">
                  <IconMic size={34} />
                </span>
                <div className="rd-onb-mic-text">
                  <b>{voiceEnabled ? '语音已开启' : '语音已关闭'}</b>
                  <span>离线语音识别，录音只在本机处理</span>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={voiceEnabled}
                  className={`rd-onb-switch${voiceEnabled ? ' is-on' : ''}`}
                  onClick={() => setVoiceEnabled((v) => !v)}
                >
                  <span />
                </button>
              </div>
              <p className="rd-onb-note">也可以随时在设置里开启或关闭语音。</p>
            </>
          ) : null}

          {step === 3 ? (
            <>
              <h1>{STEP_TITLES[3]}</h1>
              <p className="rd-onb-lead">不用找窗口，随时按快捷键叫出浮条。</p>
              <div className="rd-onb-keys">
                <kbd>Alt</kbd>
                <span>+</span>
                <kbd className="rd-onb-key-wide">空格</kbd>
              </div>
              <div className="rd-onb-cards">
                <div className="rd-onb-card-row">
                  <IconKeyboard size={16} />
                  <div>
                    <b>Alt + 空格</b>
                    <span>显示或隐藏浮条</span>
                  </div>
                </div>
                <div className="rd-onb-card-row">
                  <IconShield size={16} />
                  <div>
                    <b>Esc</b>
                    <span>停止聆听、中止任务或收起面板</span>
                  </div>
                </div>
                <div className="rd-onb-card-row">
                  <IconMic size={16} />
                  <div>
                    <b>托盘图标</b>
                    <span>右键可显示浮条或退出 Reskydive</span>
                  </div>
                </div>
              </div>
            </>
          ) : null}

          {step === 4 ? (
            <>
              <h1>{STEP_TITLES[4]}</h1>
              <div className="rd-onb-cards">
                <div className="rd-onb-card-row">
                  <IconShield size={16} />
                  <div>
                    <b>敏感操作先确认</b>
                    <span>点击、输入、发送之前会弹出确认卡片，你可以随时拒绝。</span>
                  </div>
                </div>
                <div className="rd-onb-card-row">
                  <IconEyeOff size={16} />
                  <div>
                    <b>截图只发给你配置的模型</b>
                    <span>画面只会发往你填写的接口，不会存到别处。</span>
                  </div>
                </div>
                <div className="rd-onb-card-row">
                  <IconSparkles size={16} />
                  <div>
                    <b>随时可以停下</b>
                    <span>按 Esc 或点停止，任务立刻中断；10 分钟无操作会自动上锁。</span>
                  </div>
                </div>
              </div>
            </>
          ) : null}

          {step === 5 ? (
            <>
              <div className="rd-onb-ready-icon">
                <IconCheck size={30} />
              </div>
              <h1>{STEP_TITLES[5]}</h1>
              <p className="rd-onb-lead">Reskydive 已经准备好了。</p>
              <div className="rd-onb-summary">
                <div>
                  <span>AI 模型</span>
                  <b>{trimmedModel || '已配置'}</b>
                </div>
                <div>
                  <span>语音</span>
                  <b>{voiceEnabled ? '已开启' : '已关闭'}</b>
                </div>
                <div>
                  <span>唤起浮条</span>
                  <b>Alt + 空格</b>
                </div>
              </div>
              <p className="rd-onb-note">之后可以在浮条右上角的齿轮里修改所有设置。</p>
            </>
          ) : null}
        </section>
      </main>

      <footer className="rd-onb-footer">
        <div className="rd-onb-foot-left">
          {step > 0 ? (
            <button
              type="button"
              className="rd-onb-btn rd-onb-btn-back"
              aria-label="返回上一步"
              title="返回上一步"
              onClick={back}
            >
              <IconBack size={15} />
              <span>返回</span>
            </button>
          ) : null}
          <span className="rd-onb-version">Reskydive {PRODUCT_VERSION}</span>
        </div>
        <button
          type="button"
          className="rd-onb-btn rd-onb-btn-primary"
          disabled={!canContinue || finishing}
          onClick={next}
        >
          {step === TOTAL_STEPS - 1 ? (finishing ? '正在完成…' : '开始使用') : '继续'}
        </button>
      </footer>
    </div>
  );
}
