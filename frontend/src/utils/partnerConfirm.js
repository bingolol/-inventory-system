import { ElMessageBox } from 'element-plus'
import {createLedgerScope} from './ledgerScope'

/** 用户在重名确认框点「取消」时抛出的取消标记，由调用方静默处理。 */
export class PartnerCreateCancelled extends Error {
  constructor() {
    super('已取消新建')
    this.cancelled = true
  }
}

/**
 * 创建客户/供应商：名称重名时由用户确认后二次提交。
 *
 * confirm_duplicate_name 是必填字段，首次固定显式传 false；
 * 后端对该名称返回 409 PARTNER_NAME_SUSPECTED_DUPLICATE 时弹确认框，
 * 用户确认后再带 true 重试。取消则抛 PartnerCreateCancelled。
 */
export async function createPartnerWithConfirm(createFn, data, label = '记录',binding) {
  const authority=createLedgerScope(),scope=binding||authority.capture()
  if(!scope.verified||!scope.writable||!authority.same(scope))throw new PartnerCreateCancelled()
  try {
    return await createFn({ ...data, confirm_duplicate_name: false },scope.api)
  } catch (e) {
    const error = e?.response?.data?.error
    if (error?.code !== 'PARTNER_NAME_SUSPECTED_DUPLICATE') throw e
    try {
      await ElMessageBox.confirm(
        `已存在同名${label}「${error.data?.name || data.name}」。确认仍要新建吗？`,
        `${label}重名确认`,
        { type: 'warning', confirmButtonText: '仍然创建', cancelButtonText: '取消' }
      )
    } catch {
      throw new PartnerCreateCancelled()
    }
    if(!authority.same(scope))throw new PartnerCreateCancelled()
    return createFn({ ...data, confirm_duplicate_name: true },scope.api)
  }
}
