/**
 * Tiny fan-out bus for audio level events: the Bar owns the IPC subscription
 * and forwards levels here; the pill waveform and the reply-sheet mic read
 * from it via useSyncExternalStore without prop drilling.
 */

export interface AudioSnapshot {
  level: number;
  speaking: boolean;
  at: number;
}

let snapshot: AudioSnapshot = { level: 0, speaking: false, at: 0 };
const listeners = new Set<() => void>();

export const audioBus = {
  push(level: number, speaking = false): void {
    snapshot = { level: Math.max(0, Math.min(1, Number.isFinite(level) ? level : 0)), speaking, at: Date.now() };
    for (const listener of listeners) listener();
  },
  reset(): void {
    snapshot = { level: 0, speaking: false, at: 0 };
    for (const listener of listeners) listener();
  },
  subscribe(listener: () => void): () => void {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  },
  getSnapshot(): AudioSnapshot {
    return snapshot;
  },
};
