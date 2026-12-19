import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1024, height: 768 }, colorScheme: 'dark', trace: 'off', screenshot: 'off', video: 'off' })

test('管理员在现有用户进入重置与停用确认，账号和后果分行可读，取消均零写', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '管理员确认窗口，只用合成用户')
  try {
    const username = 'visualreview-' + randomUUID().slice(0, 8)
    const add = await api.post('/api/auth/users', { data: { username, password: randomUUID() } })
    expect(add.ok()).toBeTruthy()
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/auth/users')) writes.push(req.method())
    })
    await page.goto('/admin')
    await page.getByRole('tab', { name: '用户管理', exact: true }).click()
    const row = page.getByRole('row').filter({ hasText: username })
    await expect(row).toBeVisible()
    await row.getByRole('button', { name: '重置密码', exact: true }).click()
    const reset = page.getByRole('dialog', { name: '重置密码', exact: true })
    const notes = reset.locator('.el-message-box__message p')
    await expect(notes).toHaveCSS('white-space', 'pre-line')
    expect((await notes.textContent()).split('\n')).toEqual([
      `账号：${username}`,
      '重置会让该用户现在的登录失效。',
      '临时密码只显示一次，下次登录必须改密。',
    ])
    await reset.getByRole('button', { name: '取消', exact: true }).click()
    await expect(reset).toBeHidden()
    await row.getByRole('button', { name: '停用', exact: true }).click()
    const pause = page.getByRole('dialog', { name: '停用账号', exact: true })
    const effect = pause.locator('.el-message-box__message p')
    await expect(effect).toContainText(username)
    await expect(effect).toContainText('当前登录会失效，也不能再次登录')
    await pause.getByRole('button', { name: '取消', exact: true }).click()
    await expect(pause).toBeHidden()
    await expect(row.getByText('启用', { exact: true })).toBeVisible()
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})

test.describe('隔离一次性结果，不保存密码截图或浏览器轨迹', () => {
  test('仅重置合成账号一次，核对名字、一次性说明和关闭动作', async ({ page }) => {
    const api = await createIsolatedApi(runtime, '一次性结果，仅合成账号')
    try {
      const username = 'onetime-review-' + randomUUID().slice(0, 8)
      const add = await api.post('/api/auth/users', { data: { username, password: randomUUID() } })
      expect(add.ok()).toBeTruthy()
      const writes = []
      page.on('request', req => {
        if (req.method() === 'POST' && /\/api\/auth\/users\/\d+\/reset-password$/.test(new URL(req.url()).pathname)) writes.push(req.method())
      })
      await page.goto('/admin')
      await page.getByRole('tab', { name: '用户管理', exact: true }).click()
      const row = page.getByRole('row').filter({ hasText: username })
      await row.getByRole('button', { name: '重置密码', exact: true }).click()
      const reset = page.getByRole('dialog', { name: '重置密码', exact: true })
      await expect(reset).toContainText(username)
      await reset.getByRole('button', { name: '重置', exact: true }).click()
      const temporary = page.getByRole('dialog', { name: '临时密码（只显示一次）', exact: true })
      await expect(temporary.locator('.temp-pwd-name')).toHaveText(username)
      await expect(temporary).toContainText('关闭后不能再次查看')
      await expect(temporary).toContainText('安全方式私下交给对应用户')
      expect(await temporary.locator('.temp-pwd-code').evaluate(el => el.textContent.trim().length > 0)).toBe(true)
      await expect(temporary.getByRole('button', { name: '复制密码', exact: true })).toBeVisible()
      await temporary.getByRole('button', { name: '我已记录' }).click()
      await expect(temporary).toBeHidden()
      expect(writes).toEqual(['POST'])
    } finally {
      await api.dispose()
    }
  })
})
