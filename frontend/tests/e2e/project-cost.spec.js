import { expect, test } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
import { createIsolatedApi } from '../support/isolated-api.js'

// 界面只说中文：这些内部标识出现在页面上即判失败
const INTERNAL_IDS = [
  'outsource_services', 'issue_materials', 'personal_advance', 'hardware_no_invoice',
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
    const batch = drawer.getByRole('row').filter({ has: page.getByTestId('action-reverse') })
    await batch.locator('.el-table__expand-icon').click()
    const breakdown = drawer.getByTestId('project-transfer-detail')
    await expect(breakdown).toContainText('已包含的归集明细，仅供查看')
    await expect(breakdown.locator('tbody tr')).toHaveCount(2)
    await expect(breakdown.getByRole('cell', { name: '5,387.00', exact: true })).toBeVisible()
    await expect(breakdown.getByRole('cell', { name: '200.00', exact: true })).toBeVisible()
    const reverse = drawer.locator('[data-testid="action-reverse"]')
    await expect(reverse).toBeVisible()

    // 红冲这次结转：归集行回到未结转，批次仍在（只标已红冲）
    await reverse.click()
    await page.locator('.el-popconfirm').getByRole('button', { name: /确定|确认/ }).click()
    await expect(drawer).toContainText('已红冲')
    await page.keyboard.press('Escape')
    await expect(row).toContainText('5,587.00')
  })

  test('无票硬件：从界面关联已有垫付、单独结转，银行与垫付都不再动一遍', async ({ page }) => {
    const runtime = loadIsolatedRuntime()
    const api = await createIsolatedApi(runtime, '无票硬件关联')
    const projectName = `联通硬件暂估-${Date.now().toString(36)}`

    const project = await postJson(api, '/api/projects', { name: projectName, status: 'active' }, '创建项目')
    const advance = await postJson(api, '/api/personal-advances', {
      advancer_name: 'e2e 垫付人',
      amount: '5387.00',
      advance_date: '2026-06-30',
      debit_account_code: '4001',
      description: 'e2e 联通项目硬件，暂称交换机一批',
    }, '创建硬件垫付单')

    // 关联前先记下这笔垫付在列表里的位置：关联不得新增第二笔垫付
    const advancesBefore = await api.get('/api/personal-advances', {
      params: { advancer_name: 'e2e 垫付人' } })
    const countBefore = (await advancesBefore.json()).total

    await page.goto('/project-cost')
    const row = page.locator('.el-table__row', { hasText: projectName }).first()
    await expect(row).toBeVisible()

    // 入口就在项目行上，点开只能选垫付单，不能填金额
    await row.locator('[data-testid="action-hardware"]').click()
    const dialog = page.locator('.el-dialog', { hasText: '关联已有硬件垫付' })
    await expect(dialog).toContainText('无票、明细待核的历史硬件成本')
    await expect(dialog).toContainText('不借用「外包服务」或「人工」类别')
    await dialog.locator('.el-select').click()
    await page.locator('.el-select-dropdown__item', {
      hasText: advance.data.advance_no,
    }).first().click()
    await expect(dialog).toContainText('5,387.00')
    await expect(dialog).toContainText('沿用该垫付单凭证')
    // 默认说明已写明暂称口径与待核，不替用户断言台数
    await expect(dialog.locator('textarea')).toHaveValue(/暂称/)
    await expect(dialog.locator('textarea')).toHaveValue(/待核/)

    await dialog.getByRole('button', { name: '建立关联' }).click()
    await expect(page.locator('.el-message--success')).toBeVisible()
    await expect(row).toContainText('5,387.00')

    // 台账：无票硬件行带待核标记，来源是那张垫付单，凭证是沿用的
    await row.locator('[data-testid="action-ledger"]').click()
    const drawer = page.locator('.el-drawer')
    await expect(drawer).toContainText('无票硬件（明细待核）')
    await expect(drawer).toContainText('明细及票据待核')
    await expect(drawer).toContainText(`个人垫付单 ${advance.data.advance_no}`)
    await expect(drawer).toContainText('沿用个人垫付单凭证')
    await expect(drawer).toContainText('「一批」只是金额汇总，不代表已核实台数')
    for (const internalId of INTERNAL_IDS) {
      await expect(drawer).not.toContainText(internalId)
    }

    // 单独结转这一行：只结它，归集行回到已结转
    await drawer.locator('[data-testid="action-transferOne"]').first().click()
    await expect(page.locator('.el-message--success')).toBeVisible()
    await expect(drawer).toContainText('已结转')

    // 重复关联被后端拒绝：同一张垫付单不能再挂一次
    const again = await api.post('/api/projects/cost-entries', {
      data: {
        project_id: project.data.id,
        entry_type: 'hardware_no_invoice',
        personal_advance_id: advance.entity_id,
        entry_date: '2026-06-30',
        withholding_tax_amount: '0.00',
        notes: 'e2e 重复关联',
      },
    })
    expect(again.status()).toBe(409)
    expect((await again.json()).error.code).toBe('PROJECT_COST_SOURCE_COLLECTED')

    // 个人垫付仍只有这一笔：垫付单总数与关联前一致（前一个用例也会建同人同额的垫付）
    const advancesAfter = await api.get('/api/personal-advances', {
      params: { advancer_name: 'e2e 垫付人' } })
    const countAfter = (await advancesAfter.json()).total
    expect(countAfter, '关联不得新增垫付单').toBe(countBefore)
    const mine = (await advancesAfter.json()).items.find(item => item.advance_no === advance.data.advance_no)
    expect(mine, '原垫付单应仍在').toBeTruthy()
    expect(Number(mine.amount), '垫付金额不得被改写').toBe(5387)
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
