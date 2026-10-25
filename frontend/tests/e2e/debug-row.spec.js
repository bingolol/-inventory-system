// @ts-check
import { test, expect } from '@playwright/test';

const BASE = 'http://localhost:5173';

test('debug2: 商品下拉渲染时序与带价触发', async ({ page }) => {
  page.on('response', async (res) => {
    if (res.url().includes('/api/products')) {
      let desc;
      try {
        const j = await res.json();
        desc = Array.isArray(j) ? `array[${j.length}]` : `keys=${JSON.stringify(Object.keys(j))} firstItemKeys=${j.items && j.items[0] ? JSON.stringify(Object.keys(j.items[0])) : 'n/a'}`;
      } catch (e) {
        desc = 'non-json';
      }
      console.log('API /api/products status=', res.status(), desc);
    }
  });
  page.on('console', (m) => console.log('PAGE:', m.text()));

  await page.goto(`${BASE}/supply-chain`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新建采购/ }).first().click();
  const dlg = page.locator('.el-dialog:visible');
  await expect(dlg).toBeVisible();

  // 打开商品下拉并显式等待目标 option 出现（不靠 :visible 时序赌运气）
  await dlg.locator('.el-table .el-select').first().click();
  const target = page.locator('.el-select-dropdown__item').filter({ hasText: '变频器' }).first();
  await target.waitFor({ state: 'visible', timeout: 8000 });
  await target.click();

  // 等待单价 input-number 出现非零值（最多 3 秒），失败则抓现场
  const priceInput = dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1);
  try {
    await expect.poll(async () => priceInput.inputValue(), { timeout: 3000 })
      .not.toMatch(/^0(\.0+)?$/);
    console.log('PRICE FILLED:', await priceInput.inputValue());
  } catch {
    console.log('PRICE STILL ZERO after 3s. value=', await priceInput.inputValue());
    const selText = await dlg.locator('.el-table__row').first().locator('.el-select').first().innerText();
    console.log('SELECT TEXT:', JSON.stringify(selText));
  }
});
