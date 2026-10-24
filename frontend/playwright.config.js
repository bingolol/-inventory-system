import { defineConfig } from '@playwright/test';
import { resolve } from 'path';
import { loadIsolatedRuntime } from './tests/support/isolated-runtime.js';

const runtime = loadIsolatedRuntime();

export default defineConfig({
  testDir: './tests/e2e',
  testIgnore: ['**/*_(1).*', '**/debug-*.spec.js', '**/qiaoyou-*.spec.js'],
  timeout: 60000,
  retries: 0,
  // 必须串行：2026-10-24 实测 workers>1 时多 worker 共享同一隔离后端，
  // 账本守卫状态互踩导致大面积假失败（263/306 红）。并行化需先做
  // per-worker 独立后端或 spec 数据分域改造，见 docs/测试规范.md。
  workers: 1,
  outputDir: runtime.output_dir,
  reporter: [['list'], ['json', { outputFile: resolve(runtime.output_dir, 'report.json') }]],
  globalSetup: resolve('./tests/e2e/global-setup.js'),
  use: {
    baseURL: runtime.frontend_url,
    headless: true,
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    storageState: runtime.auth_state,
    extraHTTPHeaders: { 'X-Instance-ID': runtime.identity.instance_id },
  },
});
