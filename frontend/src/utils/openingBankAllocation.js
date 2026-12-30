// 输入分户校验仅是表单辅助；真实余额、绑定资格与结果由后端权威读取。
export function moneyCents(value) {
  if (value === null || value === undefined || value === '') return null
  const text = String(value)
  if (!/^\d+(?:\.\d{1,2})?$/.test(text)) return null
  const [whole, fraction=''] = text.split('.')
  const cents = Number(whole) * 100 + Number(fraction.padEnd(2,'0'))
  return Number.isSafeInteger(cents) ? cents : null
}
export function decimalCents(cents) {
  if (!Number.isSafeInteger(cents) || cents < 0) return null
  return String(Math.floor(cents / 100)) + '.' + String(cents % 100).padStart(2,'0')
}
export function bankAllocationReview(total, rows, accounts, {readReady=false, allowPending=false, pendingConfirmed=false}={}) {
  const expected = moneyCents(total)
  const items = Array.isArray(rows) ? rows : []
  const cents = items.map(row => moneyCents(row.amount))
  const sum = cents.every(Number.isSafeInteger) ? cents.reduce((a,b)=>a+b,0) : null
  const allocated = Number.isSafeInteger(sum) ? sum : null
  const answer = {expected,allocated,valid:false,pending:false,payload:[],reason:''}
  if (expected === null) return {...answer,reason:'银行存款总额待明确'}
  if (!readReady) return {...answer,reason:'银行账户尚未核实，请重新读取'}
  if (expected === 0 && items.length === 0) return {...answer,valid:true}
  if (!accounts.length && items.length === 0 && expected > 0 && allowPending) {
    return {...answer,valid:pendingConfirmed,pending:true,reason:pendingConfirmed?'':'请明确确认此时仅保存总额，之后再分户'}
  }
  if (!accounts.length) return {...answer,reason:'请先建立实际银行账户'}
  const ids = items.map(row=>row.bank_account_id)
  const known = new Set(accounts.map(row=>row.id))
  if (ids.some(id=>!known.has(id)) || new Set(ids).size!==ids.length) return {...answer,reason:'请选择本账套实际银行账户，不可重复'}
  if (cents.some(c=>!Number.isSafeInteger(c)||c<=0)) return {...answer,reason:'填写每个银行账户的明确正金额'}
  if (allocated!==expected) return {...answer,reason:'分户金额合计必须精确等于银行存款总额'}
  return {...answer,valid:true,payload:items.map((row,i)=>({bank_account_id:row.bank_account_id,amount:decimalCents(cents[i])}))}
}
export function allocationStatusLabel(record) {
  return ({pending:'待分户',allocated:'已明确分户',not_applicable:'无期初银行余额'})[record?.bank_allocation_status] || '历史分户待核'
}
export function bindReasonLabel(code) {
  return ({PERIOD_CLOSED:'所属期已结账，不允许绑定',
    TRUTH_SOURCE_FIELD_MISSING:'原始分户依据缺失，先核对历史',
    OPENING_BALANCE_REBUILD_BLOCKED:'存在后续业务，不能改动原余额',
    DATA_INTEGRITY_ERROR:'当前银行来源或余额待核',
  })[code] || '后端尚未确认可以绑定，请核对原期初与后续业务'
}
