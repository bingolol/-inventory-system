import { test, expect } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { today } from '../../src/utils/date'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1024, height: 768 }, colorScheme: 'dark' })

test('供应商和客户删除预览核对各自对象，取消后联系人未删除', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '往来资料确认只用实际合成对象')
  const writes = []
  try {
    page.on('request', req => {
      if (req.method() === 'DELETE' && /^\/api\/(customers|suppliers)\//.test(new URL(req.url()).pathname)) writes.push(req.method())
    })
    await page.goto('/partners')
    for (const [tab, endpoint, name] of [
      ['供应商', 'suppliers', '合成供销店（售后联系资料）'],
      ['客户', 'customers', '合成客户（分公司巡检部门）'],
    ]) {
      const item = await api.post('/api/' + endpoint, { data: { name, confirm_duplicate_name: false } })
      expect(item.ok(), await item.text()).toBeTruthy()
      const id = (await item.json()).data.id
      await page.getByRole('tab', { name: tab, exact: true }).click()
      const flow = page.getByRole('tabpanel', { name: tab, exact: true })
      await flow.getByPlaceholder(`搜索${tab}名称`).fill(name)
      await flow.getByTestId('filter-search').click()
      const row = flow.getByRole('row').filter({ hasText: name })
      await expect(row).toBeVisible()
      await row.getByRole('button', { name: '删除', exact: true }).click()
      const warning = page.locator('.decision-review-popper:visible')
      await expect(warning).toContainText(`${tab}：${name}`)
      await expect(warning.locator('.el-popconfirm__main')).toHaveCSS('white-space', 'pre-line')
      await warning.getByRole('button', { name: '保留资料', exact: true }).click()
      await expect(warning).toBeHidden()
      const after = await api.get('/api/' + endpoint, { params: { page_size: 50, search: name } })
      expect(after.ok()).toBeTruthy()
      expect((await after.json()).items).toEqual(expect.arrayContaining([expect.objectContaining({ id, name })]))
    }
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})

test('个人流水删除提示逐行显示原日期和方向金额，取消保留此条流水', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '个人流水确认仅用合成账本')
  const headers = { 'X-Account-ID': String(runtime.personal_account_id) }
  const name = '合成个人流水保留验证'
  try {
    const seeded = await api.post('/api/personal', { headers, data: {
      type: 'expense', amount: '23.45', date: today(), category: '餐饮', description: name,
    } })
    expect(seeded.ok(), await seeded.text()).toBeTruthy()
    await page.addInitScript(([id, instance]) => {
      localStorage.setItem('currentAccountId', String(id))
      localStorage.setItem('currentAccountInstanceId', instance)
    }, [runtime.personal_account_id, runtime.identity.instance_id])
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/personal/')) writes.push(req.method())
    })
    await page.goto('/personal')
    const row = page.getByRole('row').filter({ hasText: name })
    await row.getByRole('button', { name: '删除', exact: true }).click()
    const warning = page.locator('.decision-review-popper:visible')
    await expect(warning).toContainText('流水日期：' + today())
    await expect(warning).toContainText('支出：¥23.45')
    await warning.getByRole('button', { name: '保留流水', exact: true }).click()
    await expect(warning).toBeHidden()
    const after = await api.get('/api/personal', { headers })
    expect(after.ok()).toBeTruthy()
    expect((await after.json()).items.some(item => item.description === name && Number(item.amount) === 23.45)).toBe(true)
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})

test('办税引导问题可用键盘展开，来源链接只是提示，不在站内执行申报', async ({ page }) => {
  await page.goto('/period-end-tax?tab=guide')
  const guide = page.getByRole('tabpanel', { name: '办税引导', exact: true })
  const faq = guide.locator('#guide-questions details').first()
  const title = faq.locator('summary')
  await expect(title).toBeVisible()
  await title.focus()
  await page.keyboard.press('Enter')
  await expect(faq).toHaveAttribute('open', '')
  await expect(faq.locator('p')).toBeVisible()
  const externalNotes = guide.locator('#guide-evidence')
  await expect(externalNotes).toContainText('本页不登记“已申报”状态')
  await expect(guide.locator('#guide-sources a').first()).toBeVisible()
})
