import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'

const runtime = loadIsolatedRuntime()
const proof = (page, name) => page.screenshot({
  path: path.join(runtime.output_dir, name + '.png'),
  animations: 'disabled',
  style: '.user-dropdown-trigger { visibility: hidden !important; }',
})
test.use({ viewport: { width: 1440, height: 900 } })

test('月结与办税六个页签分开，税务核对与月结未确认不会执行', async ({ page }) => {
  await page.goto('/period-end-tax')
  await expect(page.getByTestId('tax-stages-next')).toContainText('不是同一个动作')
  const stages = ['办税引导', '税务报表', '附加税申报', '缴款差异', '历史税务证据', '期末处理']
  for (const name of stages) {
    const tab = page.getByRole('tab', { name, exact: true })
    await tab.click()
    await expect(tab).toHaveAttribute('aria-selected', 'true')
  }
  const closingWrites = []
  page.on('request', req => {
    if (req.method() === 'POST' && new URL(req.url()).pathname.endsWith('/finance/month-close')) closingWrites.push(req.method())
  })
  const coverage = page.locator('.mcp-gaps')
  await coverage.getByRole('button', { name: /^本次未覆盖的核对范围/ }).click()
  await expect(coverage.getByText(/不能把未覆盖当成已核清/)).toBeVisible()
  await expect(coverage.getByText(/历史申报差异只作提示/)).toBeVisible()
  await expect(coverage.getByText(/无票费用与暂估日期/)).toBeVisible()
  expect(closingWrites).toEqual([])
  await page.getByRole('button', { name: '执行月结', exact: true }).click()
  const close = page.getByRole('dialog', { name: '月结确认', exact: true })
  const closeCopy = close.locator('.el-message-box__message p')
  await expect(closeCopy).toHaveCSS('white-space', 'pre-line')
  expect((await closeCopy.textContent()).split('\n')).toContain('月结后，该期间凭证会锁定。要更正，请走冲红重结。')
  await close.getByRole('button', { name: '取消', exact: true }).click()
  await expect(close).toBeHidden()
  expect(closingWrites).toEqual([])

  await page.getByRole('tab', { name: '税务报表', exact: true }).click()
  await expect(page.locator('.vat-period')).toContainText('已查询：')
  await page.getByRole('tab', { name: '企业所得税', exact: true }).click()
  await expect(page.locator('.it-period')).toContainText('已查询')
  await page.getByRole('button', { name: '税务核对', exact: true }).click()
  const check = page.getByRole('dialog', { name: '税务核对', exact: true })
  await expect(check.getByTestId('tax-check-next')).toContainText('不是外部凭据')
  await proof(page, 'desktop-tax-check')
})

test('历史税务证据只留来源，失败的差异查询可重试且不冒充全对', async ({ page }) => {
  await page.goto('/period-end-tax?tab=evidence')
  await page.getByRole('button', { name: '添加证据', exact: true }).click()
  await expect(page.getByTestId('historical-evidence-next')).toContainText('分别保留')
  await expect(page.getByRole('button', { name: '保存证据', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '取消', exact: true }).click()
  await page.route('**/api/tax/payment-differences', route => route.fulfill({ status: 503 }))
  await page.getByRole('tab', { name: '缴款差异', exact: true }).click()
  const difference = page.getByRole('tabpanel', { name: '缴款差异', exact: true })
  await expect(difference.getByRole('alert')).toContainText('不能判断是否匹配')
  await page.unroute('**/api/tax/payment-differences')
  await difference.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(difference.getByText('查询未发现申报或缴款记录。', { exact: true })).toBeVisible()
})

test('缴款本地登记说明不是再付一次，读失败不会变成零笔', async ({ page }) => {
  await page.route('**/api/tax/payment-registrations', route => route.fulfill({ status: 503 }))
  await page.goto('/tax-payment-register')
  await expect(page.getByRole('alert').filter({ hasText: '缴款登记没读到' })).toBeVisible()
  await page.unroute('**/api/tax/payment-registrations')
  await page.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(page.getByText('当前查询没有缴款登记。', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '登记缴款', exact: true }).click()
  const register = page.getByRole('dialog', { name: '登记缴款', exact: true })
  await expect(register.getByTestId('tax-register-next')).toContainText('不再次付款')
  await expect(register.getByText('税款所属期', { exact: true })).toBeVisible()
  await proof(page, 'desktop-tax-register')
})

test('学财会目录能用键盘跳到主题，并展开已有答案', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto('/accounting-guide')
  await expect(page.getByText('先选期间，再选要理解的问题', { exact: true })).toBeVisible()
  const topic = page.getByRole('link', { name: /两笔示例/ })
  await topic.focus()
  await page.keyboard.press('Enter')
  await expect(topic).toHaveAttribute('aria-current', 'location')
  await page.getByText('看答案', { exact: true }).click()
  await expect(page.getByText(/本次收款只是把/).first()).toBeVisible()
})

