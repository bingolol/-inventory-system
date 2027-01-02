<template>
  <div class="image-upload" data-testid="record-attachments">
    <div v-if="!recordId" class="image-hint">保存实际业务记录后可关联附件图片。附件关联不会改变原单金额或凭证。</div>
    <template v-else-if="active">
      <div v-if="loading" class="image-hint">正在核实当前原单关联…</div>
      <el-alert v-else-if="error" :title="error" type="warning" :closable="false" data-testid="attachment-read-pending">
        <el-button size="small" :disabled="uploading" @click="reload">重新读取关联</el-button>
      </el-alert>
      <el-alert v-if="legacyPending" title="旧附件归属待核，原文件保留，不读取旧路径。可另挂真实原件；只操作已核实的当前关联" type="warning" :closable="false" data-testid="attachment-legacy-pending" />
      <div v-if="item && preview.url.value" style="margin-top:8px;">
        <el-image :src="preview.url.value" style="max-width:240px;max-height:180px;" fit="contain"
          :alt="item.filename" :preview-src-list="[preview.url.value]" data-testid="authorized-attachment-preview" />
        <div class="image-hint">{{ item.filename }}</div>
      </div>
      <p v-else-if="ready && !item && !legacyPending" class="image-hint">当前记录没有已核实的图片关联。</p>
      <div v-if="ready && !readonly && scope.capture()?.writable" style="display:flex;align-items:flex-start;gap:8px;margin-top:8px;">
        <el-upload :show-file-list="false" :disabled="uploading" :before-upload="beforeUpload"
          :http-request="handleUpload" accept="image/jpeg,image/png,image/gif,image/webp">
          <el-button type="primary" size="small" :loading="uploading" data-testid="attachment-upload">
            {{ item ? '换图' : '选择图片' }}
          </el-button>
        </el-upload>
        <el-button v-if="item" type="danger" size="small" :disabled="uploading" @click="handleRemove" data-testid="attachment-detach">移除关联</el-button>
      </div>
      <p v-if="ready && !scope.capture()?.writable" class="image-hint">当前账套只读或写入资格待核，可以查看原件，不能变更关联。</p>
      <p class="image-hint">挂图、换图和移除关联均不修改原业务金额或凭证；移除关联保留原件。</p>
    </template>
  </div>
</template>

<script setup>
import {ref,computed,watch,onBeforeUnmount} from 'vue'
import {ElMessage,ElMessageBox} from 'element-plus'
import uploadApi from '../api/upload'
import {handleError} from '../utils/errorHandler'
import {useAttachmentScope,useLedgerBoundBlob,IMAGE_MIME_TYPES} from '../composables/useLedgerBoundBlob'
import {validAttachmentDescriptor as validItem} from '../utils/draftAttachment'

