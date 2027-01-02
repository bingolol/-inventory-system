import {beforeEach,afterEach,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import ElementPlus,{ElMessageBox} from 'element-plus'
import ImageUpload from '../../src/components/ImageUpload.vue'
import DraftAttachmentPicker from '../../src/components/DraftAttachmentPicker.vue'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import {useAttachmentScope} from '../../src/composables/useLedgerBoundBlob'
import {bindDraftAfterSave} from '../../src/utils/draftAttachment'
vi.mock('../../src/api/upload',()=>({default:{
  listImages:vi.fn(),fetchImage:vi.fn(),uploadImage:vi.fn(),replaceImage:vi.fn(),deleteImage:vi.fn(),bindImage:vi.fn()
}}))
import uploadApi from '../../src/api/upload'
const image=(id='real-opaque')=>({id,image_url:'/api/attachments/images/'+id,mime_type:'image/png',filename:'合成图片.png'})
const accounts=[{id:1,ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'},
  {id:2,ledger_uid:'b'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'}]
const imageBlob=()=>new Blob(['test only'],{type:'image/png'})
let w
let created,revoke
beforeEach(()=>{
  vi.clearAllMocks()
  uploadApi.listImages.mockReset().mockResolvedValue({items:[],legacy_pending:false})
  uploadApi.fetchImage.mockReset().mockResolvedValue({data:imageBlob()})
  created=vi.spyOn(URL,'createObjectURL').mockReturnValue('blob:synthetic-authorized')
  revoke=vi.spyOn(URL,'revokeObjectURL').mockImplementation(()=>{})
})
afterEach(()=>{w?.unmount();w=null;created.mockRestore();revoke.mockRestore()})
async function setup(draft=false){
  const pinia=createPinia();setActivePinia(pinia)
  const store=useAccountStore();store.instanceId='synthetic-loopback';store.setAccounts(accounts);store.setCurrentAccount('1')
  const auth=useAuthStore();auth.username='synthetic-operator';auth.sessionRevision=4;auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000
  w=mount(draft?DraftAttachmentPicker:ImageUpload,{
    props:draft?{businessType:'expense',active:true}:{businessType:'expense',recordId:16,active:true},
    global:{plugins:[pinia,ElementPlus]}
  })
  await flushPromises()
  return {store,auth,scope:useAttachmentScope()}
}
it('真实活动ID通过授权Blob预览，生命周期/账套变更销毁URL且不自动跨账读旧ID',async()=>{
  const item=image()
  uploadApi.listImages.mockResolvedValue({items:[item],legacy_pending:false})
  const {store}=await setup()
  expect(uploadApi.listImages).toHaveBeenCalledWith('expense',16,expect.objectContaining({_boundAccountId:'1',_boundLedgerUid:'a'.repeat(32),_boundLedgerRevision:1,_boundAuthSession:4}))
  expect(uploadApi.fetchImage).toHaveBeenCalledWith(item.id,expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
  expect(created).toHaveBeenCalledTimes(1)
  store.setCurrentAccount('2')
  await flushPromises()
  expect(revoke).toHaveBeenCalledWith('blob:synthetic-authorized')
  expect(uploadApi.listImages).toHaveBeenCalledTimes(1)
  expect(w.text()).toContain('会话已变化')
})
it.each([
  ['描述为PNG却返回JPEG',()=>({data:new Blob(['synthetic'],{type:'image/jpeg'})})],
  ['活跃HTML内容',()=>({data:new Blob(['<html>synthetic</html>'],{type:'text/html'})})],
  ['空PNG',()=>({data:new Blob([],{type:'image/png'})})],
  ['非Blob的JSON',()=>({data:{message:'not the authorized original'}})],
])('已关联图片的真实组件拒绝%s；合法响应重读才预览',async(_name,makeBad)=>{
  const item=image()
  uploadApi.listImages.mockResolvedValue({items:[item],legacy_pending:false})
  uploadApi.fetchImage.mockResolvedValueOnce(makeBad())
  await setup()
  expect(uploadApi.fetchImage).toHaveBeenCalledWith(item.id,expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
  expect(created).not.toHaveBeenCalled()
  expect(w.text()).toContain('关联或原件读取失败')
  await w.vm.$.setupState.reload();await flushPromises()
  expect(created).toHaveBeenCalledTimes(1)
  expect(created.mock.calls[0][0]).toBeInstanceOf(Blob)
  expect(created.mock.calls[0][0].type).toBe('image/png')
})
it.each([
  ['描述为PNG却返回JPEG',()=>({data:new Blob(['synthetic'],{type:'image/jpeg'})})],
  ['活跃HTML内容',()=>({data:new Blob(['<html>synthetic</html>'],{type:'text/html'})})],
  ['空PNG',()=>({data:new Blob([],{type:'image/png'})})],
  ['非Blob的JSON',()=>({data:{message:'not a private original'}})],
])('选中私人草稿后真实组件拒绝%s，不创建预览URL',async(_name,makeBad)=>{
  const item=image('private-draft')
  uploadApi.listImages.mockResolvedValue({items:[item],legacy_pending:false})
  uploadApi.fetchImage.mockResolvedValueOnce(makeBad())
  const {store}=await setup(true)
  expect(uploadApi.fetchImage).not.toHaveBeenCalled()
  await w.vm.$.setupState.choose(item.id);await flushPromises()
  expect(uploadApi.fetchImage).toHaveBeenCalledWith(item.id,expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
  expect(created).not.toHaveBeenCalled()
  expect(w.text()).toContain('原件读取失败')
  await w.vm.$.setupState.choose(item.id);await flushPromises()
  expect(created).toHaveBeenCalledTimes(1)
  store.setCurrentAccount('2');await flushPromises()
  expect(revoke).toHaveBeenCalledWith('blob:synthetic-authorized')
  expect(uploadApi.fetchImage).toHaveBeenCalledTimes(2)
})
it('旧公共路径或外部URL冒充活动关联时拒绝，不发送原件GET',async()=>{
  uploadApi.listImages.mockResolvedValue({items:[{...image(),image_url:'https://untrusted.invalid/image'}],legacy_pending:false})
  await setup()
  expect(uploadApi.fetchImage).not.toHaveBeenCalled()
  expect(created).not.toHaveBeenCalled()
  expect(w.text()).toContain('关联或原件读取失败')
})
it('历史归属未知不看不删旧路径，可上传真实新图且只GET活动关联核对',async()=>{
  uploadApi.listImages.mockResolvedValueOnce({items:[],legacy_pending:true})
  const item=image('new-known')
  uploadApi.uploadImage.mockImplementationOnce(async()=>{
    uploadApi.listImages.mockResolvedValue({items:[item],legacy_pending:true})
    return item
  })
  await setup()
  expect(w.text()).toContain('旧附件归属待核')
  expect(uploadApi.fetchImage).not.toHaveBeenCalled()
  await w.vm.$.setupState.handleUpload({file:new File(['synthetic'],'safe.png',{type:'image/png'})})
  await flushPromises()
  expect(uploadApi.uploadImage).toHaveBeenCalledTimes(1)
  expect(uploadApi.replaceImage).not.toHaveBeenCalled()
  expect(uploadApi.listImages).toHaveBeenCalledTimes(2)
  expect(uploadApi.fetchImage.mock.calls[0][0]).toBe(item.id)
})
it('撤关联请求失败不伪称已删；实际成功后只读回空关联',async()=>{
  const item=image()
  uploadApi.listImages.mockResolvedValue({items:[item],legacy_pending:false})
  await setup()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  uploadApi.deleteImage.mockRejectedValueOnce(new Error('断开连接'))
  await w.vm.$.setupState.handleRemove();await flushPromises()
  expect(uploadApi.deleteImage.mock.calls[0][0]).toBe(item.image_url)
  expect(w.vm.$.setupState.item.id).toBe(item.id)
  uploadApi.deleteImage.mockImplementationOnce(async()=>{
    uploadApi.listImages.mockResolvedValue({items:[],legacy_pending:false});return {}
  })
  await w.vm.$.setupState.handleRemove();await flushPromises()
  expect(w.vm.$.setupState.item).toBe(null)
  expect(uploadApi.deleteImage).toHaveBeenCalledTimes(2)
  confirm.mockRestore()
})
it('停用封存仍能读原件，不暴露写入口；旧草稿不得借新生命周期绑定',async()=>{
  const {store,scope}=await setup()
  const old=scope.capture()
  const draft={id:'old-draft',scopeKey:old.key,businessType:'expense'}
  store.setAccounts([{...accounts[0],lifecycle_state:'disabled',lifecycle_revision:2},accounts[1]])
  w.setProps({active:false});await flushPromises()
  w.setProps({active:true});await flushPromises()
  expect(w.text()).toContain('当前账套只读')
  expect(w.find('[data-testid="attachment-upload"]').exists()).toBe(false)
  expect(await bindDraftAfterSave(draft,'expense',77,scope,old)).toBe(false)
  expect(uploadApi.bindImage).not.toHaveBeenCalled()
})
it('私人草稿只有明确返回的真实原单ID才绑定，绑定后核对活动关联',async()=>{
  const {scope}=await setup()
  const current=scope.capture(),draft={id:'private-1',scopeKey:current.key,businessType:'expense'}
  const item=image('private-1')
  expect(await bindDraftAfterSave(draft,'expense',null,scope,current)).toBe(false)
  expect(uploadApi.bindImage).not.toHaveBeenCalled()
  uploadApi.bindImage.mockResolvedValueOnce(item)
  uploadApi.listImages.mockResolvedValue({items:[item],legacy_pending:false})
  expect(await bindDraftAfterSave(draft,'expense',77,scope,current)).toBe(true)
  expect(uploadApi.bindImage).toHaveBeenCalledTimes(1)
  expect(uploadApi.bindImage.mock.calls[0].slice(0,2)).toEqual(['private-1',{business_type:'expense',record_id:77}])
  expect(uploadApi.listImages.mock.calls.at(-1).slice(0,2)).toEqual(['expense',77])
})

it('私人草稿列表多份不默认猜第一张，明确选择或新暂存都不会自行绑定业务',async()=>{
  const pinia=createPinia();setActivePinia(pinia)
  const store=useAccountStore();store.instanceId='synthetic-loopback';store.setAccounts(accounts);store.setCurrentAccount('1')
  useAuthStore().username='synthetic-operator';useAuthStore().accessToken='fixture-only';useAuthStore().expiresAt=Date.now()+3600000
  const first=image('draft-a'),second=image('draft-b'),third=image('draft-c')
  uploadApi.listImages.mockResolvedValue({items:[first,second],legacy_pending:false})
  w=mount(DraftAttachmentPicker,{props:{businessType:'sale',active:true},global:{plugins:[pinia,ElementPlus]}})
  await flushPromises()
  expect(uploadApi.listImages.mock.calls[0].slice(0,2)).toEqual(['sale',0])
  expect(uploadApi.fetchImage).not.toHaveBeenCalled()
  expect(uploadApi.bindImage).not.toHaveBeenCalled()
  await w.vm.$.setupState.choose(second.id);await flushPromises()
  expect(w.emitted('update:modelValue').at(-1)[0]).toMatchObject({id:second.id,businessType:'sale'})
  expect(uploadApi.fetchImage.mock.calls[0][0]).toBe(second.id)
  uploadApi.uploadImage.mockImplementationOnce(async()=>{
    uploadApi.listImages.mockResolvedValue({items:[first,second,third],legacy_pending:false})
    return third
  })
  await w.vm.$.setupState.upload({file:new File(['fake'],'new.png',{type:'image/png'})})
  await flushPromises()
  expect(uploadApi.uploadImage.mock.calls[0].slice(1,3)).toEqual(['sale',0])
  expect(w.emitted('update:modelValue').at(-1)[0]).toMatchObject({id:third.id,businessType:'sale'})
  expect(uploadApi.bindImage).not.toHaveBeenCalled()
})


it.each([
 ['bind-id',{...image('other-id')},{items:[image('private-1')],legacy_pending:false}],
 ['bind-url',{...image('private-1'),image_url:'/uploads/wrong.png'},{items:[image('private-1')],legacy_pending:false}],
 ['bind-mime',{...image('private-1'),mime_type:'text/html'},{items:[image('private-1')],legacy_pending:false}],
 ['bind-filename',{...image('private-1'),filename:undefined},{items:[image('private-1')],legacy_pending:false}],
 ['list-root',image('private-1'),{data:[image('private-1')],legacy_pending:false}],
 ['list-id',image('private-1'),{items:[image('other-id')],legacy_pending:false}],
])('真实绑定回执/原单读取缺确切字段 %s：不能冒称已绑定',async(_label,bindReceipt,readReceipt)=>{
 const {scope}=await setup()
 const current=scope.capture(),draft={id:'private-1',scopeKey:current.key,businessType:'expense'}
 uploadApi.bindImage.mockResolvedValueOnce(bindReceipt)
 uploadApi.listImages.mockResolvedValueOnce(readReceipt)
 expect(await bindDraftAfterSave(draft,'expense',77,scope,current)).toBe(false)
 expect(uploadApi.bindImage).toHaveBeenCalledTimes(1)
 expect(uploadApi.bindImage.mock.calls[0].slice(0,2)).toEqual(['private-1',{business_type:'expense',record_id:77}])
 expect(uploadApi.listImages.mock.calls.at(-1).slice(0,2)).toEqual(['expense',77])
})
