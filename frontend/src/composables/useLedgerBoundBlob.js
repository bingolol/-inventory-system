import {ref,computed,watch,onBeforeUnmount} from 'vue'
import {createLedgerScope} from '../utils/ledgerScope'
export const IMAGE_MIME_TYPES=Object.freeze(['image/jpeg','image/png','image/gif','image/webp'])
export const SAFE_FILE_PREVIEW_TYPES=Object.freeze(['application/pdf',...IMAGE_MIME_TYPES])

export function useAttachmentScope(){
  const binding=createLedgerScope()
  return {key:binding.key,capture:()=>{
    const snapshot=binding.capture()
    return snapshot.verified?snapshot:null
  },same:binding.same}

}

// Object URL belongs to one explicitly authorized, live UI scope. Never use public path,
// another session's object URL, stale async response, arbitrary HTML/SVG or external URL.
export function useLedgerBoundBlob(scope=useAttachmentScope()){
  const url=ref(''),status=ref('idle'),error=ref(''),mimeType=ref('')
  let generation=0
  function clear(){
    generation++
    if(url.value)URL.revokeObjectURL(url.value)
    url.value='';mimeType.value='';status.value='idle';error.value=''
  }
  async function load(loader,allowed,binding=scope.capture()){
    clear()
    if(!scope.same(binding)){status.value='error';error.value='未核实当前账套与登录会话';return false}
    const request=++generation
    status.value='loading'
    try{
      const response=await loader(binding.api)
      if(request!==generation || !scope.same(binding))return false
      const blob=response?.data instanceof Blob ? response.data:response
      const type=blob instanceof Blob ? blob.type.toLowerCase().split(';')[0] : ''
      if(!(blob instanceof Blob) || !blob.size || !allowed.includes(type)){
        throw new Error('原件响应不是可安全预览的文件')
      }
      url.value=URL.createObjectURL(blob);mimeType.value=type;status.value='success'
      return true
    }catch{
      if(request===generation && scope.same(binding)){status.value='error';error.value='原件读取失败，不能按旧路径或其他账套读取'}
      return false
    }
  }
  watch(scope.key,clear,{flush:'sync'})
  onBeforeUnmount(clear)
  return {url:computed(()=>url.value),status:computed(()=>status.value),error:computed(()=>error.value),mimeType:computed(()=>mimeType.value),load,clear}
}
