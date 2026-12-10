import { chromium } from '@playwright/test'
const browser = await chromium.launch({ headless: true })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

// 模拟「浏览器里还存着换装前的旧实例身份」
await page.goto('http://127.0.0.1:8000/login')
await page.evaluate(() => {
  localStorage.setItem('inventory_connection_identity', JSON.stringify({
    protocol_version: 1,
    instance_id: 'deadbeef'.repeat(8),   // 旧安装目录算出来的身份
    workspace_id: 'deadbeef'.repeat(8),
  }))
})
await page.reload({ waitUntil: 'networkidle' })
await page.waitForTimeout(2500)

const text = await page.locator('body').innerText()
console.log('=== 页面文字（前 300 字）===')
console.log(text.slice(0, 300).replace(/\n+/g, ' | '))
console.log('=== 判定 ===')
console.log('出现"实例不同"错误:', text.includes('实例不同') || text.includes('已确认的实例'))
console.log('出现"系统选项加载失败":', text.includes('系统选项加载失败'))
console.log('显示首启建号:', text.includes('首次使用，请创建管理员账号'))
console.log('显示登录框:', text.includes('登 录'))
await page.screenshot({ path: 'C:/Users/Administrator/02-开发项目 Projects/inventory-system-403-firstrun/.scratch/stale_identity.png' })
await browser.close()
