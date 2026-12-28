import { build } from 'esbuild';
import { rmSync } from 'node:fs';

const dev = process.argv.includes('--dev');

rmSync('dist-electron', { recursive: true, force: true });

await build({
  entryPoints: {
    main: 'electron/main.ts',
    preload: 'electron/preload.ts',
  },
  outdir: 'dist-electron',
  bundle: true,
  platform: 'node',
  format: 'cjs',
  target: 'node20',
  external: ['electron', 'bufferutil', 'utf-8-validate'],
  sourcemap: dev,
  minify: !dev,
  logLevel: 'info',
});

console.log('[build] electron main + preload bundled');
