<template>
  <div v-if="active" class="draft-attachment" data-testid="draft-attachment-picker">
    <p>图片先私人暂存。只有正式业务保存返回明确原单编号时才关联；保存失败或未知时保留原件待核，不重复登记业务。</p>
    <p v-if="!scope.capture()?.writable" class="draft-warning">当前账套只读或写入资格待核，不办理草稿变更。</p>
    <el-alert v-if="error" :title="error" type="warning" :closable="false">
      <el-button size="small" :disabled="busy" @click="reload">重新读取私人草稿</el-button>
    </el-alert>
    <div v-else-if="loading">正在读取私人附件草稿…</div>
    <template v-else>
      <el-select :model-value="modelValue?.id ?? null" clearable  :disabled="disabled || busy || !scope.capture()?.writable"
        placeholder="选择本次原单的私人待绑定图片（可空）" style="width:100%;" @change="choose" data-testid="choose-draft-image">
        <el-option v-for="item in items" :key="item.id" :value="item.id" :label="item.filename + ' · ' + item.id.slice(-6)" />
      </el-select>
      <el-image v-if="preview.url.value" :src="preview.url.value" style="max-width:200px;max-height:140px;"
        :preview-src-list="[preview.url.value]" fit="contain" />
      <p v-else-if="preview.status.value==='error'" class="draft-warning">{{ preview.error.value }}</p>
      <div class="draft-controls">
        <el-upload  :disabled="disabled||busy||!scope.capture()?.writable" :show-file-list="false" :before-upload="beforeUpload"
          :http-request="upload" accept="image/jpeg,image/png,image/gif,image/webp">
          <el-button size="small" :loading="busy"  :disabled="disabled||!scope.capture()?.writable" data-testid="draft-image-upload">暂存新图片</el-button>
        </el-upload>
        <el-button v-if="modelValue" type="danger" size="small"  :disabled="disabled||busy||!scope.capture()?.writable" @click="remove">撤下选中草稿</el-button>
      </div>
    </template>
  </div>
</template>

<script setup>
import {ref,watch,computed,onBeforeUnmount} from 'vue'
import {ElMessage,ElMessageBox} from 'element-plus'
import uploadApi from '../api/upload'
import {useAttachmentScope,useLedgerBoundBlob,IMAGE_MIME_TYPES} from '../composables/useLedgerBoundBlob'
import {validAttachmentDescriptor} from '../utils/draftAttachment'

const props=defineProps({businessType:{type:String,required:true},active:Boolean,disabled:Boolean,modelValue:{type:Object,default:null}})
const emit=defineEmits(['update:modelValue','busy'])
const scope=useAttachmentScope(),preview=useLedgerBoundBlob(scope)
const items=ref([]),error=ref(''),loading=ref(false),busy=ref(false)
let generation=0,owner=null
const selected=computed(()=>items.value.find(x=>x.id===props.modelValue?.id))
function reset(){
  generation++;preview.clear();items.value=[];error.value='';loading.value=false
}
async function reload(){
  const binding=owner,request=++generation
  preview.clear();items.value=[];error.value=''
  if(!props.active||!scope.same(binding))return false
  loading.value=true
  try{
    const result=await uploadApi.listImages(props.businessType,0,binding.api)
    if(request!==generation||!scope.same(binding)||!props.active)return false
    if(!Array.isArray(result?.items)||result.items.some(row=>!validAttachmentDescriptor(row)))throw new Error('不完整')
    items.value=result.items
    if(props.modelValue && !items.value.some(item=>item.id===props.modelValue.id))emit('update:modelValue',null)
    return true
  }catch{
    if(request===generation&&scope.same(binding)&&props.active)error.value='私人草稿读取待核，请重新读取，勿反复上传'
    return false
  }finally{if(request===generation)loading.value=false}
}
function choose(id){
  preview.clear()
  const row=items.value.find(item=>item.id===id)
  if(!row||!scope.same(owner)){emit('update:modelValue',null);return}
  const binding=owner
  emit('update:modelValue',{id:row.id,businessType:props.businessType,scopeKey:binding.key})
  return preview.load(api=>uploadApi.fetchImage(row.id,api),[row.mime_type],binding)
}
watch(scope.key,()=>{
  owner=null;reset();emit('update:modelValue',null)
  if(props.active)error.value='原登录或账套已变化，请重新打开原业务表单'
},{flush:'sync'})
watch([()=>props.active,()=>props.businessType],()=>{
  reset();emit('update:modelValue',null)
  owner=props.active?scope.capture():null
  if(owner)reload()
},{immediate:true,flush:'sync'})
watch(()=>props.modelValue,(value,previous)=>{
  if(previous && !value && props.active && !busy.value && scope.same(owner))reload()
})
watch(busy,value=>emit('busy',value))
onBeforeUnmount(()=>{reset();emit('busy',false)})
function beforeUpload(file){
  if(!IMAGE_MIME_TYPES.includes(file.type)||!file.size||file.size>5*1024*1024){
    ElMessage.error('请选择不超过5MB的JPEG、PNG、GIF或WEBP图片');return false
  }
  return Boolean(scope.same(owner)&&owner?.writable)
}
async function upload(payload){
  const {file}=payload
  if(!scope.same(owner)||busy.value||props.disabled||!beforeUpload(file))return
  const current=owner,type=props.businessType
  const body=new FormData();body.append('file',file);busy.value=true
  try{
    const result=await uploadApi.uploadImage(body,type,0,current.api)
    if(!scope.same(current)||owner!==current||!props.active)return
    if(await reload()&&validAttachmentDescriptor(result)&&items.value.some(row=>row.id===result.id)){
      choose(result.id);ElMessage.success('图片已私人暂存，待正式保存原单')
    }else ElMessage.warning('私人草稿待核，请读取列表并明确选择，不要重复上传')
  }catch{
    if(scope.same(current)&&owner===current&&props.active){
      await reload();ElMessage.warning('草稿上传结果待核，请读取列表再选择')
    }
  }finally{busy.value=false}
}
async function remove(){
  if(!selected.value||!scope.same(owner)||!owner?.writable||busy.value||props.disabled)return
  const current=owner,url=selected.value.image_url
  try{await ElMessageBox.confirm('仅撤下私人附件草稿，原件保留。确认撤下？','撤下草稿',{type:'warning'})}catch{return}
  if(!scope.same(current)||owner!==current||selected.value?.image_url!==url||busy.value)return
  busy.value=true
  try{
    await uploadApi.deleteImage(url,current.api)
    if(owner!==current||!scope.same(current))return
    emit('update:modelValue',null);await reload()
  }catch{
    if(owner===current&&scope.same(current)){await reload();ElMessage.warning('撤下草稿结果待核')}
  }finally{busy.value=false}
}
</script>
<style scoped>
.draft-attachment{font-size:12px;line-height:1.6;color:var(--text-secondary)}
.draft-attachment p{margin:8px 0}.draft-controls{display:flex;gap:8px;margin-top:8px}.draft-warning{color:var(--warning)}
</style>
