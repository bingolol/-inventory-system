import { beforeEach, expect, it, vi } from 'vitest'
import { buildSaleInvoicePayload, buildPurchaseInvoicePayload } from '../../src/utils/saleInvoice'
import wire from '../support/sale-derive-wire.json'

// Only mock the HTTP transport: use the real invoice API export and the real
// business consumer, with the exact two JSON batches also checked by actual HTTP
// in tests/integration/test_sale_derive_wire_contract.py.
vi.mock('../../src/api/index', () => ({ default: { post: vi.fn() } }))
import api from '../../src/api/index'

const form={invoice_no:'TEST-DERIVE',business_date:'2026-08-01',customer_id:101,supplier_id:102,purpose:'resale'}
const items=[{product_id:40,quantity:2,unit_price:100,tax_rate:.13},{product_id:41,quantity:1,unit_price:37.5,tax_rate:0}]
const scope={_boundAccountId:'5',_boundLedgerUid:'c'.repeat(32)}

beforeEach(()=>{api.post.mockReset()})

function checkedFields(value,label,reads) {
  return new Proxy(value,{
    get(target,key) {
      // Promise resolution probes .then; it is not a JSON wire field.
      if (key === 'then') return undefined
      if (typeof key === 'symbol') return Reflect.get(target,key)
      if (!Object.hasOwn(target,key)) throw new Error(`Wire contract missing ${label}.${String(key)}`)
      reads.add(`${label}.${String(key)}`)
      return target[key]
    },
  })
}

function observeWire(missing=null){
  const reads=new Set()
  let index=0
  api.post.mockImplementation(async(path,payload,actualScope)=>{
    expect('/api'+path).toBe(wire.path)
    expect(actualScope).toBe(scope)
    const batch=wire.batches[index]
    expect(payload).toEqual(batch.request)
    const body=structuredClone(batch.response)
    if(index===0 && missing)delete body.results[0][missing]
    const response=checkedFields({results:body.results.map((row,i)=>checkedFields(row,`batch${index}.results[${i}]`,reads))},`batch${index}`,reads)
    index++
    return response
  })
  return reads
}

it.each([buildSaleInvoicePayload, buildPurchaseInvoicePayload])('actual invoice consumer uses exactly the HTTP line keys for %s',async(build)=>{
  const reads=observeWire()
  const result=await build({form,items,scope,accountName:'合成账本',supplierName:'合成供应商'})
  expect(api.post).toHaveBeenCalledTimes(2)
  expect([...reads].sort()).toEqual([
    'batch0.results','batch0.results[0].amount_without_tax','batch0.results[0].tax_amount','batch0.results[0].amount_with_tax',
    'batch0.results[1].amount_without_tax','batch0.results[1].tax_amount','batch0.results[1].amount_with_tax',
    'batch1.results','batch1.results[0].amount_with_tax',
  ].sort())
  expect(result).toMatchObject({amount_without_tax:237.5,tax_amount:26,amount_with_tax:263.5,tax_rate:null})
  expect(result.items.map(row=>[row.product_id,row.tax_amount,row.amount_with_tax])).toEqual([[40,26,226],[41,0,37.5]])
})

it.each(['amount_without_tax','tax_amount','amount_with_tax'])('contract proof detects loss of actual field %s',async(key)=>{
  observeWire(key)
  await expect(buildSaleInvoicePayload({form,items,scope,accountName:'合成账本'}))
    .rejects.toThrow(`Wire contract missing batch0.results[0].${key}`)
  expect(api.post).toHaveBeenCalledTimes(1)
})
