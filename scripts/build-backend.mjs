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

// Bundled native / data-heavy packages. sherpa_onnx and onnxruntime ship
// DLLs and runtime files that PyInstaller cannot discover from imports alone.
const collectAll = [
  'sherpa_onnx',
  'onnxruntime',
  'sounddevice',
  'mss',
  'websockets',
  'uvicorn',
  'httpx',
  'certifi',
  'numpy',
  'PIL',
];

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
  '--add-data',
  `resources${path.delimiter}resources`,
];

for (const pkg of collectAll) {
  args.push('--collect-all', pkg);
}
args.push('server_entry.py');

console.log('[backend] building reskydive-brain with PyInstaller');
const started = Date.now();
execFileSync(venvPython, args, { cwd: backendDir, stdio: 'inherit' });
console.log(`[backend] PyInstaller finished in ${((Date.now() - started) / 1000).toFixed(1)}s`);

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
