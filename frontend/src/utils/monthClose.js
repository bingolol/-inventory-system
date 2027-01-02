import { h } from 'vue'
import { ElMessageBox } from 'element-plus'
import financeApi from '../api/finance'
import { parseError } from './errorHandler'
import { formatMoney } from './format'
import { decodeFields, DecodeError } from '../composables/readResource'

const CONFIRM_REQUIRED = 'MONTH_END_CONFIRM_REQUIRED'

// 用户取消确认时返回这个哨兵，让调用方能区分「主动取消」与「月结成功」。
export const MONTH_CLOSE_CANCELLED = Symbol('month-close-cancelled')

// 后端没给数就如实说没给，不把缺失金额显示成 0（空不是 0）。
function money(value) {
  return typeof value === 'number' ? `¥${formatMoney(value)}` : '金额未提供'
}

function projectCostMessage(data) {
  const unclosed = data?.unclosed_projects
  if (!unclosed) return data?.user_message || '存在未结转项目成本，需要确认后才能继续月结。'
  const lines = [
    `${data.period || '该属期'} 存在未结转项目成本，请针对这一项确认后再继续月结。`,
    '',
  ]
  for (const item of unclosed.items || []) {
    lines.push(`· ${item.project_name}：${item.entry_count ?? '若干'} 笔归集成本 ${money(item.unclosed_amount)} 尚未结转`)
  }
  lines.push(
    `合计未结转：${money(unclosed.total_unclosed)}`,
    `4001 生产成本期末借方余额：${money(unclosed.production_cost_balance)}`,
    '',
    '利润影响：该成本保留在 4001 生产成本，当期利润未包含这笔成本；继续月结即接受该留存口径，月结不会自动结转项目成本。',
    '资格待核等硬阻断不会被本次确认绕过，后端仍会重新校验。',
  )
  return lines.join('\n')
}

/**
 * 月结执行结果提示：只有后端确认期间已关闭才说完成，
 * 执行成功但期间未关闭（或响应缺少状态）一律提示核对预检，不再出现"成功但未月结"。
 */
export function monthCloseResultMessage(period, data) {
  const state = data?.closed_state
  if (state?.closed === true&&state.period===period) {
    return { type: 'success', text: `${period} 月结完成（${state.label || '已月结'}）` }
  }
  const label = state?.label || '期间状态未返回'
  return {
    type: 'warning',
    text: `${period} 月结已执行，但期间未关闭（${label}），请核对预检后再操作`,
  }
}

// 只识别后端明确要求用户确认的项目成本阻断；其他阻断仍由原规则拒绝。
// 此判据只允许发送首次 require_confirm=true 请求，并不许可直接关闭期间。
export function needsProjectCloseConfirmation(preview){
  return preview?.can_close===false&&Array.isArray(preview.blockers)&&preview.blockers.length>0&&
    preview.blockers.every(blocker=>blocker.code===CONFIRM_REQUIRED)&&
    Array.isArray(preview.unclosed_projects?.items)&&preview.unclosed_projects.items.length>0
}

async function submitMonthClose(period,options,requireConfirm){
  // financeApi 默认参数也会明确把 true 写进 JSON；只保留一个真实调用站。
  const args=options||!requireConfirm?[{...options,requireConfirm}]:[]
  const result=await financeApi.monthClose(period,...args)
  return decodeCloseReceipt(result,period,options)
}

function decodeCloseReceipt(result,period,options){
  const data=decodeFields(result,{status:'string',period:'string',closed_state:'object',period_close:'object',
    depreciation_count:'number'},{label:'月结原次回执'})
  const closed=decodeFields(data.closed_state,{period:'string',closed:'boolean',label:'string'},{label:'月结期间状态'})
  const phase=decodeFields(data.period_close,{period:'string',status:'string'},{label:'月结结转回执'})
  const nullable=(key,valid)=>{
    if(!(key in result)||(result[key]!==null&&!valid(result[key])))throw new DecodeError('月结原次字段待核：'+key)
  }
  nullable('account_period_id',value=>Number.isInteger(value)&&value>0)
  nullable('curr_vat',Number.isFinite)
  nullable('target_income_tax',Number.isFinite)
  nullable('income_tax_unconfirmed',value=>typeof value==='boolean')
  nullable('income_tax_note',value=>typeof value==='string')
  if(data.status!=='ok'||data.period!==period||closed.period!==period||!closed.closed||phase.period!==period||
    !Number.isInteger(data.depreciation_count)||data.depreciation_count<0||
    (options?.force&&options.expectedPeriodId!==null&&result.account_period_id!==options.expectedPeriodId))
    throw new DecodeError('月结回执与实际所选期间或已批准的原期间不匹配；请重读预检，不要重复提交')
  return result
}

/**
 * 执行月结：第一次显式带 require_confirm=true，不吃后端默认值。
 * 后端因未结转项目成本返回 409 MONTH_END_CONFIRM_REQUIRED 时，展示金额与利润影响，
 * 用户针对该项确认后才用 require_confirm=false 重发一次；其它错误原样抛给调用方走 handleError。
 * 重发只改确认位，不传 force，资格闸等硬阻断由后端重新校验。
 */
export async function runMonthClose(period,options=null) {
  const current=()=>!options||options.isCurrent()
  if(!current())return MONTH_CLOSE_CANCELLED
  // 两个网络阶段只使用首次核对的 scope、原因、原期和原券集合。
  const requestOptions=options?{...options,...(options.scope?{scope:{...options.scope}}:{}),
    ...(Array.isArray(options.expectedCloseMoveIds)?{expectedCloseMoveIds:[...options.expectedCloseMoveIds]}:{})}:null
  let result
  try {
    result=await submitMonthClose(period,requestOptions,true)
  } catch (error) {
    if(!current())return MONTH_CLOSE_CANCELLED
    const info = parseError(error)
    if(info.status!==409||info.code!==CONFIRM_REQUIRED||info.action!=='user_confirm'||info.data?.require_confirm!==true||
      info.data.period!==period||!Array.isArray(info.data.unclosed_projects?.items)||!info.data.unclosed_projects.items.length||
      !info.data.unclosed_projects.items.every(item=>Number.isInteger(item?.project_id)&&item.project_id>0&&
        typeof item.project_name==='string'&&item.project_name.trim()&&Number.isInteger(item.entry_count)&&item.entry_count>0))
      throw error
    try {
      await ElMessageBox.confirm(
        h('div', { style: 'white-space: pre-line; line-height: 1.7' }, projectCostMessage(info.data)),
        '未结转项目成本确认',
        {
          confirmButtonText: '已核对，继续月结',
          cancelButtonText: '暂不月结',
          type: 'warning',
        },
      )
    } catch {
      return MONTH_CLOSE_CANCELLED
    }
    if(!current())return MONTH_CLOSE_CANCELLED
    result=await submitMonthClose(period,requestOptions,false)
  }
  return result
}
