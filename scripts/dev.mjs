import { execFileSync, spawn } from 'node:child_process';
import { createServer } from 'vite';
import { resolveElectronPath } from './electron-bin.mjs';

const electronPath = resolveElectronPath();

execFileSync(process.execPath, ['scripts/build-electron.mjs', '--dev'], { stdio: 'inherit' });

const server = await createServer({
  server: { host: '127.0.0.1', port: 5173, strictPort: true },
});
await server.listen();
server.printUrls();

const url = server.resolvedUrls?.local?.[0] ?? 'http://127.0.0.1:5173/';
const child = spawn(electronPath, ['.'], {
  stdio: 'inherit',
  env: {
    ...process.env,
    NODE_ENV: 'development',
    VITE_DEV_SERVER_URL: url,
  },
});

let closing = false;
async function shutdown(code) {
  if (closing) return;
  closing = true;
  try {
    await server.close();
  } catch {
    /* ignore */
  }
  process.exit(code ?? 0);
}

child.on('exit', (code) => void shutdown(code));
process.on('SIGINT', () => child.kill());
process.on('SIGTERM', () => child.kill());
