<template>
  <div class="explanation-panel" data-testid="report-explanation-panel">
    <div class="ex-head">
      <div>
        <strong>说明草稿</strong>
        <span class="ex-help">可来自警告处理，也可在任意数字下钻中“复制到说明草稿”；确认后不可修改，只能新增修订；确认不改账，也不代表税务页面已接受。</span>
      </div>
    </div>

    <el-empty v-if="!explanations.length" description="当前属期还没有说明草稿；可在警告工作台或数字下钻中生成" />
    <el-table v-else :data="explanations" border size="small">
      <el-table-column label="状态" min-width="90" align="center">
        <template #default="{ row }">
          <span class="status-badge" :class="statusType(row.status)">{{ statusLabel(row.status) }}</span>
        </template>
      </el-table-column>
      <el-table-column prop="title" label="标题" min-width="220" show-overflow-tooltip />
      <el-table-column label="定位" min-width="170" show-overflow-tooltip>
        <template #default="{ row }">
          <span :title="row.target_key">{{ formatTargetKey(row.target_key) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="关联警告" min-width="160">
        <template #default="{ row }">
          <template v-if="warningOf(row.warning_id)">
            {{ warningOf(row.warning_id).row_code }} · {{ warningOf(row.warning_id).field_label }}
          </template>
          <span v-else class="ex-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column prop="revision" label="修订" min-width="70" align="center" />
      <el-table-column label="时间" min-width="180">
        <template #default="{ row }">
          <div>{{ formatDateTime(row.created_at) }}</div>
          <small v-if="row.confirmed_at" class="ex-muted">确认 {{ formatDateTime(row.confirmed_at) }}</small>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="250" fixed="right">
        <template #default="{ row }">
          <el-button link type="primary" size="small" :disabled="row.status !== 'draft'"
            @click="openEdit(row)">编辑</el-button>
          <el-button link type="success" size="small" :disabled="row.status !== 'draft'"
            @click="confirm(row)">确认</el-button>
          <el-button link type="warning" size="small" :disabled="row.status === 'archived'"
            @click="archive(row)">归档</el-button>
          <el-button link size="small" @click="copy(row)">复制正文</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="editVisible" title="编辑说明草稿" width="760px" destroy-on-close>
      <FlowGuidance title="先核对说明引用的报告期间与依据">
        这里编辑的是草稿。确认后只能新增修订，不改变账内金额或税务申报状态。
      </FlowGuidance>
      <el-form label-position="top">
        <el-form-item label="标题">
          <el-input v-model="editForm.title" maxlength="200" show-word-limit />
        </el-form-item>
        <el-form-item label="说明正文（纯文本；保存时同步为正文格式）">
          <el-input v-model="editForm.body_plain" type="textarea" :rows="15" maxlength="20000" />
        </el-form-item>
      </el-form>
      <p class="ex-help">当前修订 #{{ editRow?.revision }}；保存时带期望版本，防止覆盖其他人的修改。</p>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" :disabled="!editForm.title.trim()"
          @click="saveEdit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  archiveReportExplanation, confirmReportExplanation, updateReportExplanation,
} from '../api/reportFill'
import { formatDateTime } from '../utils/format'
import { handleError } from '../utils/errorHandler'
import { explanationStatusType, copyText, formatTargetKey, plainToMarkdown } from '../utils/reportFill'
import { useEnumsStore } from '../stores/enums'

const props = defineProps({
  explanations: { type: Array, default: () => [] },
  warnings: { type: Array, default: () => [] },
})
const emit = defineEmits(['changed'])

const editVisible = ref(false)
const editRow = ref(null)
const saving = ref(false)
const editOriginalPlain = ref('')
const editForm = reactive({ title: '', body_plain: '' })

const enums = useEnumsStore()
enums.fetchEnums()
const statusLabel = status => enums.getLabel('report_explanation_status', status)
const statusType = explanationStatusType
const warningOf = id => (props.warnings || []).find(warning => warning.id === id)

function openEdit(row) {
  editRow.value = row
  editForm.title = row.title
  editForm.body_plain = row.body_plain
  editOriginalPlain.value = row.body_plain
  editVisible.value = true
}

async function saveEdit() {
  if (!editRow.value) return
  saving.value = true
  try {
    await updateReportExplanation(editRow.value.id, {
      explanation_id: editRow.value.id,
      title: editForm.title,
      body_plain: editForm.body_plain,
      body_markdown: editForm.body_plain === editOriginalPlain.value
        ? editRow.value.body_markdown : plainToMarkdown(editForm.body_plain),
      expected_revision: editRow.value.revision,
    })
    ElMessage.success('说明草稿已保存')
    editVisible.value = false
    emit('changed')
  } catch (error) {
    handleError(error, { defaultMsg: '保存说明草稿失败' })
  } finally {
    saving.value = false
  }
}

async function confirm(row) {
  try {
    await ElMessageBox.confirm(
      [
        '确认后，本份说明不能再改。需要更正时，请新增修订。',
        '不会改变账务数字，也不会提交外部申报。',
      ].join('\n'),
      '确认说明草稿', { confirmButtonText: '确认', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await confirmReportExplanation(row.id, {
      explanation_id: row.id, expected_revision: row.revision,
    })
    ElMessage.success('说明草稿已确认')
    emit('changed')
  } catch (error) {
    handleError(error, { defaultMsg: '确认说明草稿失败' })
  }
}

async function archive(row) {
  try {
    await ElMessageBox.confirm('归档后，不再使用这份说明。\n原记录仍保留，不会删除。',
      '归档说明草稿', { confirmButtonText: '归档', cancelButtonText: '取消', type: 'warning' })
  } catch {
    return
  }
  try {
    await archiveReportExplanation(row.id, { explanation_id: row.id })
    ElMessage.success('已归档')
    emit('changed')
  } catch (error) {
    handleError(error, { defaultMsg: '归档说明草稿失败' })
  }
}

async function copy(row) {
  try {
    await copyText(row.body_plain)
    ElMessage.success('已复制说明正文')
  } catch (error) {
    handleError(error, { defaultMsg: '复制失败' })
  }
}
</script>

<style scoped>
.explanation-panel { padding: 4px 0; }
.ex-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 12px; }
.ex-help { color: var(--text-placeholder); font-size: 12px; line-height: 1.6; margin-left: 8px; }
.ex-muted { color: var(--text-placeholder); font-size: 12px; }
</style>
