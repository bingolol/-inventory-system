import { test, expect } from '@playwright/test';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';

// #334 回归：纳税人身份显示三态化（AccountSettingsPanel「纳税人身份」行 + Layout 侧栏 side-type）。
//
// 已确认身份的账本两处显示具体身份；身份列值未知时显示「身份待核实」，不出现默认身份。
//
// 浏览器层形态边界（隔离环境通过业务接口造不出「列值有值但身份未确认」的真实迁移账本：
// 建账必写已确认初始身份、变更必写已确认记录、生效日不许未来）——列值未知的浏览器可达
// 形态是「当前账本不存在」的 store 占位对象（taxpayer_type 字段缺失），覆盖与迁移账本
// 同一条显示判定路径（taxpayer_type 非 general/small_scale → 身份待核实）；面板处
// 列值缺失的未确认形态由 vitest 组件测试 TaxpayerIdentityDisplay.test.js 真挂载覆盖。
const runtime = loadIsolatedRuntime();

test.describe('纳税人身份三态显示', () => {
  const sideType = page => page.locator('.side-type');
  // el-descriptions border 模式渲染为 table：身份值在「纳税人身份」标签格的右侧格
  const identityValue = page => page.locator('tr', { hasText: '纳税人身份' }).locator('td').nth(1);

  test('已确认小规模账本：两处显示小规模纳税人，不出现待核实', async ({ page }) => {
    await page.goto('/dashboard');
    await expect(sideType(page)).toHaveText('小规模纳税人');

    await page.goto('/admin?tab=account');
    await expect(identityValue(page)).toContainText('小规模纳税人');
    await expect(identityValue(page)).not.toContainText('身份待核实');
    await expect(sideType(page)).not.toContainText('身份待核实');
  });

  test('登记身份变更到一般纳税人：两处跟随显示一般纳税人，确认链不受影响', async ({ page }) => {
    const token = await (async () => {
      await page.goto('/dashboard');
      return page.evaluate(() => localStorage.getItem('auth_access_token'));
    })();
    const headers = {
      'X-Instance-ID': runtime.identity.instance_id,
      'X-Operator': 'user',
      Authorization: 'Bearer ' + token,
    };

    // 新建账本并把初始身份基线落在过去：当天建账的初始生效日是建账日，
    // 当天再登记变更会与初始记录撞生效日（DUPLICATE_ENTRY），必须给基线留出可变更日期。
    const created = await page.request.post(runtime.backend_url + '/api/accounts', { headers,
      data: {
        name: '身份三态e2e账本', type: 'company', code: 'identity-e2e-' + runtime.identity.instance_id.slice(0, 8),
        taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city', initial_effective_date: '2026-01-01',
      } });
    expect(created.status()).toBe(200);
    const account = await created.json();
    const scoped = { ...headers, 'X-Account-ID': String(account.id), 'X-Ledger-UID': account.ledger_uid };

    // 变更走正式入口 PUT /api/accounts/{id}（record_type_change 写已确认历史并重算列值）
    const updated = await page.request.put(`${runtime.backend_url}/api/accounts/${account.id}`, { headers: scoped,
      data: { name: account.name, taxpayer_type: 'general', effective_date: '2026-06-01', basis: 'e2e 身份三态回归' } });
    expect(updated.status()).toBe(200);
    expect((await updated.json()).taxpayer_type).toBe('general');

    // 确认链不受影响：身份历史两条记录都可查且已确认
    const identities = await page.request.get(`${runtime.backend_url}/api/accounts/${account.id}/taxpayer-identities`, { headers: scoped });
    expect(identities.status()).toBe(200);
    const records = await identities.json();
    expect(records).toHaveLength(2);
    for (const record of records) expect(record.confirmation_status).toBe('confirmed');

    await page.addInitScript(({ id, ledger_uid }) => {
      localStorage.setItem('currentAccountId', String(id));
      localStorage.setItem('currentLedgerUid', ledger_uid);
    }, account);
    await page.goto('/dashboard');
    await expect(sideType(page)).toHaveText('一般纳税人');

    await page.goto('/admin?tab=account');
    await expect(identityValue(page)).toContainText('一般纳税人');
    await expect(identityValue(page)).not.toContainText('身份待核实');
    await expect(sideType(page)).not.toContainText('身份待核实');
  });

  test('同数字号的旧代际在真实账本列表返回后必须重新选择', async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('currentLedgerUid', '0'.repeat(32));
    });
    const loaded = page.waitForResponse(response =>
      response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/accounts');
    await page.goto('/expenses');
    expect((await loaded).ok()).toBe(true);
    await expect.poll(() => page.evaluate(() => localStorage.getItem('currentLedgerUid'))).toBe('');
    await expect(page.getByRole('button', { name: '新增费用', exact: true })).toHaveCount(0);

    const requestsAfterSelection = [];
    page.on('request', request => {
      if (new URL(request.url()).pathname === '/api/expenses') requestsAfterSelection.push(request);
    });
    await page.locator('.acct-sl').click();
    await page.getByRole('option', { name: '隔离测试公司' }).click();
    await expect(page.getByRole('button', { name: '新增费用', exact: true })).toBeVisible();
    await expect.poll(() => page.evaluate(() => localStorage.getItem('currentLedgerUid'))).toBe(runtime.ledger_uid);
    await expect.poll(() => requestsAfterSelection.length).toBeGreaterThan(0);
    expect(requestsAfterSelection[0].headers()['x-ledger-uid']).toBe(runtime.ledger_uid);
  });

  test('删空账后旧的 58 元费用表单不进入新账或形成凭证', async ({ page }) => {
    await page.goto('/dashboard');
    const token = await page.evaluate(() => localStorage.getItem('auth_access_token'));
    const base = {
      'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user',
      Authorization: 'Bearer ' + token,
    };
    const scoped = book => ({ ...base, 'X-Account-ID': String(book.id), 'X-Ledger-UID': book.ledger_uid });
    const api = path => runtime.backend_url + '/api' + path;
    const create = async name => {
      const response = await page.request.post(api('/accounts'), { headers: base,
        data: { name, code: name, type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'county' } });
      expect(response.status()).toBe(200);
      return response.json();
    };
    const a = await create('假账旧费用表单甲');
    await page.addInitScript(({ id, ledger_uid }) => {
      localStorage.setItem('currentAccountId', String(id));
      localStorage.setItem('currentLedgerUid', ledger_uid);
    }, a);
    await page.goto('/expenses');
    await page.getByRole('button', { name: '新增费用', exact: true }).click();
    const form = page.getByRole('dialog', { name: '新增费用' });
    const date = form.locator('.ff:has(> .fl:text-is("日期")) input');
    await date.fill('2026-08-01');
    await date.press('Tab');
    await form.getByPlaceholder('如 办公用品').fill('办公用品');
    await form.locator('.ff:has(> .fl:text-is("金额")) input').fill('58');
    await form.locator('textarea').fill('合成旧账草式，不得记入别账');

    expect((await page.request.delete(api('/accounts/' + a.id), { headers: scoped(a) })).status()).toBe(200);
    const b = await create('假账新费用表单乙');
    expect(b.id).toBeGreaterThan(a.id);
    const saving = page.waitForResponse(response =>
      response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/expenses');
    await form.getByRole('button', { name: '保存', exact: true }).click();
    const response = await saving;
    expect(response.status()).toBe(409);
    expect((await response.json()).error.code).toBe('LEDGER_IDENTITY_MISMATCH');
    expect(response.request().headers()['x-ledger-uid']).toBe(a.ledger_uid);
    await expect(page.getByText('账本身份缺失或已变更', { exact: false })).toBeVisible();

    for (const path of ['/expenses', '/finance/journal/moves']) {
      const fresh = await page.request.get(api(path), { headers: scoped(b) });
      expect(fresh.status()).toBe(200);
      expect((await fresh.json()).items).toEqual([]);
    }
  });

  test('账本信息缺失：侧栏显示身份待核实，不出现默认身份', async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('currentAccountId', '99999999');
    });
    await page.goto('/dashboard');
    await expect(sideType(page)).toHaveText('身份待核实');
    await expect(sideType(page)).not.toContainText('一般纳税人');
    await expect(sideType(page)).not.toContainText('小规模纳税人');
  });
});
