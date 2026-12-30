import {ElMessage} from 'element-plus'
import uploadApi from '../api/upload'
import {IMAGE_MIME_TYPES} from '../composables/useLedgerBoundBlob'

export function validAttachmentDescriptor(row) {
  return row && typeof row.id==='string' && /^[A-Za-z0-9_-]+$/.test(row.id) &&
    row.image_url==='/api/attachments/images/'+row.id && IMAGE_MIME_TYPES.includes(row.mime_type) &&
    typeof row.filename==='string'
}

// Binding an already authorized, explicitly chosen private draft is independent of posting.
// Exact real saved entity ID only; failed or unknown business response never invokes this.
// Failed bind leaves private original for review, never makes user re-post a real transaction.
export async function bindDraftAfterSave(draft,businessType,entityId,scope,binding){
  if(!draft)return true
  const valid=scope.same(binding)&&binding.writable&&draft.scopeKey===binding.key&&draft.businessType===businessType&&
    typeof draft.id==='string'&&/^[A-Za-z0-9_-]+$/.test(draft.id)&&Number.isSafeInteger(entityId)&&entityId>0
  if(!valid){
    if(scope.same(binding))ElMessage.warning('未取得可核实的原单与草稿归属，新图保留为私人待核，不要重录业务')
    return false
  }
  try{
    const result=await uploadApi.bindImage(draft.id,{business_type:businessType,record_id:entityId},binding.api)
    if(!scope.same(binding))return false
    const current=await uploadApi.listImages(businessType,entityId,binding.api)
    if(!scope.same(binding))return false
    if(validAttachmentDescriptor(result)&&result.id===draft.id&&Array.isArray(current.items)&&
      current.items.some(item=>validAttachmentDescriptor(item)&&item.id===draft.id))return true
  }catch{/* attachment uncertain; do not change original business result or send a second write */}
  if(scope.same(binding))ElMessage.warning('业务已保存。图片关联待核，原件保留；请打开这笔原单的附件核对，不要重复入账。')
  return false
}
