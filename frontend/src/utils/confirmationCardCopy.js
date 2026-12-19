// 仅把服务端已核对的标准摘要分行；其他命令或新摘要格式原样保留。
const SALE_AND_RECEIPT = 'CreateNoInvoiceSaleWithReceipt'
const CASHED_SALE = /^账本「([^」]+)」：无票销售，含税全款 ([\d.]+) 元；客户「([^」]+)」\(#(\d+)\)，(?:(?:销售\/到账日 (\d{4}-\d{2}-\d{2}))|(?:销售日 (\d{4}-\d{2}-\d{2})、到账日 (\d{4}-\d{2}-\d{2})))，到账「([^」]+)」\(#(\d+)\)(；.*)?$/u

export function confirmationCardCopy(item) {
  if (item.kind !== 'command' || item.command_name !== SALE_AND_RECEIPT) return null
  const match = CASHED_SALE.exec(item.summary || '')
  if (!match) return null
  const [, book, amount, customer, customerId, sameDay, saleDay, receiptDay, bank, bankId, tail] = match
  const dates = sameDay ? [{ label: '销售及到账日', value: sameDay }]
    : [{ label: '销售日期', value: saleDay }, { label: '到账日期', value: receiptDay }]
  return {
    title: '无票销售，已全额到账',
    facts: [
      { label: '实收金额（含税）', value: `¥${amount}`, amount: true },
      { label: '入账账本', value: book },
      { label: '客户', value: customer, id: customerId },
      { label: '到账账户', value: bank, id: bankId },
      ...dates,
    ],
    details: tail?.slice(1).split('；') ?? [],
  }
}
