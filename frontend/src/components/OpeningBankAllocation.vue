<template>
  <section class="bank-allocation" :data-testid="testId">
    <div class="allocation-title">期初银行存款的实际账户分配</div>
    <p>只分配已存在的银行存款期初总额，不登记新收款。按原始银行依据填金额，不能用账户当前余额倒猜期初。</p>
    <p class="allocation-total">银行存款总额：{{ display(review.expected) }}；已填写：{{ display(review.allocated) }}</p>
    <el-alert v-if="status==='error'" title="银行账户读取失败，不能当作没有账户或直接保存" type="error" :closable="false">
      <el-button size="small" :disabled="disabled" @click="$emit('reload')">重新读取银行账户</el-button>
    </el-alert>
    <p v-else-if="status!=='success'">正在读取真实银行账户…</p>
    <template v-else-if="review.expected>0 && !accounts.length && allowPending">
      <el-alert title="尚无银行账户，此时仅能保留明确的期初总额待分户" type="warning" :closable="false" />
      <el-checkbox :model-value="pendingConfirmed" :disabled="disabled" @update:model-value="$emit('update:pendingConfirmed',$event)">
        确认先保存期初总额，建立实际银行账户后再明确分户；不重复生成期初凭证
      </el-checkbox>
    </template>
    <p v-else-if="review.expected>0 && !accounts.length">请先建立实际银行账户，再从此原期初分配。</p>
    <div v-else-if="accounts.length && (review.expected>0 || modelValue.length)">
      <div v-for="(row,i) in modelValue" :key="i" class="allocation-row">
        <el-select :model-value="row.bank_account_id" data-testid="opening-bank-account-select" :disabled="disabled"
          placeholder="选择实际银行账户" @update:model-value="change(i,'bank_account_id',$event)">
          <el-option v-for="bank in accounts" :key="bank.id" :value="bank.id"
            :label="bank.bank_name + '（' + String(bank.account_number || '').slice(-4) + '）'"
            :disabled="modelValue.some((item,index)=>index!==i && item.bank_account_id===bank.id)" />
        </el-select>
        <el-input-number :model-value="row.amount" :min="0" :precision="2" placeholder="实际期初金额"
          :disabled="disabled" controls-position="right" data-testid="opening-bank-allocation-amount"
          @update:model-value="change(i,'amount',$event)" />
        <el-button link type="danger" :disabled="disabled" @click="remove(i)">删除分配行</el-button>
      </div>
      <div class="allocation-controls">
        <el-button size="small" :disabled="disabled || modelValue.length>=accounts.length" @click="add">添加银行分配</el-button>
        <el-button v-if="accounts.length===1 && review.expected>0" size="small" :disabled="disabled" @click="allocateSingle">
          确认全部属于 {{ accounts[0].bank_name }}
        </el-button>
      </div>
    </div>
    <p v-if="review.reason" class="allocation-warning">{{ review.reason }}</p>
  </section>
</template>

<script setup>
import { computed } from 'vue'
import { bankAllocationReview, decimalCents } from '../utils/openingBankAllocation'
const props=defineProps({
  testId:{type:String,default:'opening-bank-allocation'},
  modelValue:{type:Array,default:()=>[]}, accounts:{type:Array,default:()=>[]},
  total:{default:0}, status:{type:String,default:'loading'}, allowPending:Boolean,
  pendingConfirmed:Boolean, disabled:Boolean,
})
const emit=defineEmits(['update:modelValue','update:pendingConfirmed','reload'])
const review=computed(()=>bankAllocationReview(props.total,props.modelValue,props.accounts,{
  readReady:props.status==='success',allowPending:props.allowPending,pendingConfirmed:props.pendingConfirmed,
}))
const display=value=>value==null?'待核':'¥'+decimalCents(value)
function change(index,key,value) {
  emit('update:modelValue',props.modelValue.map((row,i)=>i===index?{...row,[key]:value}:row))
}
function add() {
  emit('update:modelValue',[...props.modelValue,{bank_account_id:null,amount:null}])
}
function remove(index) {
  emit('update:modelValue',props.modelValue.filter((_,i)=>i!==index))
}
function allocateSingle() {
  if(props.accounts.length!==1 || review.value.expected<=0)return
  emit('update:modelValue',[{bank_account_id:props.accounts[0].id,amount:Number(decimalCents(review.value.expected))}])
}
</script>

<style scoped>
.bank-allocation{padding:12px;margin:12px 0 16px;border:1px solid var(--border-lighter);border-radius:8px;background:var(--bg-elevated)}
.allocation-title{font-weight:600;font-size:14px}
.bank-allocation p{font-size:12px;line-height:1.65;margin:6px 0;color:var(--text-secondary)}
.bank-allocation .allocation-total{font-weight:600;color:var(--text-primary)}
.allocation-row{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}
.allocation-row .el-select{min-width:220px;flex:1}
.allocation-controls{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}
.bank-allocation .allocation-warning{color:var(--warning)}
</style>
