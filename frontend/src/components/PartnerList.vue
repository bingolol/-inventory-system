<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">{{ title }}</span>
          <el-button type="primary" @click="openCreate"><el-icon><Plus /></el-icon> {{ addLabel }}</el-button>
        </div>
      </template>
      <FilterBar :hint="`先在本账本按名称查已有${partnerLabel}。需要核对欠款时去往来管理，不要在联系资料里补金额。`" @search="onSearch" @reset="onReset">
        <el-input v-model="keyword" :placeholder="searchPlaceholder" clearable style="width:220px" @clear="onSearch" @keyup.enter="onSearch">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
      </FilterBar>
      <el-table :data="list" stripe style="width:100%">
        <el-table-column prop="name" :label="nameLabel" min-width="140" />
        <el-table-column prop="contact" label="联系人" min-width="120" />
        <el-table-column prop="phone" label="电话" min-width="140" />
        <el-table-column prop="address" label="地址" min-width="180" />
        <el-table-column prop="notes" label="备注" min-width="120" />
        <el-table-column label="操作" width="140" fixed="right">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-popconfirm :title="deletionReview(row)" :width="308" popper-class="decision-review-popper"
              confirm-button-text="删除资料" cancel-button-text="保留资料" @confirm="handleDelete(row.id)">
              <template #reference><el-button size="small" link type="danger">删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <div class="pagination-bar">
        <el-pagination v-model:current-page="pagination.page.value" v-model:page-size="pagination.pageSize.value" :total="pagination.total.value" :page-sizes="[10,20,50,100]" layout="total, sizes, prev, pager, next" @current-change="pagination.onCurrentChange" @size-change="pagination.onSizeChange" />
      </div>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="editingId ? editTitle : addTitle" width="500px" destroy-on-close>
      <FlowGuidance data-testid="partner-master-next" :title="editingId ? '只更正联系资料' : '先确定不是账本里的同名对象'">
        名称和联系方式用于后续识别。保存这里不会录订单、欠款或收付款。
      </FlowGuidance>
      <el-form :model="form" :rules="rules" ref="formRef" label-width="0">
        <FormGroup title="联系信息" color="primary">
          <FormField label="名称" label-width="70px" prop="name"><el-input v-model="form.name" /></FormField>
          <FormField label="联系人" label-width="70px"><el-input v-model="form.contact" /></FormField>
          <FormField label="电话" label-width="70px"><el-input v-model="form.phone" /></FormField>
          <FormField label="地址" label-width="70px"><el-input v-model="form.address" /></FormField>
          <FormField label="备注" label-width="70px"><el-input v-model="form.notes" type="textarea" :rows="2" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus, Search } from '@element-plus/icons-vue'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { usePagination } from '../composables/usePagination'
import { useCrudDialog } from '../composables/useCrudDialog'
import { handleError } from '../api/index'
import { createPartnerWithConfirm } from '../utils/partnerConfirm'
import FilterBar from './FilterBar.vue'
import FormGroup from './FormGroup.vue'
import FormField from './FormField.vue'

const props = defineProps({
  title: { type: String, required: true },
  searchPlaceholder: { type: String, default: '搜索名称' },
  nameLabel: { type: String, default: '名称' },
  addLabel: { type: String, default: '新增' },
  addTitle: { type: String, default: '新增' },
  editTitle: { type: String, default: '编辑' },
  partnerLabel: { type: String, default: '记录' },
  api: { type: Object, required: true }
})
function deletionReview(row) {
  return [
    `${props.partnerLabel}：${row.name}`,
    '正在删除往来资料。若只是名称或联系方式不对，请返回编辑。',
  ].join('\n')
}


const list = ref([])
const keyword = ref('')

const pagination = usePagination({ defaultPageSize: 20, onPageChange: loadData })

const {
  dialogVisible,
  editingId,
  form,
  formRef,
  submitting,
  rules,
  openCreate,
  openEdit,
  save
} = useCrudDialog({
  api: {
    // 重名走「409 提示 + 用户确认后二次提交」，confirm_duplicate_name 由包装层显式传值
    create: (data,config,snapshot) => createPartnerWithConfirm(props.api.create, data, props.partnerLabel,snapshot),
    update: (id, data,scope) => props.api.update(id, data,scope)
  },
  createEmptyForm: () => ({ name: '', contact: '', phone: '', address: '', notes: '' }),
  rules: { name: [{ required: true, message: '请输入名称', trigger: 'blur' }] },
  onSuccess: () => loadData()
})

async function loadData() {
  try {
    const params = { page: pagination.page.value, page_size: pagination.pageSize.value }
    if (keyword.value) params.search = keyword.value
    const res = await props.api.getList(params)
    pagination.total.value = res.total
    list.value = res.items
  } catch (e) { handleError(e, { defaultMsg: '加载伙伴列表失败，请检查网络连接' }) }
}

function onSearch() {
  pagination.resetPage()
  loadData()
}

function onReset() {
  keyword.value = ''
  pagination.resetPage()
  loadData()
}

const handleDelete = async (id) => {
  try {
    await props.api.delete(id)
    ElMessage.success('已删除')
    loadData()
  } catch (e) { handleError(e, { defaultMsg: '删除失败，请检查该伙伴是否已被其他单据引用' }) }
}

useAccountAwareData(loadData)
</script>
