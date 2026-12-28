import { contextBridge, ipcRenderer } from 'electron';

const api = {
  bootstrap: () => ipcRenderer.invoke('app:bootstrap'),
  setTheme: (theme: string) => ipcRenderer.invoke('theme:set', theme),
  setShortcut: (accel: string) => ipcRenderer.invoke('shortcut:set', accel),
  suspendShortcut: () => ipcRenderer.invoke('shortcut:suspend'),
  resumeShortcut: () => ipcRenderer.invoke('shortcut:resume'),
  setAlwaysOnTop: (value: boolean) => ipcRenderer.invoke('window:always-on-top', value),
  minimize: () => ipcRenderer.invoke('window:minimize'),
  hide: () => ipcRenderer.invoke('window:hide'),
  quit: () => ipcRenderer.invoke('window:quit'),
  createTask: (text: string) => ipcRenderer.invoke('task:create', text),
  onBackendStatus: (callback: (snapshot: unknown) => void) => {
    const listener = (_event: unknown, snapshot: unknown) => callback(snapshot);
    ipcRenderer.on('backend:status', listener);
    return () => {
      ipcRenderer.removeListener('backend:status', listener);
    };
  },
  onNavigate: (callback: (view: string) => void) => {
    const listener = (_event: unknown, view: string) => callback(view);
    ipcRenderer.on('navigate', listener);
    return () => {
      ipcRenderer.removeListener('navigate', listener);
    };
  },
};

contextBridge.exposeInMainWorld('reskydive', api);
