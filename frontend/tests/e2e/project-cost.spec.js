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

    const project = await postJson(api, '/api/projects', { name: projectName, status: 'active' }, '创建项目')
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
      withholding_tax_amount: '0.00',
      notes: 'e2e 归集',
    }, '垫付单归集到项目')
    // 同一项目再挂一笔走通用通道的归集行：它的凭证是本行新建的，界面上必须与「沿用」分开
    const own = await postJson(api, '/api/projects/cost-entries', {
      project_id: project.data.id,
      entry_type: 'labor',
      amount: '200.00',
      entry_date: '2026-06-06',
      channel: 'payable',
      withholding_tax_amount: '0.00',
      labor_engagement: '一次性劳务',
      labor_evidence_source: 'user_statement',
      labor_evidence_detail: 'e2e 一次性临时工搬运',
    }, '通用通道归集行')
    expect(own.entity_id).toBeGreaterThan(0)

    // #252：把已自过账的垫付单当通用 source_type 传进来，必须在实例上真被拒（不新过一遍 4001）
    const sneaky = await api.post('/api/projects/cost-entries', {
      data: {
        project_id: project.data.id,
        entry_type: 'outsource_services',
        amount: '5387.00',
        entry_date: '2026-06-05',
        channel: 'payable',
        withholding_tax_amount: '0.00',
        source_type: 'personal_advance',
        source_id: advance.entity_id,
      },
    })
    expect(sneaky.status()).toBe(422)
    const sneakyBody = await sneaky.json()
    expect(sneakyBody.error.code).toBe('PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY')
    expect(sneakyBody.error.message).toContain('personal_advance_id')

    await page.goto('/project-cost')
    const row = page.locator('.el-table__row', { hasText: projectName }).first()
    await expect(row).toBeVisible()
    await expect(row).toContainText('5,587.00')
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

    // #252 验收 5：逐行按自己的来源锚定，断言「沿用原凭证」与「本行新建凭证」不同形
    const reusedRow = drawer.locator('.el-table__row', {
      hasText: `个人垫付单 ${advance.data.advance_no}`,
    }).first()
    await expect(reusedRow).toContainText('沿用个人垫付单凭证')
    await expect(reusedRow).not.toContainText('本行新建凭证')
    const ownRow = drawer.locator('.el-table__row', { hasText: '本行新建凭证 #' }).first()
    await expect(ownRow).toContainText('本行新建凭证')
    await expect(ownRow).not.toContainText('沿用个人垫付单凭证')
    await expect(drawer).toContainText('写「沿用…凭证」的归集行不再重复过账')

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
    await expect(row).toContainText('5,587.00')
  })

  test('新建项目入口可用，重名被后端拒绝并给出中文提示', async ({ page }) => {
    const runtime = loadIsolatedRuntime()
    const api = await createIsolatedApi(runtime, '项目重名')
    const projectName = `重名项目-${Date.now().toString(36)}`
    await postJson(api, '/api/projects', { name: projectName, status: 'active' }, '预置项目')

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
