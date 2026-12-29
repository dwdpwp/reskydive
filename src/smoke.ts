/**
 * Deterministic demo data for smoke screenshots. Injected purely in the
 * renderer based on `bootstrap.smoke.view`; never depends on backend events.
 */
import {
  cloneDefaultConfig,
  type ActionEvent,
  type AgentState,
  type ApprovalEvent,
  type ChatMessage,
  type HistoryItem,
  type MemoryItem,
  type Panel,
  type PublicConfig,
  type SmokeView,
  type VoiceEvent,
} from './types';

export interface SmokeDemo {
  config: PublicConfig;
  agent: { state: AgentState; detail?: string };
  voice: VoiceEvent;
  messages: ChatMessage[];
  lastAction: ActionEvent | null;
  approval: ApprovalEvent | null;
  panel: Panel;
  historyItems: HistoryItem[] | null;
  memoryItems: MemoryItem[] | null;
}

const REPLY_ANSWER = [
  '已整理成三条要点，发给你：',
  '',
  '1. 本周五前完成语音浮条的视觉走查，问题清单直接贴回群里。',
  '2. 设置页的“思考”分页默认开启结束前反思验证，最多 50 步。',
  '3. 下周一上午 10 点做一次完整流程演示，覆盖审批与历史记录。',
  '',
  '需要我把它发到微信文件传输助手吗？',
].join('\n');

export function getSmokeDemo(view: SmokeView, baseConfig: PublicConfig): SmokeDemo {
  const now = Date.now();
  const config = cloneDefaultConfig();
  config.llm.apiKeySet = view !== 'onboarding';
  if (config.llm.apiKeySet) {
    config.llm.baseUrl = baseConfig.llm.baseUrl || config.llm.baseUrl;
    config.llm.model = baseConfig.llm.model || config.llm.model;
  }
  const voice: VoiceEvent = {
    type: 'voice',
    enabled: true,
    asrReady: true,
    mode: 'local',
    downloading: null,
    error: null,
  };
  const base: SmokeDemo = {
    config,
    agent: { state: 'idle' },
    voice,
    messages: [],
    lastAction: null,
    approval: null,
    panel: { kind: 'none' },
    historyItems: null,
    memoryItems: null,
  };

  const userMsg = (text: string): ChatMessage => ({
    id: `smoke-u-${now}`,
    role: 'user',
    text,
    partial: false,
    ts: now,
  });
  const assistantMsg = (text: string, partial = false): ChatMessage => ({
    id: `smoke-a-${now}`,
    role: 'assistant',
    text,
    partial,
    ts: now,
  });

  switch (view) {
    case 'listening':
      return {
        ...base,
        agent: { state: 'listening' },
        messages: [
          {
            id: 'smoke-u-partial',
            role: 'user',
            text: '帮我整理一下今天的会议要点',
            partial: true,
            ts: now,
          },
        ],
      };
    case 'working':
      return {
        ...base,
        agent: { state: 'working', detail: '正在输入会议要点…' },
        messages: [userMsg('把桌面上的会议纪要整理成三条要点，发到微信文件传输助手。')],
        lastAction: {
          type: 'action',
          id: 'smoke-action-1',
          command: 'type "今天的产品例会确定了三件事：一、语音浮条视觉走查…"',
          verb: 'type',
          status: 'running',
        },
      };
    case 'reply':
      return {
        ...base,
        panel: { kind: 'reply' },
        messages: [
          userMsg('把桌面上的会议纪要整理成三条要点，发到微信文件传输助手。'),
          assistantMsg(REPLY_ANSWER),
        ],
      };
    case 'approval':
      return {
        ...base,
        agent: { state: 'approval' },
        messages: [userMsg('把整理好的三条要点发送到微信文件传输助手。')],
        approval: {
          type: 'approval',
          id: 'smoke-approval-1',
          title: '需要你确认',
          message: '即将执行：点击“发送”，把整理好的三条要点发送到微信文件传输助手。',
          detail: '目标窗口：微信 · 文件传输助手',
        },
        panel: { kind: 'approval' },
      };
    case 'settings':
      return {
        ...base,
        panel: { kind: 'settings', stack: ['main'] },
        memoryItems: demoMemory(now),
        historyItems: null,
      };
    case 'history':
      return {
        ...base,
        panel: { kind: 'settings', stack: ['main', 'history'] },
        historyItems: demoHistory(now),
      };
    case 'onboarding':
    case 'idle-light':
    case 'idle':
    default:
      return base;
  }
}

function demoHistory(now: number): HistoryItem[] {
  return [
    {
      id: 'h-1',
      title: '整理会议纪要并发送',
      updatedAt: now - 32 * 60 * 1000,
      status: 'done',
      steps: 4,
      userText: '把桌面上的会议纪要整理成三条要点，发到微信文件传输助手。',
      assistantText: '已整理成三条要点并发送到微信文件传输助手。',
    },
    {
      id: 'h-2',
      title: '整理下载目录里的截图',
      updatedAt: now - 3 * 3600 * 1000,
      status: 'done',
      steps: 2,
      userText: '把下载目录里的截图按应用分好类。',
      assistantText: '已按应用分好类。',
    },
    {
      id: 'h-3',
      title: '查询今日天气并提醒带伞',
      updatedAt: now - 26 * 3600 * 1000,
      status: 'stopped',
      steps: 1,
      userText: '看看今天下午会不会下雨。',
      assistantText: '在打开浏览器时被手动停止。',
    },
    {
      id: 'h-4',
      title: '重命名下载目录里的截图',
      updatedAt: now - 2 * 86400 * 1000,
      status: 'failed',
      steps: 6,
      userText: '把下载目录里的截图按日期重命名。',
      assistantText: '没找到“下载”目录，请确认路径。',
    },
    {
      id: 'h-5',
      title: '总结这份 PDF 的要点',
      updatedAt: now - 4 * 86400 * 1000,
      status: 'done',
      steps: 3,
      userText: '总结一下这份 PDF 的要点。',
      assistantText: '共三条要点：……',
    },
  ];
}

function demoMemory(now: number): MemoryItem[] {
  return [
    {
      id: 1,
      text: '用户偏好：会议纪要整理成不超过五条要点，按优先级排序。',
      kind: 'preference',
      createdAt: now - 2 * 86400 * 1000,
    },
    {
      id: 2,
      text: '常用的发送对象是微信“文件传输助手”。',
      kind: 'habit',
      createdAt: now - 5 * 86400 * 1000,
    },
    {
      id: 3,
      text: '工作目录是 D:\\工作\\周报，周一上午需要提交。',
      kind: 'fact',
      createdAt: now - 9 * 86400 * 1000,
    },
  ];
}
