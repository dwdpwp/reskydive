/**
 * 支持的模型服务商与获取 API Key 的入口。
 * 界面只展示模型名（GPT / Gemini / Claude / DeepSeek / Kimi / Qwen / GLM）
 * 与中转平台名（OpenCode / OpenRouter / TrustedRouter），
 * 图标使用各家的官方标志。
 */
import { ProviderIcon, type ProviderIconId } from './brandIcons';

export interface ProviderLink {
  id: ProviderIconId;
  /** 模型名（仍在既有代码里以 name 字段引用） */
  name: string;
  url: string;
}

export const PROVIDER_LINKS: ReadonlyArray<ProviderLink> = [
  { id: 'openai', name: 'GPT', url: 'https://platform.openai.com/api-keys' },
  { id: 'gemini', name: 'Gemini', url: 'https://aistudio.google.com/app/apikey' },
  { id: 'anthropic', name: 'Claude', url: 'https://console.anthropic.com/settings/keys' },
  { id: 'deepseek', name: 'DeepSeek', url: 'https://platform.deepseek.com/api_keys' },
  { id: 'moonshot', name: 'Kimi', url: 'https://platform.moonshot.cn/console/api-keys' },
  { id: 'qwen', name: 'Qwen', url: 'https://bailian.console.aliyun.com/?apiKey=1#/api-key' },
  { id: 'zhipu', name: 'GLM', url: 'https://open.bigmodel.cn/usercenter/apikeys' },
  { id: 'opencode', name: 'OpenCode', url: 'https://opencode.ai/go' },
  { id: 'openrouter', name: 'OpenRouter', url: 'https://openrouter.ai/keys' },
  { id: 'trustedrouter', name: 'TrustedRouter', url: 'https://trustedrouter.com/console/api-keys' },
];

export function BrandIcon({ provider, size = 24 }: { provider: ProviderLink; size?: number }) {
  return <ProviderIcon id={provider.id} size={size} />;
}

export { ProviderIcon };
export type { ProviderIconId };
