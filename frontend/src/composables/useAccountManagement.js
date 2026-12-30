import { ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import accountsApi from '../api/accounts'
import { handleError } from '../utils/errorHandler'
import {useAuthStore} from '../stores/auth'

/**
 * 账本管理 composable
 *
 * 封装账本的重建、重命名、删除逻辑，从 Layout.vue 提取。
 *
 * @param {Object} config
 * @param {Ref} config.accounts - 账本列表 ref
 * @param {Object} config.accountStore - useAccountStore() 实例
 * @param {Function} config.onAccountsChanged - 账本列表变更后的回调（如重新加载）
 */
export function useAccountManagement({ accounts, accountStore, onAccountsChanged }) {
  const auth=useAuthStore()
  function capture(account) {
    return {id:account.id,uid:account.ledger_uid,revision:account.lifecycle_revision,grant:account.membership_generation,selection:accountStore.selectionRevision,instance:accountStore.instanceId,
      session:auth.sessionRevision,api:{_boundAccountId:String(account.id),_boundLedgerUid:account.ledger_uid,
        _boundLedgerRevision:account.lifecycle_revision,_boundLedgerGrant:account.membership_generation,_boundInstanceId:accountStore.instanceId,_boundAuthSession:auth.sessionRevision}}
  }
  function current(target) {
    return target && target.instance===accountStore.instanceId && target.session===auth.sessionRevision &&
      target.uid===accountStore.currentLedgerUid && target.revision===accountStore.currentLedgerRevision && target.grant===accountStore.currentLedgerGrant&&target.selection===accountStore.selectionRevision&&
      accountStore.currentLedgerWritable
  }
  // ── 账本设置（名称 + 小型微利两项法定条件）──
  const renameDialogVisible = ref(false)
  const renameForm = ref({ name: '', employee_count: null, total_assets: null })
  const renameLoading = ref(false)
  let renameTarget = null

  const openRenameDialog = () => {
    const acc = accounts.value.find(a => a.id === Number(accountStore.currentAccountId))
    if (!acc) { ElMessage.warning('请先选择一个账本'); return }
    if(!accountStore.currentLedgerWritable){ElMessage.warning('当前账本只读或状态待核');return}
    renameTarget = capture(acc)
    renameForm.value.name = acc.name
    // GT-D10：存量账本补录入口；未采集保持 null，不代填 0
    renameForm.value.employee_count = acc.employee_count ?? null
    renameForm.value.total_assets = acc.total_assets ?? null
    renameDialogVisible.value = true
  }

  const handleRename = async () => {
    if (!current(renameTarget)) {
      ElMessage.warning('账本已切换，请重新打开账本设置。')
      renameDialogVisible.value = false
      return
    }
    const name = renameForm.value.name.trim()
    if (!name) { ElMessage.warning('账本名称不能为空'); return }
    renameLoading.value = true
    try {
      const payload = { name }
      if (renameForm.value.employee_count !== null && renameForm.value.employee_count !== '') {
        payload.employee_count = renameForm.value.employee_count
      }
      if (renameForm.value.total_assets !== null && renameForm.value.total_assets !== '') {
        payload.total_assets = renameForm.value.total_assets
      }
      const target=renameTarget
      await accountsApi.updateAccount(target.id,payload,target.uid,target.api)
      if(!current(target))return
      ElMessage.success('账本设置已更新')
      renameDialogVisible.value = false
      await onAccountsChanged()
    } catch (e) {
      handleError(e, { defaultMsg: '修改失败' })
    } finally {
      renameLoading.value = false
    }
  }

  // ── 新建 ──
  const createDialogVisible = ref(false)
  // urban_tax_rate_tier（城建税档次）自 T4 起必填、无声明层默认：档次取决于经营地，
  // 系统不能替用户选，所以留空并要求显式选择（见 handleCreate 的校验）。
  // 个体工商户的 income_tax_method 默认「未定」（unset），不按进货有无发票推断核定/查账；
  // vat_filing_cycle 是申报事实，留空要求经营者显式选择。
  const emptyCreateForm = () => ({
    name: '',
    type: 'company',
    taxpayer_type: 'small_scale',
    urban_tax_rate_tier: '',
    income_tax_method: 'unset',
    vat_filing_cycle: '',
    // GT-D10：小型微利两项法定条件，留空表示未采集（不享受小微优惠）
    employee_count: null,
    total_assets: null
  })
  const createForm = ref(emptyCreateForm())
  const createLoading = ref(false)
  let createSession=null

  const openCreateDialog = () => {
    createSession={instance:accountStore.instanceId,session:auth.sessionRevision}
    createForm.value = emptyCreateForm()
    createDialogVisible.value = true
  }

  const handleCreate = async () => {
    if(!createSession || createSession.instance!==accountStore.instanceId || createSession.session!==auth.sessionRevision)return
    const name = createForm.value.name.trim()
    if (!name) { ElMessage.warning('账本名称不能为空'); return }
    if (!createForm.value.urban_tax_rate_tier) { ElMessage.warning('请选择城建税档次'); return }
    const isIndividualBusiness = createForm.value.type === 'individual_business'
    if (isIndividualBusiness && !createForm.value.vat_filing_cycle) {
      ElMessage.warning('请选择增值税申报周期（按月或按季）')
      return
    }
    const payload = {
      name,
      type: createForm.value.type,
      taxpayer_type: createForm.value.taxpayer_type,
      urban_tax_rate_tier: createForm.value.urban_tax_rate_tier
    }
    if (isIndividualBusiness) {
      payload.income_tax_method = createForm.value.income_tax_method
      payload.vat_filing_cycle = createForm.value.vat_filing_cycle
    }
    // 小型微利条件：采集到就提交，未填不提交（后端保持 NULL，不按 0 处理）
    if (createForm.value.type !== 'personal') {
      if (createForm.value.employee_count !== null && createForm.value.employee_count !== '') {
        payload.employee_count = createForm.value.employee_count
      }
      if (createForm.value.total_assets !== null && createForm.value.total_assets !== '') {
        payload.total_assets = createForm.value.total_assets
      }
    }
    createLoading.value = true
    try {
      const bound=createSession
      const newAccount = await accountsApi.createAccount(payload,{_boundInstanceId:bound.instance,_boundAuthSession:bound.session})
      if(bound.instance!==accountStore.instanceId || bound.session!==auth.sessionRevision)return
      ElMessage.success('账本已创建')
      createDialogVisible.value = false
      await onAccountsChanged()
      accountStore.setCurrentAccount(newAccount.id)
    } catch (e) {
      handleError(e, { defaultMsg: '创建失败' })
    } finally {
      createLoading.value = false
    }
  }

  // 注销只是严格空账的永久退役；历史账必须封存，不物理删除。
  const openDeleteConfirm = () => {
    const acc=accounts.value.find(a=>a.id===Number(accountStore.currentAccountId))
    if(!acc||!auth.isAdmin||!accountStore.currentLedgerWritable){ElMessage.warning('请由管理员选择已核实启用账本');return}
    const target=capture(acc)
    ElMessageBox.prompt(
      '永久注销空账「'+acc.name+'」？仅服务器核实严格空账时执行；保留永久身份、编码和原审计，不可恢复或重新启用。有实际业务请使用封存。请写明注销原因。',
      '永久注销空账',{confirmButtonText:'确认永久注销',cancelButtonText:'取消',type:'warning',confirmButtonClass:'el-button--danger',
        inputValidator:value=>Boolean(String(value||'').trim())&&String(value).trim().length<=160||'请填写1至160字真实注销原因'}
    ).then(async ({value})=>{
      if(!current(target)||!auth.isAdmin)return
      const reason=String(value||'').trim()
      if(!reason||reason.length>160)return
      try{
        const result=await accountsApi.deleteAccount(acc.id,acc.ledger_uid,target.api,{confirm_retirement:true,reason})
        if(!current(target))return
        const refreshed=await onAccountsChanged()
        if(target.instance!==accountStore.instanceId||target.session!==auth.sessionRevision)return
        if(result?.retired===true&&result.account_id===acc.id&&refreshed&&!accountStore.accounts.some(row=>row.ledger_uid===target.uid)){
          ElMessage.success('已核实空账永久注销，不可恢复。')
        }else ElMessage.warning('注销结果待重新核实，请读取真实账本清单，不要重复申请。')
      }catch(e){if(current(target))handleError(e,{defaultMsg:'空账注销被拒或结果待核；有历史业务应封存'})}
    }).catch(()=>{})
  }

  return {
    renameDialogVisible, renameForm, renameLoading, openRenameDialog, handleRename,
    createDialogVisible, createForm, createLoading, openCreateDialog, handleCreate,
    openDeleteConfirm
  }
}