const props=defineProps({
  businessType:{type:String,required:true},recordId:{type:Number,default:0},
  active:{type:Boolean,default:true},readonly:Boolean,
})
const scope=useAttachmentScope()
const preview=useLedgerBoundBlob(scope)
const item=ref(null),legacyPending=ref(false),loading=ref(false),error=ref(''),readKey=ref('')
const uploading=ref(false)
let generation=0
let ownerScope=null
const validRecord=()=>Number.isSafeInteger(props.recordId)&&props.recordId>0&&['expense','personal','purchase','sale','invoice'].includes(props.businessType)
const key=()=>JSON.stringify([scope.key(),props.businessType,props.recordId,props.active])
const ready=computed(()=>readKey.value===key()&&!loading.value&&!error.value&&ownerScope===scope.key()&&validRecord()&&props.active)
function reset(){
  generation++;preview.clear();item.value=null;legacyPending.value=false;error.value='';readKey.value='';loading.value=false
}
async function reload(){
  reset()
  if(!props.active||!validRecord())return false
  if(ownerScope!==scope.key()){error.value='账套或登录会话已变化，请关闭后重新打开本账套的原单附件';return false}
  const current=scope.capture(),target=key(),request=++generation
  if(!current){error.value='未核实当前账套与登录会话';return false}
  loading.value=true
  try{
    const result=await uploadApi.listImages(props.businessType,props.recordId,current.api)
    if(request!==generation||target!==key()||!scope.same(current))return false
    if(!Array.isArray(result?.items)||result.items.length>1||
      typeof result.legacy_pending!=='boolean'||result.items.some(row=>!validItem(row))){
      throw new Error('附件关联响应不完整')
    }
    legacyPending.value=result.legacy_pending
    item.value=result.items[0]||null
    if(item.value){
      const id=item.value.id,mime=item.value.mime_type
      const loaded=await preview.load(api=>uploadApi.fetchImage(id,api),[mime],current)
      if(request!==generation||target!==key()||!scope.same(current))return false
      if(!loaded)throw new Error('无法读取已关联原件')
    }
    readKey.value=target
    return true
  }catch{
    if(request===generation&&target===key()){
      item.value=null;preview.clear();readKey.value=''
      error.value='附件关联或原件读取失败，请重新读取，不要重复上传或使用旧路径'
    }
    return false
  }finally{
    if(request===generation&&target===key())loading.value=false
  }
}
watch(scope.key,()=>{
  ownerScope=null
  reset()
  if(props.active&&validRecord())error.value='账套或登录会话已变化，请关闭后重新打开本账套的原单附件'
},{flush:'sync'})
watch([()=>props.active,()=>props.recordId,()=>props.businessType],()=>{
  ownerScope=props.active&&validRecord() ? scope.capture()?.key : null
  reload()
},{immediate:true,flush:'sync'})
onBeforeUnmount(reset)
function beforeUpload(file){
  if(!IMAGE_MIME_TYPES.includes(file.type)){ElMessage.error('请选择 JPEG、PNG、GIF 或 WEBP 图片');return false}
  if(!file.size||file.size>5*1024*1024){ElMessage.error('图片必须大于0且不超过5MB');return false}
  return true
}
async function handleUpload(payload){
  const {file}=payload
  if(!ready.value||uploading.value||props.readonly||!beforeUpload(file))return
  const current=scope.capture(),target=key(),old=item.value?.image_url
  const type=props.businessType,id=props.recordId
  if(!scope.same(current)||!current.writable)return
  const body=new FormData();body.append('file',file)
  uploading.value=true
  try{
    const res=old ? await uploadApi.replaceImage(body,type,id,old,current.api)
      : await uploadApi.uploadImage(body,type,id,current.api)
    if(target!==key()||!scope.same(current))return
    const fresh=await reload()
    if(target!==key())return
    if(fresh&&validItem(res)&&item.value?.id===res.id)ElMessage.success(old?'附件已换图':'附件已关联')
    else ElMessage.warning('服务已返回操作结果，但关联或原件待核，勿重复上传')
  }catch(e){
    if(target===key()&&scope.same(current)){
      handleError(e,{defaultMsg:'附件操作结果待核，请勿重复上传'})
      await reload()
    }
  }finally{uploading.value=false}
}
async function handleRemove(){
  if(!ready.value||!item.value||uploading.value||props.readonly)return
  const current=scope.capture(),target=key(),url=item.value.image_url
  if(!scope.same(current)||!current.writable)return
  try{
    await ElMessageBox.confirm('仅移除这张原单的当前图片关联，原始文件会保留。确认移除？','移除附件关联',{
      confirmButtonText:'移除关联',cancelButtonText:'取消',type:'warning'
    })
  }catch{return}
  if(!scope.same(current)||target!==key()||!ready.value||item.value?.image_url!==url||uploading.value)return
  uploading.value=true
  try{
    await uploadApi.deleteImage(url,current.api)
    if(target!==key()||!scope.same(current))return
    const fresh=await reload()
    if(target!==key())return
    if(fresh&&item.value===null)ElMessage.success('已移除当前关联，原件保留')
    else ElMessage.warning('移除结果待核，请重新读取关联，勿重复提交')
  }catch(e){
    if(target===key()&&scope.same(current)){
      handleError(e,{defaultMsg:'未确认移除结果，请核对关联'})
      await reload()
    }
  }finally{uploading.value=false}
}
</script>

<style scoped>
.image-hint{font-size:12px;color:var(--text-secondary);line-height:1.7;overflow-wrap:anywhere}
</style>
