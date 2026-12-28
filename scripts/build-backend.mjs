import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import path from 'node:path';

const backendDir = path.resolve('backend');
const venvPython = path.join(
  backendDir,
  '.venv',
  process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python',
);

if (!existsSync(venvPython)) {
  console.error('[backend] missing backend/.venv — run "pnpm run backend:setup" first');
  process.exit(1);
}

const args = [
  '-m',
  'PyInstaller',
  '--noconfirm',
  '--clean',
  '--onefile',
  '--name',
  'reskydive-brain',
  '--distpath',
  'dist',
  '--workpath',
  'build',
  '--specpath',
  '.',
  '--collect-submodules',
  'uvicorn',
  '--collect-submodules',
  'websockets',
  '--hidden-import',
  'uvicorn.logging',
  '--hidden-import',
  'uvicorn.loops.auto',
  '--hidden-import',
  'uvicorn.protocols.http.auto',
  '--hidden-import',
  'uvicorn.protocols.websockets.auto',
  '--hidden-import',
  'uvicorn.lifespan.on',
  'app/server.py',
];

console.log('[backend] building reskydive-brain with PyInstaller');
execFileSync(venvPython, args, { cwd: backendDir, stdio: 'inherit' });

const exe = path.join(
  backendDir,
  'dist',
  process.platform === 'win32' ? 'reskydive-brain.exe' : 'reskydive-brain',
);
if (!existsSync(exe)) {
  console.error('[backend] build output missing:', exe);
  process.exit(1);
}
console.log('[backend] bundled:', exe);
