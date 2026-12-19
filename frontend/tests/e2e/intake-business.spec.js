import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
const runtime = loadIsolatedRuntime()

test('保存已确认事实后重新打开仍存在，预演后才可明确执行入账', async ({ page }) => {
  await page.goto('/intake')
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '隔离测试公司', exact: true }).click()
  await page.locator('.intake-container input[type=file]').setInputFiles({
    name: '虚构房租收据.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-fictional-rent'),
  })
  const row = page.getByTestId('intake-table').locator('.el-table__body-wrapper .el-table__row').filter({ hasText: '虚构房租收据.pdf' }).first()
  await row.getByRole('button', { name: '业务确认' }).click()
  const drawer = page.getByRole('dialog', { name: '确认业务与入账' })
  await expect(drawer).toContainText('保存事实不会入账')
  await drawer.getByLabel('业务类型', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '费用支出', exact: true }).click()
  await drawer.getByLabel('用途', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '已经发生的费用', exact: true }).click()
  await drawer.getByLabel('实际交付或服务日期', { exact: true }).fill('2026-09-01')
  await drawer.getByLabel('交付或服务是否完成', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '已完成', exact: true }).click()
  await drawer.getByLabel('确认的含税金额', { exact: true }).fill('1300.00')
  await drawer.getByLabel('确认的税额', { exact: true }).fill('0.00')
  await drawer.getByLabel('是否取得发票', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '未取得发票', exact: true }).click()
  await drawer.getByLabel('费用类别', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '房租', exact: true }).click()
  await drawer.getByLabel('费用归属', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '管理费用', exact: true }).click()
  await drawer.getByLabel('收付款方式', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '个人垫付', exact: true }).click()
  await drawer.getByLabel('实际收付款日期', { exact: true }).fill('2026-09-01')
  await drawer.getByLabel('实际收付款金额', { exact: true }).fill('1300.00')
  await drawer.getByLabel('垫付人姓名', { exact: true }).fill('虚构垫付人')
  await drawer.getByRole('button', { name: '保存确认事实', exact: true }).click()
  await expect(drawer).toContainText('已保存事实，尚未入账')
  await expect(drawer.getByRole('button', { name: '确认执行入账', exact: true })).toBeDisabled()
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '隔离测试公司', exact: true }).click()
  await row.getByRole('button', { name: '业务确认' }).click()
  await expect(drawer.getByLabel('垫付人姓名', { exact: true })).toHaveValue('虚构垫付人')
  await drawer.getByRole('button', { name: '查看入账预演', exact: true }).click()
  await expect(drawer).toContainText('预演已就绪，尚未入账')
  await expect(drawer).toContainText('其他应付款')
  await drawer.getByRole('heading', { name: '入账预演', exact: true }).scrollIntoViewIfNeeded()
  await page.screenshot({ path: `${runtime.output_dir}/business-preview.png`, fullPage: true, animations: 'disabled' })
  await drawer.getByRole('button', { name: '确认执行入账', exact: true }).click()
  const confirmation = page.getByRole('dialog', { name: '执行当前预演' })
  const message = confirmation.locator('.el-message-box__message p')
  await expect(message).toHaveCSS('white-space', 'pre-line')
  expect((await message.textContent()).split('\n')).toEqual([
    '点「确认入账」，这张单会正式入账。',
    '请先核对：业务日期、库存变动、往来款、凭证金额。',
    '发现不符，点「返回核对」，不会入账。',
  ])
  await confirmation.getByRole('button', { name: '返回核对', exact: true }).click()
  await expect(drawer).toContainText('预演已就绪，尚未入账')
  await drawer.getByRole('button', { name: '确认执行入账', exact: true }).click()
  await confirmation.getByRole('button', { name: '确认入账', exact: true }).click()
  await expect(drawer).toContainText('已执行入账')
  await expect(drawer).toContainText('费用记录')
  await expect(drawer).toContainText('凭证编号')
  await expect(drawer.getByRole('button', { name: '确认执行入账', exact: true })).toBeDisabled()
})

test('费用归属下拉给出 4 个功能分类', async ({ page }) => {
  await page.goto('/intake')
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '隔离测试公司', exact: true }).click()
  await page.locator('.intake-container input[type=file]').setInputFiles({
    name: '虚构功能归属收据.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-fictional-functional'),
  })
  const row = page.getByTestId('intake-table').locator('.el-table__body-wrapper .el-table__row').filter({ hasText: '虚构功能归属收据.pdf' }).first()
  await row.getByRole('button', { name: '业务确认' }).click()
  const drawer = page.getByRole('dialog', { name: '确认业务与入账' })
  await expect(drawer).toContainText('保存事实不会入账')
  await drawer.getByLabel('业务类型', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '费用支出', exact: true }).click()
  await drawer.getByLabel('用途', { exact: true }).press('ArrowDown')
  await page.getByRole('option', { name: '已经发生的费用', exact: true }).click()

  // 选项来自 /api/enums；此前收件抽屉硬编码 3 项，缺「税金及附加」
  // 等待「用途」弹层退出，避免读取上一组分类。
  await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(0)
  await drawer.getByLabel('费用归属', { exact: true }).press('ArrowDown')
  await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(1)
  const options = page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
  await expect(options.first()).toBeVisible()
  expect((await options.allTextContents()).map(t => t.trim())).toEqual(
    ['销售费用', '管理费用', '财务费用', '税金及附加'])

  // 费用类别下拉的排除表同样来自 /api/enums（intake_excluded_expense_categories）
  // 两个 popper 会同时留在 DOM：先关掉上一个下拉，保证读到的只有当前这一个
  await drawer.getByText('保存事实不会入账').click()
  await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(0)
  await drawer.getByLabel('费用类别', { exact: true }).press('ArrowDown')
  await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(1)
  const categoryOptions = page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
  await expect(categoryOptions.first()).toBeVisible()
  const categoryTexts = (await categoryOptions.allTextContents()).map(t => t.trim())
  await expect(categoryTexts).toContain('房租')
  await expect(categoryTexts).toContain('其他')
  await expect(categoryTexts).not.toContain('工资')
  await expect(categoryTexts).not.toContain('税金及附加')
  await expect(categoryTexts).not.toContain('所得税')
})
