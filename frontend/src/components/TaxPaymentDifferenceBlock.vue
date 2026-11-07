<template>
  <section class="paydiff-block" data-testid="tax-payment-differences">
    <p class="paydiff-note">
      申报、正式缴款与缴款登记三个金额各自保留来源和日期，允许暂时不一致；
      差额只展示来源，不自动补税、退税或抵减下期。
    </p>

    <el-table :data="rows" stripe v-loading="loading" empty-text="暂无申报或缴款记录">
      <el-table-column label="税种" width="100">
        <template #default="{ row }">{{ row.tax_type_label }}</template>
      </el-table-column>
      <el-table-column prop="period" label="税款所属期" width="110" />
      <el-table-column label="申报" width="100" align="right">
        <template #default="{ row }">
          <span :class="{ 'paydiff-unknown': row.declared_amount === null }">{{ displayOrUnknown(row.declared_amount) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="正式缴款" width="100" align="right">
        <template #default="{ row }">{{ displayOrUnknown(row.paid_amount) }}</template>
      </el-table-column>
      <el-table-column label="登记合计" width="100" align="right">
        <template #default="{ row }">{{ displayOrUnknown(row.registered_amount) }}</template>
      </el-table-column>
      <el-table-column label="差额（申报−实缴合计）" width="150" align="right">
        <template #default="{ row }">
          <span v-if="row.difference === null" class="paydiff-unknown">未知</span>
          <el-tag v-else-if="row.difference !== 0" type="warning" size="small">{{ displayOrUnknown(row.difference) }}</el-tag>
          <span v-else>{{ displayOrUnknown(row.difference) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="150">
        <template #default="{ row }">
          <el-tag :type="row.status === 'matched' ? 'success' : 'warning'" size="small">{{ row.status_label }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="来源与日期" min-width="280">
        <template #default="{ row }">
          <div class="paydiff-source">
            <div>申报：{{ declaredSourceText(row.declared_source) }}</div>
            <div>缴款：{{ paidSourceText(row.paid_source) }}</div>
            <div>登记：{{ registeredSourceText(row.registered_source) }}</div>
          </div>
        </template>
      </el-table-column>
    </el-table>

    <ul class="paydiff-notes">
      <li v-for="note in notes" :key="note">{{ note }}</li>
    </ul>
  </section>
</template>

<script setup>
// 税款缴款差异区块（#289）：三口径并列只展示，不调平、不改任何数字。
// 申报侧缺快照显示「未知」而不是 0；登记行保留双日期与待核标记。
import { ref, computed } from 'vue'
import { handleError } from '../utils/errorHandler'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { getPaymentDifferences } from '../api/taxDeclaration'
import {
  declaredSourceText, displayOrUnknown, paidSourceText, registeredSourceText,
} from '../utils/taxPayment'

const loading = ref(false)
const rows = ref([])
const notes = ref([])

const summary = computed(() => ({
  rows: rows.value.length,
  unmatched: rows.value.filter(row => row.status !== 'matched').length,
}))

const emit = defineEmits(['loaded'])
defineExpose({ summary })

const fetchData = async () => {
  loading.value = true
  try {
    const data = await getPaymentDifferences()
    rows.value = data?.rows || []
    notes.value = data?.notes || []
    emit('loaded', summary.value)
  } catch (e) { handleError(e, { defaultMsg: '加载缴款差异失败' }) }
  finally { loading.value = false }
}

useAccountAwareData(fetchData)
</script>

<style scoped>
.paydiff-note { color: var(--text-regular); font-size: 13px; line-height: 1.6; margin: 0 0 10px; }
.paydiff-unknown { color: var(--el-color-warning-dark-2); }
.paydiff-source { font-size: 12px; line-height: 1.7; color: var(--text-regular); }
.paydiff-notes { margin: 10px 0 0; padding-left: 20px; color: var(--text-placeholder); font-size: 12px; line-height: 1.8; }
</style>
