// Fixed-version consumer boundary. Validate the fields actually read by the
// version panel, evidence/review/comparison children and status translations.
// Keep all provider data unchanged for legitimate conditional/optional metadata.
import { decodeFields, DecodeError } from '../composables/readResource'

const label = '固定报表版本'
const fields = (row,spec) => decodeFields(row,spec,{label})
const nullable = (row, key, type) => {
  if (!Object.hasOwn(row,key) || (row[key]!==null && (typeof row[key]!==type ||
      (type==='object'&&Array.isArray(row[key]))))) {
    throw new DecodeError(`${label}字段 ${key} 缺失或类型不符`)
  }
}
const nullableStrings = (row, keys) => keys.forEach(key=>nullable(row,key,'string'))
const checks=(rows,check)=>rows.forEach(check)
const arrayOf=(rows,type)=>{
  if(rows.some(value=>typeof value!==type))throw new DecodeError(`${label}列表元素类型不符`)
}
const statements=['balance_sheet','income_statement','cash_flow_statement']
const columns=['end_amount','start_amount','period_amount','cumulative_amount','prior_amount']
const amountFields=(row,keys)=>nullableStrings(row,keys)

function decodeReview(row){
  fields(row,{taxpayer_name:'string',period_start:'string',period_end:'string',note:'string',
    identity_warning:'string',values:'array',asset_quarters:'array'})
  nullableStrings(row,['taxpayer_id','receipt_no','occurred_on','outcome','submission_kind','tax_kind','amount','amount_unit'])
  nullable(row,'tax_metrics','object')
  checks(row.values,item=>fields(item,{statement:'string',line_no:'number',column:'string',amount:'string',unit:'string',source:'string'}))
  checks(row.asset_quarters,item=>fields(item,{quarter:'number',opening_amount:'string',closing_amount:'string',unit:'string',source:'string'}))
  if(row.tax_metrics!==null){
    fields(row.tax_metrics,{unit:'string',source:'string'})
    amountFields(row.tax_metrics,['accrual_cumulative','prepaid_cumulative','due_current','paid_current'])
  }
}

function decodeEvidence(row){
  fields(row,{id:'number',version_id:'number',kind:'string',filename:'string',revision:'number',
    extracted_text:'string',extraction_note:'string',reviews:'array',candidates:'array'})
  nullable(row,'review','object')
  if(row.review!==null)decodeReview(row.review)
  checks(row.reviews,item=>{
    fields(item,{revision:'number',created_at:'string',payload:'object'})
    decodeReview(item.payload)
  })
  checks(row.candidates,item=>{
    fields(item,{statement:'string',line_no:'number',values:'object',source:'string'})
    nullable(item,'unit','string')
    if(!item.values || Object.entries(item.values).some(([key,value])=>!columns.includes(key)||typeof value!=='string')){
      throw new DecodeError(`${label}金额候选列或值类型不符`)
    }
  })
}

const archiveRow=row=>fields(row,{evidence_id:'number',archived_on:'string',storage_location:'string',verification_result:'string',note:'string'})

function decodeStatus(item){
  fields(item,{key:'string',label:'string',state:'string',detail:'object'})
  const d=item.detail
  switch(item.key){
    case 'exported':
      fields(d,{count:'number',files:'array'})
      checks(d.files,row=>fields(row,{filename:'string'}))
      break
    case 'submitted':
      fields(d,{declarations:'array'})
      checks(d.declarations,row=>fields(row,{submitted_on:'string',submission_kind:'string'}))
      break
    case 'receipt':
      fields(d,{receipts:'array'})
      checks(d.receipts,row=>fields(row,{receipt_no:'string',occurred_on:'string'}))
      break
    case 'paid':
      fields(d,{payments:'array'})
      nullable(d,'confirmed_income_tax_paid','string')
      checks(d.payments,row=>fields(row,{receipt_no:'string',paid_on:'string',amount:'string'}))
      break
    case 'posted':
      fields(d,{voucher_numbers:'array',due:'array'})
      arrayOf(d.voucher_numbers,'string')
      checks(d.due,row=>fields(row,{amount:'string',tax_type:'string'}))
      break
    case 'archived':
      fields(d,{})
      nullable(d,'latest','object')
      if(d.latest!==null)archiveRow(d.latest)
      break
    default: throw new DecodeError(`${label}状态类型不明`)
  }
}

export function decodeReportVersionDetail(raw){
  fields(raw,{id:'number',account_id:'number',report_type:'string',date:'string',period_start:'string',period_end:'string',
    stale:'boolean',basis_note:'string',differences:'array',status_chain:'array',snapshot:'object',
    external_status_text:'string',posting_note:'string',archive_note:'string',submission_status:'string',
    income_tax_submission_status:'string',payment_status:'string',payment_note:'string',
    evidence:'array',archive_records:'array',history_comparisons:'array',metric_comparisons:'array'})
  nullable(raw,'confirmed_income_tax_paid','string')
  fields(raw.snapshot,{taxpayer_id:'string',taxpayer_name:'string',balance_sheet:'array',income_statement:'array',cash_flow_statement:'array'})
  for(const statement of statements)checks(raw.snapshot[statement],row=>fields(row,{line_no:'number',name:'string'}))
  checks(raw.differences,row=>{
    fields(row,{name:'string',column:'string'})
    amountFields(row,['saved_amount','current_amount','difference'])
  })
  checks(raw.evidence,row=>{
    decodeEvidence(row)
    if(row.version_id!==raw.id)throw new DecodeError(`${label}原件归属不一致`)
  })
  checks(raw.archive_records,archiveRow)
  checks(raw.status_chain,decodeStatus)
  if(new Set(raw.status_chain.map(row=>row.key)).size!==6||raw.status_chain.length!==6)throw new DecodeError(`${label}六态来源不完整`)
  checks(raw.history_comparisons,comparison=>{
    fields(comparison,{evidence_id:'number',revision:'number',effect:'string',rows:'array'})
    checks(comparison.rows,row=>{
      fields(row,{statement:'string',name:'string',column:'string',source:'string',external_amount:'string'})
      amountFields(row,['saved_amount','current_amount','difference','current_difference'])
    })
  })
  checks(raw.metric_comparisons,metrics=>{
    fields(metrics,{evidence_id:'number',assets:'object',taxes:'array'})
    fields(metrics.assets,{note:'string',missing_quarters:'array',rows:'array'})
    arrayOf(metrics.assets.missing_quarters,'number')
    nullable(metrics.assets,'external_average','string')
    checks(metrics.assets.rows,row=>{
      fields(row,{quarter:'number',column:'string',source:'string',external_amount:'string'})
      amountFields(row,['saved_amount','current_amount','difference'])
    })
    checks(metrics.taxes,row=>{
      fields(row,{label:'string',status:'string',basis:'string',source:'string'})
      amountFields(row,['external_amount','saved_amount','evidence_amount','difference'])
    })
  })
  return raw
}
