import { execFileSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, readFileSync, realpathSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import electron from 'electron';

/**
 * Resolve a usable Electron binary for this machine.
 *
 * - Always use the real binary, never the pnpm symlink (Electron crashes when
 *   started through a symlink on Windows).
 * - When the project directory carries a Low mandatory integrity label (set by
 *   the sandboxed shell this workspace was created from), Windows runs any
 *   executable inside it at Low integrity: Chromium's sandbox cannot start and
 *   the app cannot write its userData under %APPDATA%. In that case copy the
 *   Electron dist once to a normal (Medium-integrity) location under
 *   %LOCALAPPDATA% and launch from there. On normal machines this is a no-op.
 */
export function resolveElectronPath() {
  const real = realpathSync(electron);
  if (process.platform !== 'win32' || !isLowIntegrity(real)) return real;

  const distDir = path.dirname(real);
  const version = readFileSync(path.join(distDir, 'version'), 'utf8').trim();
  const base = process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local');
  const target = path.join(base, 'reskydive-electron', version);
  const exe = path.join(target, 'electron.exe');
  if (!existsSync(exe) || !existsSync(path.join(target, 'resources', 'default_app.asar'))) {
    rmSync(target, { recursive: true, force: true });
    mkdirSync(target, { recursive: true });
    cpSync(distDir, target, { recursive: true });
  }
  return exe;
}

function isLowIntegrity(file) {
  try {
    // Use the absolute path: some shells (MSYS) do not have System32 on PATH.
    const icacls = process.env.SystemRoot
      ? path.join(process.env.SystemRoot, 'System32', 'icacls.exe')
      : 'icacls';
    const out = execFileSync(icacls, [file], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    return /Low Mandatory Level/i.test(out);
  } catch {
    // When icacls cannot be run, assume the worse and use the safe copy.
    return true;
  }
}
