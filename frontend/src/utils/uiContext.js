/**
 * 界面上下文上报：把「用户此刻在看什么」写给后端，AI 通过 MCP 读它。
 *
 * 为什么要有：用户说「这个月的报表」时，AI 需要知道「这个月」是哪个月，
 * 否则每轮都要反问一次。上报的只是默认值，不参与任何账务计算；
 * 写失败也不该影响用户操作，所以全程静默。
 */
import api from '../api'
import { useAccountStore } from '../stores/account'

let lastSent = ''
let pending = null
let timer = null

/**
 * 上报当前界面状态（路由 + 页面标题 + 期间 + 账本）。
 * 同一份状态重复上报会被跳过；短时间内的连续变化合并成一次请求。
 */
export function reportUiContext({ route, title, period } = {}) {
  const account = useAccountStore()
  const payload = {
    account_id: account.currentAccountId ? Number(account.currentAccountId) : null,
    route: route || '',
    page_title: title || '',
    period: period || ''
  }
  const key = JSON.stringify(payload)
  if (key === lastSent) return
  pending = payload

  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    timer = null
    const body = pending
    if (!body) return
    lastSent = JSON.stringify(body)
    // 静默：界面状态上报失败不影响用户操作，也不弹错误提示
    api.post('/ui-context', body).catch(() => {})
  }, 300)
}

/** 期间变化时单独上报（页面不变、只有月份变了）。 */
export function reportPeriod(period) {
  const current = lastSent ? JSON.parse(lastSent) : {}
  reportUiContext({
    route: current.route || '',
    title: current.page_title || '',
    period: period || ''
  })
}
