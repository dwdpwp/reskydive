import { spawn } from 'node:child_process';
import { resolveElectronPath } from './electron-bin.mjs';

const child = spawn(resolveElectronPath(), process.argv.slice(2), { stdio: 'inherit' });
child.on('exit', (code, signal) => {
  process.exit(code ?? (signal ? 1 : 0));
});
