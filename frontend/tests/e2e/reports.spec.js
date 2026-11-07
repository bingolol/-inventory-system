import { test, expect } from '@playwright/test';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';

const runtime = loadIsolatedRuntime();

const localToday = () => {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
};

// 页面刚打开时金额位显示「取数中…」：数据还没回来。断言格式前必须等它落定，
// 否则会在加载中途读到一个占位文案，把「还没回来」误报成格式错误。
// 失败态（接口真的挂了）会停在「取数失败」，这里不放行，交给断言暴露。
const PENDING_TEXT = '取数中…';
const FAILED_TEXT = '取数失败';

async function waitForAmountsSettled(page, selector) {
  await expect
    .poll(async () => {
      const texts = await page.locator(selector).allTextContents();
      return texts.filter(t => t.trim() === PENDING_TEXT).length;
    }, { message: `等待 ${selector} 的取数完成（不应停在「${PENDING_TEXT}」）` })
    .toBe(0);
  // 真的取不到数时不得被格式断言糊过去：这里先把失败态挑出来，让人看到是哪一栏
  const failed = (await page.locator(selector).allTextContents())
    .map((t, index) => [index, t.trim()])
    .filter(([, text]) => text === FAILED_TEXT);
  expect(failed, `以下金额取数失败，不是格式问题：${JSON.stringify(failed)}`).toEqual([]);
}

test.describe('财务总览', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/financial-overview');
    await expect(page.locator('.fo-bt:has-text("核心指标")')).toBeVisible();
  });

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('财务总览页面正常加载', async ({ page }) => {
      await expect(page.locator('.fo')).toBeVisible();
      await expect(page.locator('.fo-bt:has-text("核心指标")')).toBeVisible();
    });

    test('四个核心指标卡片正确展示', async ({ page }) => {
      await expect(page.locator('.kpi-card:has-text("别人欠我")')).toBeVisible();
      await expect(page.locator('.kpi-card:has-text("我欠别人")')).toBeVisible();
      await expect(page.locator('.kpi-card:has-text("本月净利润")')).toBeVisible();
      await expect(page.locator('.kpi-card:has-text("库存资金")')).toBeVisible();
    });
  });

  // ========== 核心指标 ==========
  test.describe('核心指标', () => {
    test('指标金额为有效金额格式', async ({ page }) => {
      const cards = page.locator('.kpi-card');
      await waitForAmountsSettled(page, '.kpi-value');
      const count = await cards.count();
      expect(count).toBeGreaterThanOrEqual(4);
      for (let i = 0; i < Math.min(count, 4); i++) {
        const value = cards.nth(i).locator('.kpi-value').first();
        if (await value.isVisible().catch(() => false)) {
          const text = await value.textContent();
          expect(text).toMatch(/^-?[\d,.]+\.\d{2}$/);
        }
      }
    });
  });

  // ========== 财务健康度 ==========
  test.describe('财务健康度', () => {
    test('健康度指标区域可见', async ({ page }) => {
      await expect(page.locator('.fo-bt:has-text("财务健康度")')).toBeVisible();
      await expect(page.locator('.fo-metric').first()).toBeVisible();
    });

    test('包含关键健康度指标', async ({ page }) => {
      await expect(page.locator('.fo-ml:has-text("资产负债率")')).toBeVisible();
      await expect(page.locator('.fo-ml:has-text("流动比率")')).toBeVisible();
      await expect(page.locator('.fo-ml:has-text("权益比率")')).toBeVisible();
    });
  });

  // ========== 资产负债摘要 ==========
  test.describe('资产负债摘要', () => {
    test('资产负债摘要区域可见', async ({ page }) => {
      await expect(page.locator('.fo-bt:has-text("资产负债摘要")')).toBeVisible();
    });

    test('资产、负债、权益三列展示', async ({ page }) => {
      await expect(page.locator('.fo-th:has-text("资产")')).toBeVisible();
      await expect(page.locator('.fo-th:has-text("负债")')).toBeVisible();
      await expect(page.locator('.fo-th:has-text("权益")')).toBeVisible();
    });

    test('摘要金额格式正确', async ({ page }) => {
      await waitForAmountsSettled(page, '.fo-tv');
      const values = page.locator('.fo-tv');
      const count = await values.count();
      expect(count).toBeGreaterThan(0);
      for (let i = 0; i < count; i++) {
        const text = await values.nth(i).textContent();
        expect(text).toMatch(/^-?[\d,.]+\.\d{2}$/);
      }
    });
  });

  // ========== 税务与利润 ==========
  test.describe('税务与利润', () => {
    test('税务与利润区域可见', async ({ page }) => {
      await expect(page.locator('.fo-bt:has-text("税务与利润")')).toBeVisible();
    });

    test('包含增值税、企业所得税、利润速览、现金流量卡片', async ({ page }) => {
      await expect(page.locator('.fo-qh:has-text("增值税")')).toBeVisible();
      await expect(page.locator('.fo-qh:has-text("企业所得税")')).toBeVisible();
      await expect(page.locator('.fo-qh:has-text("利润速览")')).toBeVisible();
      await expect(page.locator('.fo-qh:has-text("现金流量")')).toBeVisible();
    });
  });

  // ========== 近期费用 ==========
  test.describe('近期费用', () => {
    test('近期费用区域可见', async ({ page }) => {
      await expect(page.locator('.fo-bt:has-text("近期费用")')).toBeVisible();
    });

    test('无费用时近期费用显示空状态', async ({ page }) => {
      // 用固定空结果覆盖费用接口，避免受隔离工作区既有费用（其他模块预置）影响
      await page.route('**/api/expenses**', route => {
        if (route.request().method() !== 'GET') return route.fallback();
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ items: [], total: 0 }),
        });
      });

      await page.reload();

      const empty = page.locator('[data-testid="recent-expenses-empty"]');
      await expect(empty).toBeVisible();
      await expect(empty).toContainText('暂无费用记录');
      await expect(page.locator('.fo-tbl')).toHaveCount(0);
    });

    test('有费用时近期费用表格展示有效金额', async ({ page }) => {
      const token = await page.evaluate(() => localStorage.getItem('auth_access_token'));
      const created = await page.request.post(`${runtime.backend_url}/api/expenses`, {
        headers: {
          'X-Instance-ID': runtime.identity.instance_id,
          'X-Account-ID': String(runtime.account_id),
          'X-Operator': 'user',
          Authorization: `Bearer ${token}`,
        },
        data: {
          category: '房租',
          functional_category: '管理费用',
          amount: '321.00',
          expense_date: localToday(),
          payment_method: 'company',
          payment_status: 'unpaid',
          description: 'E2E近期费用样例',
        },
      });
      expect(created.ok(), await created.text()).toBe(true);

      await page.reload();
      // 近期费用只取最近 5 条，全量套件里可能不是刚建的那条；断言表格有数据行且金额列格式有效。
      const table = page.locator('.fo-tbl');
      await expect(table).toBeVisible();
      await expect(page.locator('[data-testid="recent-expenses-empty"]')).toHaveCount(0);
      const dataRows = table.locator('tr').filter({ has: page.locator('td') });
      expect(await dataRows.count()).toBeGreaterThan(0);
      const firstRow = dataRows.first();
      await expect(firstRow.locator('td')).toHaveCount(4);
      await expect(firstRow.locator('td').nth(2)).toHaveText(/^-\d[\d,]*\.\d{2}$/);
      await expect(firstRow.locator('td').nth(0)).toHaveText(/^\d{4}-\d{2}-\d{2}$/);
    });
  });
});
