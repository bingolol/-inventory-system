<template>
  <div class="tax-version-history" data-testid="tax-version-history">
    <p>原申报记录保持可查，不覆盖、不删除。这里只核对本地保存的实际回执，不能代替税务机关申报或缴款。</p>
    <el-table :data="rows" row-key="id" empty-text="已核实本属期尚无申报事实">
      <el-table-column label="事实版本" width="110"><template #default="{row}">#{{ row.id }} <el-tag :type="row.is_current?'success':'info'" size="small">{{ row.is_current?'活动':'历史' }}</el-tag></template></el-table-column>
      <el-table-column label="原实际申报日" min-width="120"><template #default="{row}">{{ taxDay(row.declared_at)||'待核' }}</template></el-table-column>
      <el-table-column v-if="kind==='vat'" label="实际增值税 / 建议" min-width="160"><template #default="{row}">{{ taxFactText(row.declared_vat_l1) }} / {{ taxFactText(row.vat_payable_l1) }}</template></el-table-column>
      <el-table-column v-else-if="kind==='surcharge'" label="增值税原版本及三项" min-width="210"><template #default="{row}">VAT #{{ taxFactText(row.vat_declaration_id) }}<br/>城建 {{ taxFactText(row.urban_construction_tax_l1) }}；教育 {{ taxFactText(row.education_surcharge_l1) }}；地方 {{ taxFactText(row.local_education_surcharge_l1) }}</template></el-table-column>
      <el-table-column v-else label="实际企业所得税事实" min-width="205"><template #default="{row}">累计预缴 {{ taxFactText(row.declared_prepaid_cumulative_l1) }}；补（退）{{ taxFactText(row.tax_supplement_l1) }}；实际应纳 {{ taxFactText(row.actual_tax_payable_l1) }}；减免 {{ taxFactText(row.reduction_amount_l1) }}；特定业务 {{ taxFactText(row.special_business_prepaid_l1) }}</template></el-table-column>
      <el-table-column label="依据 / 更正原因" min-width="180"><template #default="{row}">{{ taxFactText(row.source_evidence) }}<br/><span v-if="row.supersedes_id">更正 #{{row.supersedes_id}}：{{taxFactText(row.revision_reason)}}</span></template></el-table-column>
    </el-table>
  </div>
</template>
<script setup>
import {taxFactText,taxDay} from '../composables/useTaxVersionScope'
defineProps({kind:{type:String,required:true},rows:{type:Array,required:true}})
</script>
