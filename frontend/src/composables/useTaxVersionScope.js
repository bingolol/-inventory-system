import {onUnmounted} from 'vue'
import { createLedgerScope } from '../utils/ledgerScope'
import { getDeclarationVersions } from '../api/taxDeclaration'

export function taxVersionMoney(value){
  if(value===null||value===undefined||value===''||!Number.isFinite(Number(value)))return null
  return Math.round(Number(value)*100)
}
export function sameTaxMoney(a,b){return taxVersionMoney(a)===taxVersionMoney(b)}
export function taxFactText(value){return value===null||value===undefined||value===''?'待核':String(value)}
export function taxDay(value){return typeof value==='string'&&/^\d{4}-\d{2}-\d{2}/.test(value)?value.slice(0,10):null}

export function useTaxVersionScope(){
  const binding=createLedgerScope()
  const {account,auth,key}=binding
  let alive=true
  const capture=()=>{const snapshot=binding.capture();return {...snapshot,headers:snapshot.api}}
  const same=scope=>alive&&binding.same(scope)
  onUnmounted(()=>{alive=false})
  async function versions(kind,period,scope){
    if(!same(scope)||!scope.verified)throw new Error('账套身份尚未核实')
    const rows=await getDeclarationVersions(kind,period,scope.headers)
    if(!same(scope))throw new Error('原账套已经变化')
    if(!Array.isArray(rows)||rows.some(row=>!Number.isInteger(row.id)||row.period!==period||
      String(row.account_id)!==String(scope.headers._boundAccountId)||typeof row.is_current!=='boolean'))
      throw new Error('申报版本事实未核实')
    const active=rows.filter(row=>row.is_current===true)
    if(active.length>1||new Set(rows.map(row=>row.id)).size!==rows.length)throw new Error('申报活动版本存在冲突，待核')
    return {rows,current:active[0]||null}
  }
  return {account,auth,key,capture,same,versions}
}
