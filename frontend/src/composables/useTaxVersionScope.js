import {onUnmounted} from 'vue'
import { createLedgerScope } from '../utils/ledgerScope'
import { getDeclarationVersions, fromDeclarationVersionRow } from '../api/taxDeclaration'
import { useEnumsStore } from '../stores/enums'
import { decodeEnumDomain } from './readResource'

export function taxVersionMoney(value){
  if(value===null||value===undefined||value===''||!Number.isFinite(Number(value)))return null
  return Math.round(Number(value)*100)
}
export function sameTaxMoney(a,b){return taxVersionMoney(a)===taxVersionMoney(b)}
export function taxFactText(value){return value===null||value===undefined||value===''?'待核':String(value)}
export function taxDay(value){return typeof value==='string'&&/^\d{4}-\d{2}-\d{2}/.test(value)?value.slice(0,10):null}

// The three declaration routes return {ok:true,data:{id,...}}. A successful
// HTTP response alone is not the proof of a saved declaration. Match only an
// explicitly successful, exact numeric receipt to a fresh authoritative row.
export function findSavedDeclarationVersion(rows,response){
  const id=response?.data?.id
  if(response?.ok!==true||!Number.isSafeInteger(id)||id<=0||!Array.isArray(rows))return null
  const matches=rows.filter(row=>row?.id===id)
  return matches.length===1?matches[0]:null
}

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
    // Membership, period, exact identity and unique active version are checked
    // before applying the API's display-name mapping to the same source rows.
    const presented=rows.map(row=>fromDeclarationVersionRow(kind,row))
    return {rows:presented,current:presented.find(row=>row.is_current===true)||null}
  }
  async function surchargeVersions(period,scope){
    const enums=useEnumsStore()
    await enums.fetchEnums()
    if(!same(scope)||!scope.verified||!enums.loaded)throw new Error('申报税种或原账套尚未核实')
    const {values}=decodeEnumDomain(enums.enums,'declaration_tax_type')
    // VAT is the basis, surcharge is the original to be adjusted.
    // An API reorder must never exchange them or substitute another tax.
    const basisKind=values.find(kind=>kind==='vat')
    const originalKind=values.find(kind=>kind==='surcharge')
    if(!basisKind||!originalKind)throw new Error('附加税或增值税申报税种未核实')
    const [basis,original]=await Promise.all([versions(basisKind,period,scope),versions(originalKind,period,scope)])
    return {basis,original}
  }
  return {account,auth,key,capture,same,versions,surchargeVersions}
}
