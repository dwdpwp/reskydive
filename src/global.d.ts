import type {
  BackendSnapshot,
  BootstrapInfo,
  ShortcutResult,
  TaskCreateResult,
  Theme,
  View,
} from './types';

declare global {
  interface Window {
    reskydive: {
      bootstrap(): Promise<BootstrapInfo>;
      setTheme(theme: Theme): Promise<{ ok: boolean }>;
      setShortcut(accel: string): Promise<ShortcutResult>;
      suspendShortcut(): Promise<{ ok: boolean }>;
      resumeShortcut(): Promise<{ ok: boolean; shortcut: string }>;
      setAlwaysOnTop(value: boolean): Promise<{ ok: boolean }>;
      minimize(): Promise<void>;
      hide(): Promise<void>;
      quit(): Promise<void>;
      createTask(text: string): Promise<TaskCreateResult>;
      onBackendStatus(callback: (snapshot: BackendSnapshot) => void): () => void;
      onNavigate(callback: (view: View) => void): () => void;
    };
  }
}

export {};
