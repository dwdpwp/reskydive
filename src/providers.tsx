/**
 * 支持的模型服务商与购买 / 获取 API Key 的入口。
 */
export interface ProviderLink {
  id: string;
  name: string;
  url: string;
  color: string;
}

export const PROVIDER_LINKS: ReadonlyArray<ProviderLink> = [
  { id: 'openai', name: 'OpenAI', url: 'https://platform.openai.com/api-keys', color: '#10a37f' },
  { id: 'google', name: 'Google Gemini', url: 'https://aistudio.google.com/app/apikey', color: '#4285f4' },
  { id: 'anthropic', name: 'Anthropic', url: 'https://console.anthropic.com/settings/keys', color: '#d97757' },
  { id: 'deepseek', name: 'DeepSeek', url: 'https://platform.deepseek.com/api_keys', color: '#4d6bfe' },
  { id: 'moonshot', name: 'Kimi', url: 'https://platform.moonshot.cn/console/api-keys', color: '#7c5cff' },
  { id: 'qwen', name: '通义千问', url: 'https://bailian.console.aliyun.com/?apiKey=1#/api-key', color: '#6a5cff' },
  { id: 'zhipu', name: '智谱 GLM', url: 'https://open.bigmodel.cn/usercenter/apikeys', color: '#2b6cff' },
  { id: 'opencode', name: 'OpenCode Go', url: 'https://opencode.ai/go', color: '#2b2b2b' },
];

export function BrandIcon({ provider, size = 28 }: { provider: ProviderLink; size?: number }) {
  const letter = provider.id === 'moonshot' ? 'K' : provider.name.slice(0, 1).toUpperCase();
  return (
    <span
      className="rd-brand-icon"
      aria-hidden="true"
      style={{
        width: size,
        height: size,
        borderRadius: Math.round(size * 0.28),
        background: provider.color,
        fontSize: Math.round(size * 0.46),
      }}
    >
      {letter}
    </span>
  );
}
