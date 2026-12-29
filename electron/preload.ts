/**
 * Reskydive preload: exposes `window.reskydive` to both renderer entries.
 * Context-isolated and sandboxed; channels are fixed to the shared protocol.
 */
import { contextBridge, ipcRenderer, type IpcRendererEvent } from 'electron';
import {
  IPC,
  type ActionEvent,
  type Appearance,
  type ApprovalEvent,
  type AudioEvent,
  type BackendSnapshot,
  type BootstrapInfo,
  type ConfigEvent,
  type ConfigPatch,
  type DisplayInfo,
  type ErrorEvent,
  type HistoryDetailEvent,
  type HistoryEvent,
  type MemoryEvent,
  type NoticeEvent,
  type OverlayOp,
  type ReskydiveApi,
  type ShortcutInfo,
  type StateEvent,
  type TestLlmPayload,
  type TestResultEvent,
  type TranscriptEvent,
  type UiCommand,
  type Unsubscribe,
  type VoiceEvent,
} from './protocol';

function subscribe<T>(name: string, callback: (payload: T) => void): Unsubscribe {
  const listener = (_event: IpcRendererEvent, eventName: string, payload: T): void => {
    if (eventName === name) callback(payload);
  };
  ipcRenderer.on(IPC.event, listener);
  return () => {
    ipcRenderer.removeListener(IPC.event, listener);
  };
}

function subscribeChannel<T>(channel: string, callback: (payload: T) => void): Unsubscribe {
  const listener = (_event: IpcRendererEvent, payload: T): void => {
    callback(payload);
  };
  ipcRenderer.on(channel, listener);
  return () => {
    ipcRenderer.removeListener(channel, listener);
  };
}

const api: ReskydiveApi = {
  bootstrap: () => ipcRenderer.invoke(IPC.bootstrap) as Promise<BootstrapInfo>,

  sendUserText: (text: string) => ipcRenderer.send(IPC.cmd, 'user_text', text),
  stop: () => ipcRenderer.send(IPC.cmd, 'stop'),
  respondApproval: (id: string, allow: boolean) => ipcRenderer.send(IPC.cmd, 'approval_response', id, allow === true),
  setConfig: (patch: ConfigPatch) => ipcRenderer.send(IPC.cmd, 'set_config', patch),
  getConfig: () => ipcRenderer.send(IPC.cmd, 'get_config'),
  getHistory: (limit?: number) => ipcRenderer.send(IPC.cmd, 'get_history', limit),
  getHistoryDetail: (id: string) => ipcRenderer.send(IPC.cmd, 'get_history_detail', id),
  clearHistory: () => ipcRenderer.send(IPC.cmd, 'clear_history'),
  getMemory: () => ipcRenderer.send(IPC.cmd, 'get_memory'),
  clearMemory: () => ipcRenderer.send(IPC.cmd, 'clear_memory'),
  deleteMemory: (id: number) => ipcRenderer.send(IPC.cmd, 'delete_memory', id),
  testLlm: (payload?: TestLlmPayload) => ipcRenderer.send(IPC.cmd, 'test_llm', payload),
  ping: () => ipcRenderer.send(IPC.cmd, 'ping'),

  resizeBar: (height: number) => ipcRenderer.send(IPC.barResize, height),
  hideBar: () => ipcRenderer.send(IPC.barHide),
  openDataDir: () => ipcRenderer.send(IPC.openDataDir),
  openExternal: (url: string) => ipcRenderer.send(IPC.openExternal, url),
  quitApp: () => ipcRenderer.send(IPC.quit),
  completeOnboarding: (patch?: ConfigPatch) => ipcRenderer.send(IPC.onboardingComplete, patch),
  showOnboarding: () => ipcRenderer.send(IPC.showOnboarding),
  dismissOnboarding: () => ipcRenderer.send(IPC.onboardingDismiss),
  overlayReady: () => ipcRenderer.send(IPC.overlayReady),
  smokeReady: () => ipcRenderer.send(IPC.smokeReady),

  onState: (cb: (e: StateEvent) => void) => subscribe<StateEvent>('state', cb),
  onTranscript: (cb: (e: TranscriptEvent) => void) => subscribe<TranscriptEvent>('transcript', cb),
  onAction: (cb: (e: ActionEvent) => void) => subscribe<ActionEvent>('action', cb),
  onApproval: (cb: (e: ApprovalEvent) => void) => subscribe<ApprovalEvent>('approval', cb),
  onConfig: (cb: (e: ConfigEvent) => void) => subscribe<ConfigEvent>('config', cb),
  onHistory: (cb: (e: HistoryEvent) => void) => subscribe<HistoryEvent>('history', cb),
  onHistoryDetail: (cb: (e: HistoryDetailEvent) => void) => subscribe<HistoryDetailEvent>('history_detail', cb),
  onMemory: (cb: (e: MemoryEvent) => void) => subscribe<MemoryEvent>('memory', cb),
  onAudio: (cb: (e: AudioEvent) => void) => subscribe<AudioEvent>('audio', cb),
  onVoice: (cb: (e: VoiceEvent) => void) => subscribe<VoiceEvent>('voice', cb),
  onError: (cb: (e: ErrorEvent) => void) => subscribe<ErrorEvent>('error', cb),
  onNotice: (cb: (e: NoticeEvent) => void) => subscribe<NoticeEvent>('notice', cb),
  onTestResult: (cb: (e: TestResultEvent) => void) => subscribe<TestResultEvent>('test_result', cb),
  onBackend: (cb: (snapshot: BackendSnapshot) => void) => subscribe<BackendSnapshot>('backend', cb),
  onAppearance: (cb: (appearance: Appearance) => void) => subscribe<Appearance>('appearance', cb),
  onShortcut: (cb: (info: ShortcutInfo) => void) => subscribe<ShortcutInfo>('shortcut', cb),
  onUiCommand: (cb: (command: UiCommand) => void) =>
    subscribe<{ command: UiCommand }>('ui', (payload) => cb(payload.command)),

  onOverlay: (cb: (op: OverlayOp) => void) => subscribeChannel<OverlayOp>(IPC.overlay, cb),
  onOverlaySync: (cb: (ops: OverlayOp[]) => void) =>
    subscribeChannel<OverlayOp[]>(IPC.overlaySync, (ops) => cb(Array.isArray(ops) ? ops : [])),
  onDisplay: (cb: (display: DisplayInfo) => void) => subscribeChannel<DisplayInfo>(IPC.overlayDisplay, cb),
};

contextBridge.exposeInMainWorld('reskydive', api);
