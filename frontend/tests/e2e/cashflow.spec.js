import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';
import { ensureCashFlowTransaction } from '../support/fund-seed.js';

test.describe('现金流量表', () => {
  test.beforeAll(async () => {
    await ensureCashFlowTransaction();
  });

  const sectionCards = (page) => page.locator('.c');
  const transactionBox = (page) => page.locator('.box').filter({ hasText: '现金流水' }).first();
  const summaryBox = (page) => page.locator('.box').filter({ hasText: '净现金流量' }).first();

  function localToday() {
    const now = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  }

  function currentMonthStart() {
    const now = new Date();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-01`;
  }

  // 改日期后点查询：同时等汇总表与流水列表两个接口，避免页面停在半加载状态
  async function queryWithDates(page, params) {
    const statement = waitForListResponse(page, '/api/cash-flows/statement', params);
    const transactions = waitForListResponse(page, '/api/cash-flows/transactions', params);
    await page.locator('button:has-text("查询")').first().click();
    await Promise.all([statement, transactions]);
  }

  test.beforeEach(async ({ page }) => {
    const statement = waitForListResponse(page, '/api/cash-flows/statement');
    const transactions = waitForListResponse(page, '/api/cash-flows/transactions');
    await page.goto('/cash-flows');
    await Promise.all([statement, transactions]);
    await expect(page.locator('.bt:has-text("现金流量表")').first()).toBeVisible();
    // 三个活动分区由现金流量表接口数据渲染，出现即说明查询结果已落到页面
    await expect(sectionCards(page)).toHaveCount(3);
  });

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('页面标题正确显示', async ({ page }) => {
      await expect(page.locator('.bt:has-text("现金流量表")').first()).toBeVisible();
    });

    test('日期筛选区域正确展示', async ({ page }) => {
      await expect(page.locator('input[placeholder="开始日期"]').first()).toBeVisible();
      await expect(page.locator('input[placeholder="结束日期"]').first()).toBeVisible();
      await expect(page.locator('button:has-text("查询")').first()).toBeVisible();
      await expect(page.locator('button:has-text("新增流水")').first()).toBeVisible();
    });
  });

  // ========== 现金流量表展示 ==========
  test.describe('现金流量表展示', () => {
    test('经营活动区域正确展示', async ({ page }) => {
      const section = sectionCards(page).filter({ hasText: '经营' }).first();
      await expect(section).toBeVisible();
      await expect(section.locator('.cl')).toContainText('经营');
    });

    test('投资活动区域正确展示', async ({ page }) => {
      const section = sectionCards(page).filter({ hasText: '投资' }).first();
      await expect(section).toBeVisible();
      await expect(section.locator('.cl')).toContainText('投资');
    });

    test('筹资活动区域正确展示', async ({ page }) => {
      const section = sectionCards(page).filter({ hasText: '筹资' }).first();
      await expect(section).toBeVisible();
      await expect(section.locator('.cl')).toContainText('筹资');
    });

    test('汇总区域正确展示', async ({ page }) => {
      await expect(summaryBox(page).locator('text=净现金流量')).toBeVisible();
      await expect(summaryBox(page).locator('text=期初余额')).toBeVisible();
      await expect(summaryBox(page).locator('text=期末余额')).toBeVisible();
    });
  });

  // ========== 日期筛选功能 ==========
  test.describe('日期筛选功能', () => {
    test('修改开始日期后查询', async ({ page }) => {
      const today = localToday();
      const startDateInput = page.locator('input[placeholder="开始日期"]').first();
      await startDateInput.fill(today);
      await startDateInput.press('Enter');
      await expect(startDateInput).toHaveValue(today);

      await queryWithDates(page, { start_date: today });

      // 查询后页面仍正常显示
      await expect(transactionBox(page)).toBeVisible();
      await expect(sectionCards(page)).toHaveCount(3);
    });

    test('修改结束日期后查询', async ({ page }) => {
      const monthStart = currentMonthStart();
      const endDateInput = page.locator('input[placeholder="结束日期"]').first();
      await endDateInput.fill(monthStart);
      await endDateInput.press('Enter');
      await expect(endDateInput).toHaveValue(monthStart);

      await queryWithDates(page, { end_date: monthStart });

      await expect(transactionBox(page)).toBeVisible();
    });

    test('默认日期范围为当年', async ({ page }) => {
      const startDateInput = page.locator('input[placeholder="开始日期"]').first();
      const endDateInput = page.locator('input[placeholder="结束日期"]').first();

      const year = new Date().getFullYear();
      await expect(startDateInput).toHaveValue(`${year}-01-01`);
      // 结束日期为今天（本地日期）
      await expect(endDateInput).toHaveValue(localToday());
    });
  });

  // ========== 现金流水记录 ==========
  test.describe('现金流水记录', () => {
    test('流水记录表格正确展示', async ({ page }) => {
      await expect(transactionBox(page).locator('.tbl')).toBeVisible();
    });

    test('流水记录表头正确', async ({ page }) => {
      const table = transactionBox(page).locator('.tbl');
      await expect(table.locator('th:has-text("日期")')).toBeVisible();
      await expect(table.locator('th:has-text("类型")')).toBeVisible();
      await expect(table.locator('th:has-text("金额")')).toBeVisible();
      await expect(table.locator('th:has-text("描述")')).toBeVisible();
      await expect(table.locator('th:has-text("操作")')).toBeVisible();
    });

    test('流水记录操作列正确展示', async ({ page }) => {
      const table = transactionBox(page).locator('.tbl');
      const firstRow = table.locator('tr').nth(1);
      await expect(firstRow.locator('button:has-text("冲红")')).toBeVisible();
    });
  });

  // ========== 新增现金流水 ==========
  test.describe('新增现金流水', () => {
    test('打开新增现金流水对话框', async ({ page }) => {
      await page.locator('button:has-text("新增流水")').first().click();

      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('新增现金流水');
    });

    test('新增对话框包含必要字段', async ({ page }) => {
      await page.locator('button:has-text("新增流水")').first().click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await expect(page.locator('.el-dialog .ff:has-text("类型")')).toBeVisible();
      await expect(page.locator('.el-dialog .ff:has-text("金额")')).toBeVisible();
      await expect(page.locator('.el-dialog .ff:has-text("分类")')).toBeVisible();
      await expect(page.locator('.el-dialog .ff:has-text("日期")')).toBeVisible();
      await expect(page.locator('.el-dialog .ff:has-text("描述")')).toBeVisible();
    });

    test('取消新增不保存', async ({ page }) => {
      await page.locator('button:has-text("新增流水")').first().click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await page.locator('.el-dialog__footer button:has-text("取消")').click();
      await expect(page.locator('.el-dialog')).not.toBeVisible();
    });

    test('默认类型为流入', async ({ page }) => {
      await page.locator('button:has-text("新增流水")').first().click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      const typeSelect = page.locator('.el-dialog .ff').filter({ hasText: '类型' }).locator('.el-select').first();
      await expect(typeSelect).toContainText('流入');
    });

    test('默认分类为经营', async ({ page }) => {
      await page.locator('button:has-text("新增流水")').first().click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      const categoryItem = page.locator('.el-dialog .ff').filter({ hasText: '分类' });
      const categorySelect = categoryItem.locator('.el-select').first();
      await expect(categorySelect).toBeVisible();
      await expect(categorySelect).toContainText(/经营|operating/);
    });
  });

  // ========== 筛选合计 ==========
  test.describe('筛选合计', () => {
    test('金额正确展示格式', async ({ page }) => {
      const cards = sectionCards(page);
      await expect(cards).toHaveCount(3);

      for (let i = 0; i < 3; i++) {
        const values = cards.nth(i).locator('.cv-sm');
        // 每张卡片固定三行：流入、流出、净额
        await expect(values).toHaveCount(3);
        for (let j = 0; j < 3; j++) {
          const value = await values.nth(j).textContent();
          expect(value).toMatch(/[\d,.\-]/);
        }
      }
    });

    test('汇总金额格式正确', async ({ page }) => {
      await expect(summaryBox(page)).toBeVisible();

      // 只检查金额列（每行第二个 td）
      const amountCells = summaryBox(page).locator('.tbl tr td:nth-child(2)');
      // 汇总表固定三行：净现金流量、期初余额、期末余额
      await expect(amountCells).toHaveCount(3);
      for (let i = 0; i < 3; i++) {
        const text = await amountCells.nth(i).textContent();
        expect(text).toMatch(/[\d,.\-]/);
      }
    });
  });
});
