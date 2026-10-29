import { defineConfig } from '@playwright/test';
import { resolve } from 'path';
import { loadIsolatedRuntime } from './tests/support/isolated-runtime.js';

const runtime = loadIsolatedRuntime();
const qiaoyouReplay = process.env.PLAYWRIGHT_QIAYOU === '1';

export default defineConfig({
  testDir: './tests/e2e',
  testIgnore: qiaoyouReplay
    ? ['**/*_(1).*', '**/debug-*.spec.js']
    : ['**/*_(1).*', '**/debug-*.spec.js', '**/qiaoyou-*.spec.js'],
  // 用例级 30s（默认 60s）：正常用例 1~4s，30s 余量 7 倍；
  // 失败用例原每个白烧 60s，是高负载时段拖慢全量的主因之一
  timeout: 30000,
  retries: 0,
  // 断言全局超时 10s（默认 5s）：高负载机器启动链慢，5s 余量不足曾致级联失败；
  // 断言即刻通过不空等，快机器无代价
  expect: { timeout: 10000 },
  // 必须串行：2026-10-24 实测 workers>1 时多 worker 共享同一隔离后端，
  // 账本守卫状态互踩导致大面积假失败（263/306 红）。并行化需先做
  // per-worker 独立后端或 spec 数据分域改造，见 docs/规范/测试规范.md。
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
