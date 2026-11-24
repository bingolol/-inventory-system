<template>
  <div class="inv-stats">
    <div class="inv-stat-item">
      <span class="inv-stat-label">销项税额</span>
      <span class="inv-stat-value c-primary">{{ moneyText(outputTax) }}</span>
    </div>
    <div class="inv-stat-item">
      <span class="inv-stat-label">进项税额</span>
      <span class="inv-stat-value c-success">{{ moneyText(inputTax) }}</span>
    </div>
    <div class="inv-stat-item">
      <span class="inv-stat-label">应纳税额</span>
      <span class="inv-stat-value c-danger">{{ moneyText(taxPayable) }}</span>
    </div>
  </div>
</template>

<script setup>
import { formatMoney } from '../../utils/format'

defineProps({
  // null = 还没取到或缺证：显示「—」，不折成 0.00 冒充真实税额
  outputTax: { type: [Number, String], default: null },
  inputTax: { type: [Number, String], default: null },
  taxPayable: { type: [Number, String], default: null }
})

const moneyText = (value) => {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  return Number.isFinite(numeric) ? formatMoney(numeric) : '—'
}
</script>

<style scoped>
.inv-stats {
  display: flex;
  gap: 12px;
  margin-bottom: 20px;
}
.inv-stat-item {
  flex: 1;
  background: var(--bg-card);
  border: 1px solid var(--border-light);
  border-left: 4px solid var(--primary);
  border-radius: 12px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.inv-stat-label {
  font-size: 12px;
  color: var(--text-secondary);
  font-weight: 500;
  letter-spacing: 0.5px;
}
.inv-stat-value {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.5px;
}
</style>
