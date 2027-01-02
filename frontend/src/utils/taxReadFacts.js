import {DecodeError,decodeFields,decodeList,decodePage,decodeEnumDomain} from '../composables/readResource'

// Validate the actual tax read contracts.  Amount text comes from the
// server, not from the form or Number(null/false).  Null remains genuine
// unknown evidence only where the particular public DTO permits it.
const own=(value,key)=>Object.prototype.hasOwnProperty.call(value,key)
const positiveId=value=>Number.isSafeInteger(value)&&value>0
const nullableId=value=>value===null||positiveId(value)
const decimal=value=>typeof value==='string'&&/^[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(value)&&Number.isFinite(Number(value))
const day=value=>typeof value==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(value)&&
  Number.isFinite(Date.parse(value+'T00:00:00Z'))&&new Date(value+'T00:00:00Z').toISOString().slice(0,10)===value
function requireValue(row,key,valid,label){
  if(!own(row,key)||!valid(row[key]))throw new DecodeError(label+'缺少或存在无效字段 '+key)
}
const nullableText=value=>value===null||typeof value==='string'
const nullableDay=value=>value===null||day(value)
const nullableDecimal=value=>value===null||decimal(value)

export function readTaxpayerIdentityRows(raw,enums){
  const label='身份历史',rows=decodeList(raw,{label}),seen=new Set()
  const {values:confirmationStatuses}=decodeEnumDomain(enums,'taxpayer_identity_confirmation_status')
  for(const row of rows){
    decodeFields(row,{id:'number',taxpayer_type:'string',effective_period:'string',basis:'string',
      confirmation_status:'string',is_initial:'boolean'},{label})
    requireValue(row,'id',positiveId,label)
    requireValue(row,'effective_date',nullableDay,label)
    requireValue(row,'confirmed_at',nullableText,label)
    requireValue(row,'superseded_by_id',nullableId,label)
    if(seen.has(row.id)||!row.taxpayer_type.trim()||!confirmationStatuses.includes(row.confirmation_status))
      throw new DecodeError(label+'原编号或确认事实未核实')
    seen.add(row.id)
  }
  return rows
}

export function readHistoricalTaxEvidencePage(raw,accountId,skip,limit){
  const label='历史税务证据',page=decodePage(raw,{label}),seen=new Set()
  if(!Number.isSafeInteger(raw.total)||raw.total<0||page.items.length>limit||
    (page.items.length>0&&skip+page.items.length>raw.total))
    throw new DecodeError(label+'分页数未核实')
  for(const row of page.items){
    decodeFields(row,{id:'number',account_id:'number',record_type:'string',tax_name:'string',
      payment_nature:'string',payer_basis:'string',source_reference:'string',source_position:'string',
      verification_status:'string',notes:'string'},{label})
    requireValue(row,'id',positiveId,label)
    for(const key of ['period_start','period_end','reported_date','payer_date'])requireValue(row,key,nullableDay,label)
    requireValue(row,'amount',nullableDecimal,label)
    requireValue(row,'payer_name',nullableText,label)
    requireValue(row,'supersedes_id',nullableId,label)
    if(seen.has(row.id)||!positiveId(row.account_id)||String(row.account_id)!==String(accountId)||
      !row.tax_name.trim()||!row.source_reference.trim()||
      !['payment','declaration'].includes(row.record_type)||!['tax','late_fee','other','unknown'].includes(row.payment_nature)||
      !['pending','verified'].includes(row.verification_status)||
      ((row.period_start===null)!==(row.period_end===null))||
      (row.period_start!==null&&row.period_start>row.period_end))
      throw new DecodeError(label+'原件身份、状态或期间未核实')
    seen.add(row.id)
  }
  return page
}

const checkFacts=['key','name','period_start','period_end','taxpayer_type','book_exact','declared_exact',
  'diff_exact','passed','status','reason','basis']
const lineFacts=['direction','invoice_no','issue_date','invoice_type','taxpayer_type','amount_without_tax_exact','tax_amount_exact']
function checkedRows(rows,label){
  decodeList(rows,{label})
  for(const row of rows){
    decodeFields(row,{key:'string',name:'string',period_start:'string',period_end:'string',taxpayer_type:'string',
      passed:'boolean',status:'string',reason:'string',basis:'string'},{label})
    for(const key of ['book_exact','declared_exact','diff_exact'])requireValue(row,key,nullableDecimal,label)
    if(!row.key||!row.name||!day(row.period_start)||!day(row.period_end)||row.period_start>row.period_end||
      !['ok','mismatch','no_data'].includes(row.status)||(row.status==='ok')!==row.passed||
      (row.passed&&[row.book_exact,row.declared_exact,row.diff_exact].some(value=>value===null)))
      throw new DecodeError(label+'的核对明细状态或来源未核实')
  }
  return rows
}
function checkedInvoices(rows,label,invoiceDirections,invoiceTypes){
  decodeList(rows,{label})
  for(const row of rows){
    decodeFields(row,{direction:'string',issue_date:'string',invoice_type:'string',taxpayer_type:'string'},{label})
    requireValue(row,'invoice_no',nullableText,label)
    requireValue(row,'amount_without_tax_exact',decimal,label)
    requireValue(row,'tax_amount_exact',decimal,label)
    if(!day(row.issue_date)||!invoiceDirections.includes(row.direction)||!invoiceTypes.includes(row.invoice_type))
      throw new DecodeError(label+'发票原件类型或日期未核实')
  }
  return rows
}
const sameRows=(left,right,keys)=>left.length===right.length&&left.every((row,i)=>keys.every(key=>row[key]===right[i][key]))
export function readTaxCheckResult(raw,period,enums){
  const label='税务核对'
  const {values:invoiceDirections}=decodeEnumDomain(enums,'invoice_direction')
  const {values:invoiceTypes}=decodeEnumDomain(enums,'invoice_type')
  decodeFields(raw,{period:'string',period_start:'string',period_end:'string',all_passed:'boolean',
    checks:'array',invoice_lines:'array',segments:'array',warnings:'array'},{label})
  if(raw.period!==period||raw.period_start!==period+'-01'||!day(raw.period_end)||!raw.period_end.startsWith(period+'-')||
    raw.warnings.some(value=>typeof value!=='string'))
    throw new DecodeError(label+'实际期间或警告未核实')
  const checks=checkedRows(raw.checks,label),lines=checkedInvoices(raw.invoice_lines,label,invoiceDirections,invoiceTypes)
  // The actual service returns the same details flattened and grouped by
  // tax identity.  Compare facts, not a new tax/rounding calculation.
  for(const segment of raw.segments){
    decodeFields(segment,{period:'string',taxpayer_type:'string',invoice_period_start:'string',invoice_period_end:'string',
      book_period_start:'string',book_period_end:'string',checks:'array',invoice_lines:'array'},{label})
    for(const key of ['invoice_period_start','invoice_period_end','book_period_start','book_period_end'])
      requireValue(segment,key,day,label)
    checkedRows(segment.checks,label)
    checkedInvoices(segment.invoice_lines,label,invoiceDirections,invoiceTypes)
  }
  if((raw.segments.length&&(!sameRows(raw.segments.flatMap(segment=>segment.checks),checks,checkFacts)||
        !sameRows(raw.segments.flatMap(segment=>segment.invoice_lines),lines,lineFacts)))||
    raw.all_passed!==(checks.length>0&&checks.every(row=>row.passed)))
    throw new DecodeError(label+'汇总和原明细不一致')
  return raw
}

export function readIncomeTaxEstimate(raw,year,quarter,accountId){
  const label='所得税报表'
  decodeFields(raw,{year:'number',quarter:'number',account_id:'number',small_micro_unconfirmed:'boolean',
    reduction_item:'string',small_micro_missing:'string'},{label})
  if(raw.year!==year||raw.quarter!==quarter||!positiveId(raw.account_id)||String(raw.account_id)!==String(accountId))
    throw new DecodeError(label+'实际账套或所属期未核实')
  for(const key of ['total_revenue_l1','total_cost','operating_expenses','gross_profit','taxable_income','tax_rate','tax_amount','reduction_amount'])
    requireValue(raw,key,decimal,label)
  return raw
}
