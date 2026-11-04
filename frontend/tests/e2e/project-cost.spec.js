import { expect, test } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
import { createIsolatedApi } from '../support/isolated-api.js'

// 界面只说中文：这些内部标识出现在页面上即判失败
const INTERNAL_IDS = [
  'outsource_services', 'issue_materials', 'personal_advance',
  'project_cost_entry', 'amount_l1', 'posted', 'reversed',
]

async function postJson(api, url, data, what) {
  const response = await api.post(url, { data })
  const body = await response.json().catch(() => ({}))
  expect(response.status(), `${what} 应成功：${JSON.stringify(body)}`).toBe(200)
  return body
}

test.describe('项目成本台账页', () => {
  test('垫付归集进台账、完工结转回落、红冲后回到未结转', async ({ page }) => {
    const runtime = loadIsolatedRuntime()
    const api = await createIsolatedApi(runtime, '项目成本台账')
    const projectName = `联通硬件安装-${Date.now().toString(36)}`

    const project = await postJson(api, '/api/projects', { name: projectName }, '创建项目')
    const advance = await postJson(api, '/api/personal-advances', {
      advancer_name: 'e2e 垫付人',
      amount: '5387.00',
      advance_date: '2026-06-05',
      debit_account_code: '4001',
      description: 'e2e 联通硬件由个人垫付',
    }, '创建垫付单')
    await postJson(api, '/api/projects/cost-entries', {
      project_id: project.data.id,
      entry_type: 'outsource_services',
      personal_advance_id: advance.entity_id,
      entry_date: '2026-06-05',
      notes: 'e2e 归集',
    }, '垫付单归集到项目')

    await page.goto('/project-cost')
    const row = page.locator('.el-table__row', { hasText: projectName }).first()
    await expect(row).toBeVisible()
    await expect(row).toContainText('5,387.00')
    await expect(row).toContainText('进行中')
    for (const internalId of INTERNAL_IDS) {
      await expect(row).not.toContainText(internalId)
    }

    // 成本台账：归集行要能一眼看到对应哪张垫付单
    await row.locator('[data-testid="action-ledger"]').click()
    const drawer = page.locator('.el-drawer')
    await expect(drawer).toContainText(`个人垫付单 ${advance.data.advance_no}`)
    await expect(drawer).toContainText('外包服务')
    await expect(drawer).toContainText('生产成本期末余额拆分')
    for (const internalId of INTERNAL_IDS) {
      await expect(drawer).not.toContainText(internalId)
    }

    // 整项目完工结转：未结转归零，批次出现在台账里
    await page.keyboard.press('Escape')
    await row.locator('[data-testid="action-transfer"]').click()
    await page.getByRole('button', { name: '确认结转' }).click()
    await expect(page.locator('.el-message--success')).toBeVisible()
    await expect(row).toContainText('0.00')

    await row.locator('[data-testid="action-ledger"]').click()
    await expect(drawer).toContainText('已结转')
    const reverse = drawer.locator('[data-testid="action-reverse"]')
    await expect(reverse).toBeVisible()

    // 红冲这次结转：归集行回到未结转，批次仍在（只标已红冲）
    await reverse.click()
    await page.locator('.el-popconfirm').getByRole('button', { name: /确定|确认/ }).click()
    await expect(drawer).toContainText('已红冲')
    await page.keyboard.press('Escape')
    await expect(row).toContainText('5,387.00')
  })

  test('新建项目入口可用，重名被后端拒绝并给出中文提示', async ({ page }) => {
    const runtime = loadIsolatedRuntime()
    const api = await createIsolatedApi(runtime, '项目重名')
    const projectName = `重名项目-${Date.now().toString(36)}`
    await postJson(api, '/api/projects', { name: projectName }, '预置项目')

    await page.goto('/project-cost')
    await page.getByRole('button', { name: /新建项目/ }).click()
    const dialog = page.locator('.el-dialog', { hasText: '新建项目' })
    await dialog.locator('input').first().fill(projectName)
    await dialog.getByRole('button', { name: '保存' }).click()

    await expect(page.locator('.el-message--error, .el-message--warning').first()).toBeVisible()
    const message = await page.locator('.el-message--error, .el-message--warning').first().textContent()
    expect(message).toContain('项目名称冲突')
  })
})
