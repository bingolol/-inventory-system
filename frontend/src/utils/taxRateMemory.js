/**
 * 税率记忆（A4）：按"账本+往来方"记住上次使用的税率。
 *
 * 部署形态为本地单机（CONTEXT.md DS-1），localStorage 即可，无后端依赖。
 * 仅作预填建议，用户始终可覆盖；不作为任何计算输入。
 */

const keyFor = (accountId) => `taxRateMemory:${accountId}`

function readStore(accountId) {
  try {
    const raw = localStorage.getItem(keyFor(accountId))
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function writeStore(accountId, store) {
  try {
    localStorage.setItem(keyFor(accountId), JSON.stringify(store))
  } catch {
    // 存储不可用时静默降级：记忆只是便利功能
  }
}

function isValidRate(rate) {
  return Number.isFinite(rate) && rate >= 0 && rate <= 1
}

export function getTaxRate(accountId, partnerName) {
  if (!accountId || !partnerName) return null
  const rate = Number(readStore(accountId)[partnerName])
  return isValidRate(rate) ? rate : null
}

export function setTaxRate(accountId, partnerName, rate) {
  if (!accountId || !partnerName) return
  const value = Number(rate)
  if (!isValidRate(value)) return
  const store = readStore(accountId)
  store[partnerName] = value
  writeStore(accountId, store)
}
