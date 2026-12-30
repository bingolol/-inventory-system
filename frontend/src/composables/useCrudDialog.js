import { ref,watch,getCurrentScope,onScopeDispose } from 'vue'
import {createLedgerScope} from '../utils/ledgerScope'
import { ElMessage } from 'element-plus'
import { handleError } from '../utils/errorHandler'

/**
 * 通用 CRUD 弹窗 composable（全站新增/编辑弹窗统一骨架）
 *
 * 统一封装 dialogVisible / editingId / form / 校验 / 提交防重 / 成功提示 / 关闭刷新。
 * 校验统一走 el-form :rules + formRef.validate()，配合表单控件的 prop 属性
 * 可接通后端 error.action=user_input 的字段级错误定位。
 *
 * @param {Object} config
 * @param {Object} config.api - { create: (data)=>, update: (id, data)=> }
 * @param {Function} config.createEmptyForm - () => 表单初始对象（reset 用）
 * @param {Object} [config.rules={}] - el-form 校验规则
 * @param {Function} [config.mapEdit] - (row) => 表单对象；缺省为 {...createEmptyForm(), ...row}
 * @param {Function} [config.beforeSubmit] - (form) => payload 提交前变换（如类型转换）
 * @param {string|Function} [config.createText='保存成功'] / [config.editText='修改成功']
 * @param {Function} [config.onSuccess] - 保存成功回调，(editingId, payload) => void
 */
export function useCrudDialog(config) {
  const {
    api,
    createEmptyForm,
    rules = {},
    mapEdit,
    beforeSubmit,
    createText = '保存成功',
    editText = '修改成功',
    onError,
    onSuccess
  } = config

  const dialogVisible = ref(false)
  const editingId = ref(null)
  const form = ref(createEmptyForm())
  const formRef = ref(null)
  const submitting = ref(false)
  const authority=createLedgerScope()
  let original=null,alive=true
  const valid=scope=>alive&&scope?.verified&&scope.writable&&authority.same(scope)&&dialogVisible.value&&original===scope
  const stop=watch(authority.key,()=>{original=null;dialogVisible.value=false},{flush:'sync'})
  if(getCurrentScope())onScopeDispose(()=>{alive=false;original=null;stop()})

  function openCreate() {
    const scope=authority.capture()
    if(!scope.verified||!scope.writable){ElMessage.warning('当前账本与写入权限待核，不能新建');return}
    original=scope
    editingId.value = null
    form.value = createEmptyForm()
    formRef.value?.clearValidate?.()
    dialogVisible.value = true
  }

  function openEdit(row) {
    const scope=authority.capture()
    if(!scope.verified||!scope.writable){ElMessage.warning('当前账本与写入权限待核，不能编辑');return}
    original=scope
    editingId.value = row.id
    form.value = mapEdit ? mapEdit(row) : { ...createEmptyForm(), ...row }
    formRef.value?.clearValidate?.()
    dialogVisible.value = true
  }

  async function save() {
    const scope=original
    if (submitting.value||!valid(scope)) return
    if (formRef.value) {
      const valid = await formRef.value.validate().then(() => true).catch(() => false)
      if (!valid || submitting.value) return
    }
    if(!valid(scope))return
    submitting.value = true
    try {
      const payload = beforeSubmit ? beforeSubmit(form.value) : form.value
      const editing = editingId.value
      const result = editing ? await api.update(editing, payload,scope.api,scope) : await api.create(payload,scope.api,scope)
      if(!valid(scope))return
      dialogVisible.value=false
      let readback
      try{readback=await onSuccess?.(editing,payload)}catch{readback=false}
      if(!authority.same(scope)||!alive)return
      if(readback===false)ElMessage.warning('业务请求已返回，但实际列表读取失败。请核对原单，不要重复保存。')
      else if(readback===true)ElMessage.success(editing?editText:(typeof createText==='function'?createText(result):createText))
      else ElMessage.info('保存请求已返回，请在原记录中核对实际结果。')
    } catch (e) {
      // 用户在重名确认框点取消：静默返回，不把取消当成错误提示
      if (!authority.same(scope)||!alive||e?.cancelled || onError?.(e)) return
      handleError(e, { defaultMsg: '保存失败' })
    } finally {
      submitting.value = false
    }
  }

  return {
    dialogVisible,
    editingId,
    form,
    formRef,
    submitting,
    rules,
    openCreate,
    openEdit,
    save
  }
}