test('个人账本用真实独立入口，提示不混入公司垫付', async ({ page }) => {
  await page.addInitScript(([account, instance]) => {
    localStorage.setItem('currentAccountId', String(account))
    localStorage.setItem('currentAccountInstanceId', instance)
  }, [runtime.personal_account_id, runtime.identity.instance_id])
  await page.goto('/personal')
  await expect(page.getByText('先核对当前个人账本，再记或查', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '记一笔', exact: true }).click()
  const entry = page.getByRole('dialog', { name: '记一笔', exact: true })
  await expect(entry.getByTestId('personal-entry-next')).toContainText('本个人账本')
  await expect(entry.getByRole('button', { name: '保存', exact: true })).toBeVisible()
  await proof(page, 'desktop-personal-ledger-entry')
})

test('管理维护六个子页签可见各自任务，确认前只打开设置和新建用户窗口', async ({ page }) => {
  await page.goto('/admin')
  const admin = page.getByTestId('admin-page')
  const names = ['账本设置', '规则库', '操作日志', '数据备份', '用户管理', '连接诊断']
  for (const name of names) {
    const tab = admin.getByRole('tab', { name, exact: true })
    await tab.click()
    await expect(tab).toHaveAttribute('aria-selected', 'true')
  }
  await expect(admin.getByText('核对连接到的实例', { exact: true })).toBeVisible()
  await admin.getByRole('tab', { name: '账本设置', exact: true }).click()
  await admin.getByRole('button', { name: '打开账本设置', exact: true }).click()
  const settings = page.getByRole('dialog', { name: '账本设置', exact: true })
  await expect(settings).toBeVisible()
  await settings.locator('.el-dialog__headerbtn').click()
  await admin.getByRole('tab', { name: '用户管理', exact: true }).click()
  await admin.getByRole('button', { name: /新建用户/ }).click()
  const add = page.getByRole('dialog', { name: '新建用户', exact: true })
  await expect(add.getByText('先核对用户名与角色')).toBeVisible()
  await add.getByRole('button', { name: '取消', exact: true }).click()
})

test('已初始化系统只能登录，原喜鹊落在真实未登录页', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: { cookies: [], origins: [] }, colorScheme: 'dark' })
  try {
    const page = await context.newPage()
    await page.goto(runtime.frontend_url + '/login')
    await expect(page.getByTestId('login-existing-next')).toContainText('登录已有系统')
    await expect(page.getByPlaceholder('用户名')).toBeVisible()
    await expect(page.getByRole('navigation', { name: '主导航' })).toHaveCount(0)
    await expect(page.getByRole('button', { name: '初始化系统', exact: true })).toHaveCount(0)
    await expect(page.locator('.login-magpie')).toHaveAttribute('src', '/inventory-magpie.png')
    await expect.poll(() => page.locator('.login-magpie').evaluate(el => el.naturalWidth)).toBe(627)
    await proof(page, 'desktop-login-magpie')
  } finally {
    await context.close()
  }
})

test('增值税与附加税只登记本账本回执，打开每个真实入口再取消不申报不付款', async ({ page }) => {
  const writes = []
  page.on('request', req => {
    const path = new URL(req.url()).pathname
    if (req.method() !== 'GET' && /^\/api\/(tax|finance|payments)/.test(path)) writes.push(path)
  })
  await page.setViewportSize({ width: 1024, height: 768 })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/period-end-tax')
  await page.getByRole('tab', { name: '附加税申报', exact: true }).click()
  const panel = page.getByRole('tabpanel', { name: '附加税申报', exact: true })
  const basis = panel.getByRole('row').filter({ has: page.getByRole('button', { name: '申报增值税', exact: true }) }).first()
  await basis.getByRole('button', { name: '申报增值税', exact: true }).click()
  const vat = page.getByRole('dialog', { name: '登记增值税申报记录', exact: true })
  await expect(vat.getByText('实际申报', { exact: true })).toBeVisible()
  await expect(vat.getByText(/不代替外部平台操作/)).toBeVisible()
  await expect(vat.getByRole('button', { name: '保存申报记录', exact: true })).toBeInViewport()
  await vat.getByRole('button', { name: '取消', exact: true }).click()
  await expect(vat).toBeHidden()
  await basis.getByRole('button', { name: '录入附加税', exact: true }).click()
  const surcharge = page.getByRole('dialog', { name: '录入附加税', exact: true })
  await expect(surcharge.getByText(/不向税务平台提交，也不会付款/)).toBeVisible()
  await expect(surcharge.getByText('城建税', { exact: true })).toBeVisible()
  await expect(surcharge.getByRole('button', { name: '保存附加税记录', exact: true })).toBeInViewport()
  await surcharge.getByRole('button', { name: '取消', exact: true }).click()
  await expect(surcharge).toBeHidden()
  expect(writes).toEqual([])
})
