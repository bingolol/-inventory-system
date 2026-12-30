<template>
  <el-button link size="small" @click="open" data-testid="open-record-attachments">附件</el-button>
  <el-dialog v-model="visible" title="原单附件（独立关联）" width="min(580px, calc(100vw - 28px))" destroy-on-close>
    <div>原单 #{{ recordId }}：挂图、换图或移除关联不改变原业务事实。</div>
    <ImageUpload v-if="visible" :business-type="businessType" :record-id="recordId" :active="visible" :readonly="readonly" />
  </el-dialog>
</template>

<script setup>
import {ref,watch} from 'vue'
import ImageUpload from './ImageUpload.vue'
import {useAttachmentScope} from '../composables/useLedgerBoundBlob'
const props=defineProps({businessType:{type:String,required:true},recordId:{type:Number,required:true},readonly:Boolean})
const visible=ref(false)
const scope=useAttachmentScope()
function open(){if(scope.capture()&&Number.isSafeInteger(props.recordId)&&props.recordId>0)visible.value=true}
watch([scope.key,()=>props.recordId,()=>props.businessType],()=>{visible.value=false},{flush:'sync'})
</script>
