/** Renderer-side shared types + re-exports of the protocol. */
import type { ThemeMode, VoiceEvent } from '../electron/protocol';

export * from '../electron/protocol';

export type SettingsPage =
  | 'main'
  | 'ai'
  | 'voice'
  | 'thinking'
  | 'appearance'
  | 'shortcut'
  | 'memory'
  | 'history'
  | 'more';

export type Panel =
  | { kind: 'none' }
  | { kind: 'reply' }
  | { kind: 'approval' }
  | { kind: 'settings'; stack: SettingsPage[] };

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  partial: boolean;
  ts: number;
  /** optimistic local echo of a just-sent user message */
  local?: boolean;
}

export interface Notice {
  id: number;
  level: 'info' | 'warn' | 'error';
  message: string;
}

export const SETTINGS_TITLES: Record<SettingsPage, string> = {
  main: '设置',
  ai: '你的 AI',
  voice: '语音',
  thinking: '思考',
  appearance: '外观',
  shortcut: '快捷键',
  memory: '记忆',
  history: '历史记录',
  more: '更多',
};

export function defaultVoice(): VoiceEvent {
  return { type: 'voice', enabled: true, asrReady: false, mode: 'local', downloading: null, error: null };
}

export function themeLabel(theme: ThemeMode): string {
  return theme === 'dark' ? '深色' : theme === 'light' ? '浅色' : '跟随系统';
}

/** Working-state verb → Chinese label (fallback to "操作"). */
const VERB_MAP: Record<string, string> = {
  click: '点击',
  double_click: '双击',
  right_click: '右键点击',
  move: '移动',
  drag: '拖动',
  type: '输入',
  key: '按键',
  hotkey: '快捷键',
  scroll: '滚动',
  wait: '等待',
  observe: '观察屏幕',
  screenshot: '查看屏幕',
  open_app: '打开应用',
  open_url: '打开链接',
  launch: '启动',
  focus: '切换窗口',
  run: '运行命令',
  shell: '运行命令',
  exec: '运行命令',
  read: '读取',
  write: '写入',
  ask: '询问',
  done: '完成',
  finish: '完成',
  stop: '停止',
};

export function verbLabel(verb: string): string {
  const key = (verb ?? '').trim().toLowerCase();
  if (!key) return '操作';
  if (VERB_MAP[key]) return VERB_MAP[key];
  const head = key.split(/[_\-.]/)[0];
  if (VERB_MAP[head]) return VERB_MAP[head];
  return '操作';
}

export function compactCommand(command: string, max = 72): string {
  const flat = (command ?? '').replace(/\s+/g, ' ').trim();
  if (flat.length <= max) return flat;
  return `${flat.slice(0, max - 1)}…`;
}
