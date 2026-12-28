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
  console.log('[backend] creating virtualenv with uv');
  execFileSync('uv', ['venv', '--python', '3.12', '.venv'], { cwd: backendDir, stdio: 'inherit' });
}

console.log('[backend] installing runtime dependencies');
execFileSync('uv', ['pip', 'install', '-r', 'requirements.txt'], { cwd: backendDir, stdio: 'inherit' });

console.log('[backend] installing bundler (pyinstaller)');
execFileSync('uv', ['pip', 'install', 'pyinstaller'], { cwd: backendDir, stdio: 'inherit' });

console.log('[backend] environment ready');
