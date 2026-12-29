import { spawn } from 'node:child_process';
import { copyFileSync, existsSync, mkdirSync, rmSync } from 'node:fs';
import path from 'node:path';
import { resolveElectronPath } from './electron-bin.mjs';

const electronPath = resolveElectronPath();
const root = process.cwd();
const shotsDir = path.join(root, 'docs', 'screenshots');
mkdirSync(shotsDir, { recursive: true });

/**
 * One case per bar state. The renderer injects deterministic demo data for the
 * requested view (bootstrap `smoke.view`) while still connecting to the local
 * brain, so every screenshot doubles as a connectivity smoke test.
 */
const CASES = [
  { view: 'idle', theme: 'dark', name: 'bar-idle.png' },
  { view: 'listening', theme: 'dark', name: 'bar-listening.png' },
  { view: 'working', theme: 'dark', name: 'bar-working.png' },
  { view: 'reply', theme: 'dark', name: 'bar-reply.png' },
  { view: 'approval', theme: 'dark', name: 'bar-approval.png' },
  { view: 'settings', theme: 'dark', name: 'bar-settings.png' },
  { view: 'history', theme: 'dark', name: 'bar-history.png' },
  { view: 'onboarding', theme: 'dark', name: 'onboarding-welcome.png' },
  { view: 'idle-light', theme: 'light', name: 'bar-idle-light.png' },
];

const OBSOLETE = ['home-dark.png', 'home-light.png', 'settings-dark.png', 'settings-light.png', 'bar-setup.png'];
for (const file of OBSOLETE) rmSync(path.join(shotsDir, file), { force: true });

function isAlive(pid) {
  if (!pid) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err && err.code === 'EPERM';
  }
}

function runCase(testCase, index) {
  return new Promise((resolve) => {
    const tmp = path.join(root, '.smoke-tmp', String(index));
    rmSync(tmp, { recursive: true, force: true });
    mkdirSync(tmp, { recursive: true });

    const child = spawn(electronPath, ['.'], {
      cwd: root,
      env: {
        ...process.env,
        RESKYDIVE_SMOKE_DIR: tmp,
        RESKYDIVE_SMOKE_THEME: testCase.theme,
        RESKYDIVE_SMOKE_VIEW: testCase.view,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    let stdout = '';
    let stderr = '';
    const timer = setTimeout(() => {
      stderr += '\n[smoke] timed out after 60s, killing electron';
      child.kill();
    }, 60000);

    child.stdout.on('data', (chunk) => {
      stdout += chunk;
      process.stdout.write(chunk);
    });
    child.stderr.on('data', (chunk) => {
      stderr += chunk;
    });

    child.on('exit', (code) => {
      clearTimeout(timer);
      const line = stdout.split(/\r?\n/).find((item) => item.startsWith('__SMOKE__'));
      let payload = null;
      if (line) {
        try {
          payload = JSON.parse(line.slice('__SMOKE__'.length));
        } catch {
          payload = null;
        }
      }
      const backendAlive = payload?.backendPid ? isAlive(payload.backendPid) : null;
      let shot = null;
      if (payload?.file && existsSync(payload.file)) {
        shot = path.join(shotsDir, testCase.name);
        copyFileSync(payload.file, shot);
      }
      resolve({
        view: testCase.view,
        theme: testCase.theme,
        name: testCase.name,
        exitCode: code,
        payload,
        backendAlive,
        shot,
        stderr: stderr.slice(-2500),
      });
    });
  });
}

const results = [];
for (let i = 0; i < CASES.length; i += 1) {
  const result = await runCase(CASES[i], i);
  results.push(result);
  const ok =
    result.exitCode === 0 &&
    result.payload?.ok === true &&
    result.payload?.connected === true &&
    result.backendAlive === false &&
    Boolean(result.shot);
  console.log(
    `[smoke] ${result.name} (view=${result.view}, theme=${result.theme}): ${ok ? 'PASS' : 'FAIL'} ` +
      `(exit=${result.exitCode}, connected=${result.payload?.connected}, ` +
      `backendAlive=${result.backendAlive}, latency=${result.payload?.backend?.latencyMs}ms, ` +
      `shortcut=${result.payload?.shortcut} registered=${result.payload?.shortcutRegistered}, ` +
      `protected=${result.payload?.contentProtected})`,
  );
  if (!ok) {
    console.log('[smoke] payload:', JSON.stringify(result.payload));
    if (result.stderr) console.log('[smoke] stderr tail:\n' + result.stderr);
  }
}

const failed = results.filter(
  (result) =>
    !(
      result.exitCode === 0 &&
      result.payload?.ok === true &&
      result.payload?.connected === true &&
      result.backendAlive === false &&
      Boolean(result.shot)
    ),
);
if (failed.length > 0) {
  console.error(`[smoke] ${failed.length} case(s) failed`);
  process.exit(1);
}
console.log(`[smoke] all ${results.length} cases passed`);
