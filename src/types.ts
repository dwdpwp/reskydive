export type Theme = 'dark' | 'light';
export type View = 'home' | 'tasks' | 'settings';
export type BackendState = 'starting' | 'connected' | 'disconnected';

export interface BackendSnapshot {
  state: BackendState;
  latencyMs: number | null;
  port: number | null;
}

export interface BootstrapInfo {
  version: string;
  platform: string;
  packaged: boolean;
  theme: Theme;
  shortcut: string;
  shortcutRegistered: boolean;
  alwaysOnTop: boolean;
  initialView: View | null;
  backend: BackendSnapshot;
}

export interface TaskAck {
  id: string;
  epoch: number | null;
  status: string;
  text: string;
  receivedAt: number;
}

export interface TaskCreateResult {
  ok: boolean;
  task?: TaskAck;
  error?: string;
}

export interface ShortcutResult {
  ok: boolean;
  shortcut?: string;
  error?: string;
}
