import {afterEach,beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import ElementPlus from 'element-plus'
import {createLedgerPinia} from '../support/ledger-pinia'
import {useAuthStore} from '../../src/stores/auth'
import AccountMembersPanel from '../../src/components/AccountMembersPanel.vue'
import DraftAttachmentPicker from '../../src/components/DraftAttachmentPicker.vue'
import ImageUpload from '../../src/components/ImageUpload.vue'
import membersApi from '../../src/api/accountMembers'
import imagesApi from '../../src/api/upload'

vi.mock('../../src/api/accountMembers',()=>({default:{
 listAccountMembers:vi.fn(),listMembershipCandidates:vi.fn(),grantAccountMember:vi.fn(),revokeAccountMember:vi.fn(),
}}))
vi.mock('../../src/api/upload',()=>({default:{
 listImages:vi.fn(),fetchImage:vi.fn(),uploadImage:vi.fn(),replaceImage:vi.fn(),deleteImage:vi.fn(),bindImage:vi.fn(),
}}))

const member={user_id:41,username:'合成既有成员',role:'user',created_at:'2026-09-10 10:00'}
const candidate={id:42,username:'合成待选成员',role:'user',is_active:true}
const descriptor={id:'synthetic-original-id',image_url:'/api/attachments/images/synthetic-original-id',filename:'合成图片.png',mime_type:'image/png'}
const remove=(row,field)=>Object.fromEntries(Object.entries(row).filter(([key])=>key!==field))
let wrapper
let createUrl,revokeUrl
beforeEach(()=>{
 localStorage.clear();vi.resetAllMocks()
 membersApi.listAccountMembers.mockResolvedValue([member])
 membersApi.listMembershipCandidates.mockResolvedValue({users:[candidate]})
 imagesApi.listImages.mockResolvedValue({items:[descriptor],legacy_pending:false})
 imagesApi.fetchImage.mockResolvedValue({data:new Blob(['synthetic'],{type:'image/png'})})
 createUrl=vi.spyOn(URL,'createObjectURL').mockReturnValue('blob:synthetic-review')
 revokeUrl=vi.spyOn(URL,'revokeObjectURL').mockImplementation(()=>{})
})
afterEach(()=>{
 wrapper?.unmount();wrapper=null;createUrl.mockRestore();revokeUrl.mockRestore()
})
async function page(component,props={}){
 const pinia=createLedgerPinia()
 useAuthStore(pinia).role='admin'
 wrapper=mount(component,{props,global:{plugins:[pinia,ElementPlus]}})
 await flushPromises()
 return wrapper.vm.$.setupState
}
describe('四个命名读入口：真实组件消费字段与未知状态',()=>{
 it('成员列表使用确切ID、用户名、角色、授予时间；无ID或错误用户名不是空成员名单',async()=>{
  const state=await page(AccountMembersPanel)
  expect(state.members).toEqual([member])
  expect(state.status).toBe('ready')
  expect(wrapper.text()).toContain(member.username)
  expect(wrapper.text()).toContain('普通用户')
  expect(wrapper.text()).toContain(member.created_at)
  for(const field of ['user_id','username']){
   membersApi.listAccountMembers.mockResolvedValue([remove(member,field)])
   await state.reload();await flushPromises()
   expect(state.status).toBe('error')
   expect(state.canWrite).toBe(false)
   expect(wrapper.text()).toContain('成员事实未核实')
  }
  expect(membersApi.grantAccountMember).not.toHaveBeenCalled()
  expect(membersApi.revokeAccountMember).not.toHaveBeenCalled()
 })
 it('候选实际ID、用户名、角色与启用状态；管理员、停用用户和缺失信封不可授予',async()=>{
  const state=await page(AccountMembersPanel)
  expect(state.candidatesReady).toBe(true)
  expect(state.eligible).toEqual([candidate])
  membersApi.listMembershipCandidates.mockResolvedValue({users:[{...candidate,role:'admin'}]})
  await state.reload()
  expect(state.eligible).toEqual([])
  membersApi.listMembershipCandidates.mockResolvedValue({users:[{...candidate,is_active:false}]})
  await state.reload()
  expect(state.eligible).toEqual([])
  for(const field of ['id','username']){
   membersApi.listMembershipCandidates.mockResolvedValue({users:[remove(candidate,field)]})
   await state.reload()
   expect(state.eligible).toEqual([])
  }
  membersApi.listMembershipCandidates.mockResolvedValue({invalid_users:[candidate]})
  await state.reload()
  expect(state.candidatesReady).toBe(false)
  expect(membersApi.grantAccountMember).not.toHaveBeenCalled()
 })
 it('私人草稿列表：四个活动描述字段缺任一或信封错误即不提供假草稿',async()=>{
  const state=await page(DraftAttachmentPicker,{active:true,businessType:'expense'})
  expect(state.items).toEqual([descriptor])
  expect(state.error).toBe('')
  expect(imagesApi.fetchImage).not.toHaveBeenCalled()
  for(const field of ['id','image_url','filename','mime_type']){
   imagesApi.listImages.mockResolvedValue({items:[remove(descriptor,field)],legacy_pending:false})
   expect(await state.reload()).toBe(false)
   expect(state.items).toEqual([])
   expect(state.error).toContain('读取待核')
  }
  imagesApi.listImages.mockResolvedValue({invalid_draft_items:[descriptor],legacy_pending:false})
  expect(await state.reload()).toBe(false)
  expect(state.items).toEqual([])
  expect(imagesApi.fetchImage).not.toHaveBeenCalled()
  expect(imagesApi.bindImage).not.toHaveBeenCalled()
 })
 it('正式附件列表须完整描述与明确历史归属布尔值，缺字段不读取假原件',async()=>{
  const state=await page(ImageUpload,{active:true,businessType:'expense',recordId:16})
  expect(state.item).toEqual(descriptor)
  expect(state.ready).toBe(true)
  expect(state.legacyPending).toBe(false)
  expect(imagesApi.fetchImage).toHaveBeenCalledWith(descriptor.id,expect.anything())
  imagesApi.fetchImage.mockClear()
  for(const field of ['id','image_url','filename','mime_type']){
   imagesApi.listImages.mockResolvedValue({items:[remove(descriptor,field)],legacy_pending:false})
   expect(await state.reload()).toBe(false)
   expect(state.item).toBeNull()
   expect(state.ready).toBe(false)
  }
  imagesApi.listImages.mockResolvedValue({items:[descriptor],invalid_legacy_flag:false})
  expect(await state.reload()).toBe(false)
  expect(state.ready).toBe(false)
  expect(imagesApi.fetchImage).not.toHaveBeenCalled()
  expect(imagesApi.uploadImage).not.toHaveBeenCalled()
 })
})
