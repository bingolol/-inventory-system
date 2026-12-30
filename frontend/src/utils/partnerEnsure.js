import { createPartnerWithConfirm } from './partnerConfirm'

/**
 * 确保客户存在（P2）。
 *
 * 先查页面预载的伙伴列表（1000 条）：命中直接复用，不发请求；
 * 未命中才在提交时调用一次创建接口，重名由 createPartnerWithConfirm 弹确认框。
 * 因此不会因为预载而每次输入都查服务端，也不会绕过重名确认静默建客户。
 */
export async function ensureCustomerId({ name, partners, createFn,scope }) {
  if (!name?.trim()) return null
  const trimmed = name.trim()
  const existing = partners.find(c => c.name === trimmed)
  if (existing) return existing.id

  const created = await createPartnerWithConfirm(createFn, { name: trimmed }, '客户',scope)
  const id = created?.entity_id ?? created?.data?.id
  if (!id) throw new Error('创建客户未返回客户ID')
  partners.push({ id, name: created?.data?.name || trimmed })
  return id
}
