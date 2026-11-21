import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';
import {
  ensureBankReverseTargets,
  BANK_REVERSE_TARGET_DESCRIPTION,
  BANK_REVERSE_CANCEL_DESCRIPTION,
} from '../support/fund-seed.js';

// 银行流水冲红（#303）：界面冲红按钮 → 确认对话框（中文摘要「红冲 银行流水 #id」）
// → 镜像流水生成、原记录保留。断言按 ReverseBankTransaction 真实语义：
// 镜像行反向同额（inflow→outflow）、描述「冲销银行交易 #原id」、原行保留不删除、
// 账户余额按镜像流水真实重算（镜像过账后净额归零）。

const INTERNAL_TOKEN_PATTERN = /\b(inflow|outflow|reversal|bank_transaction|is_reversed)\b/i;

// 与前端 formatMoney 同参同源（utils/format.js，zh-CN 两位小数），金额文本断言用它生成
function money(n) {
  return n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

test.describe('银行流水冲红', () => {
  let account;
  let target;
  let cancelTarget;
  let balanceBefore;

  test.beforeAll(async () => {
    const seeded = await ensureBankReverseTargets();
    account = seeded.account;
    target = seeded.target;
    cancelTarget = seeded.cancelTarget;
    balanceBefore = seeded.balanceBefore;
  });

  async function openBankAccounts(page) {
    const firstTxLoad = waitForListResponse(page, '/api/bank-transactions');
    await page.goto('/bank-accounts');
    await firstTxLoad;
    // 页面顶部另有账本切换 el-select（文本为账本名），必须按选中账户名精确定位银行下拉；
    // 预置账户是隔离工作区的第一个银行账户，页面默认选中 accounts[0] 即它
    const selected = page.locator('.el-select').filter({ hasText: 'E2E红冲测试银行' }).first();
    if (await selected.count()) {
      await expect(selected).toBeVisible();
    } else {
      // 防御：若未来同账本出现多个银行账户且预置账户不在首位，经 placeholder 定位并切换
      const switched = waitForListResponse(page, '/api/bank-transactions', { bank_account_id: account.id });
      await page.locator('.el-select').filter({ hasText: '选择银行账户' }).first().click();
      await page.locator('.el-select-dropdown__item').filter({ hasText: 'E2E红冲测试银行' }).first().click();
      await switched;
    }
    await expect(page.locator('.bt:has-text("银行流水")').first()).toBeVisible();
  }

  function rowByDescription(page, description) {
    return page.locator('.tbl tr').filter({ hasText: description }).first();
  }

  // 冲红镜像行描述按原流水 id 精确匹配，避免 #1 子串误匹配 #10
  function mirrorRow(page, sourceId) {
    return page.locator('.tbl tr', {
      has: page.getByText(`冲销银行交易 #${sourceId}`, { exact: true }),
    }).first();
  }

  test('冲红按钮确认对话框带流水标识，确认后生成镜像流水且原记录保留', async ({ page }) => {
    await openBankAccounts(page);

    const originalRow = rowByDescription(page, BANK_REVERSE_TARGET_DESCRIPTION);
    await expect(originalRow).toBeVisible();
    await expect(originalRow).toContainText('收入');
    await expect(originalRow).toContainText('+100.00');

    await originalRow.locator('[data-testid="action-reverse"]').click();

    const popconfirm = page.locator('.el-popconfirm');
    await expect(popconfirm).toBeVisible();
    await expect(popconfirm).toContainText(`红冲 银行流水 #${target.id}`);

    const reverseCall = page.waitForResponse(response =>
      response.request().method() === 'POST'
      && new URL(response.url()).pathname === `/api/bank-transactions/${target.id}/reverse`
      && response.status() === 200);
    const reloaded = waitForListResponse(page, '/api/bank-transactions', { bank_account_id: account.id });
    await popconfirm.locator('button:has-text("确定")').click();
    await reverseCall;
    await expect(page.locator('.el-message:has-text("流水已冲红")')).toBeVisible();
    await reloaded;

    // 镜像流水：反向同额支出、描述带原流水 id、余额 = 冲红前账户余额 - 100（净额归零）
    const mirror = mirrorRow(page, target.id);
    await expect(mirror).toBeVisible();
    await expect(mirror).toContainText('支出');
    await expect(mirror).toContainText('-100.00');
    await expect(mirror).toContainText(money(balanceBefore - 100));

    // 原记录保留：不删除、显示不改写（仍是收入 +100.00）
    const originalAfter = rowByDescription(page, BANK_REVERSE_TARGET_DESCRIPTION);
    await expect(originalAfter).toBeVisible();
    await expect(originalAfter).toContainText('收入');
    await expect(originalAfter).toContainText('+100.00');
  });

  test('冲红确认框可取消：取消不产生镜像，界面无英文内部标识', async ({ page }) => {
    await openBankAccounts(page);

    const cancelRow = rowByDescription(page, BANK_REVERSE_CANCEL_DESCRIPTION);
    await expect(cancelRow).toBeVisible();
    const rowCountBefore = await page.locator('.tbl tr').count();

    await cancelRow.locator('[data-testid="action-reverse"]').click();

    const popconfirm = page.locator('.el-popconfirm');
    await expect(popconfirm).toBeVisible();
    await expect(popconfirm).toContainText(`红冲 银行流水 #${cancelTarget.id}`);
    await popconfirm.locator('button:has-text("取消")').click();
    await expect(popconfirm).not.toBeVisible();

    await expect(page.locator('.tbl tr')).toHaveCount(rowCountBefore);
    await expect(mirrorRow(page, cancelTarget.id)).toHaveCount(0);
    await expect(cancelRow).toBeVisible();
    await expect(cancelRow).toContainText('+100.00');

    // 票面验收：界面无英文内部标识（类型、来源类型、字段名都不得直出）
    const bodyText = await page.locator('body').innerText();
    expect(bodyText).not.toMatch(INTERNAL_TOKEN_PATTERN);
  });
});
