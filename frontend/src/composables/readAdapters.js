import { createReadResource, DecodeError } from './readResource'
import {getActivePinia} from 'pinia'
import {watch,getCurrentScope,onScopeDispose} from 'vue'
import {createLedgerScope} from '../utils/ledgerScope'

/**
 * 取数资源的两个 Adapter（同一个 Interface）
 *
 * - `httpReadResource`：`request` 是现有 api 模块的函数调用（如 `() => productsApi.getAlerts()`），
 *   只负责发请求；结构解码与状态发布仍由 readResource 拥有。
 * - `createFakeReadResource`：按脚本喂「同一形状的原始响应」（成功值 / 抛错 / 挂起），
 *   供契约测试与本地演示使用。它不是测试替身专用玩具——形状与 HTTP Adapter 完全一致，
 *   所以「失败不等于空」「迟到响应丢弃」这类不变量在两种 Adapter 上被测的是同一段代码。
 */
export function httpReadResource({ request, decode, key, isEmpty, label }) {
  // All actual HTTP resources follow the proven view identity; standalone pure fixture
  // adapters have no active store and keep the same interface without a transport.
  const scope=getActivePinia()?createLedgerScope():null
  const resource=createReadResource({load:()=>{const binding=scope?.capture();if(scope&&!binding.verified)throw new DecodeError('当前账本与授权待核，不能读取业务');return request(binding?.api)},decode,
    key:()=>JSON.stringify([scope?.key()??null,key?key():null]),isEmpty,label})
  if(scope&&getCurrentScope()){
    const stop=watch(scope.key,()=>resource.invalidate(),{flush:'sync'})
    onScopeDispose(()=>{stop();resource.invalidate()})
  }
  return resource
}

/**
 * @param {object} options
 * @param {Array<any|Error|{pending: Promise<any>}>} options.script 每次 reload 依次消费一条
 * @param {(raw: any) => any} options.decode
 * @param {() => any} [options.key]
 * @param {(data: any) => boolean} [options.isEmpty]
 * @param {string} [options.label]
 */
export function createFakeReadResource({ script, decode, key, isEmpty, label }) {
  let cursor = 0
  return createReadResource({
    key,
    decode,
    isEmpty,
    label,
    load: () => {
      const step = script[Math.min(cursor, script.length - 1)]
      cursor += 1
      if (step instanceof Error) return Promise.reject(step)
      if (step && typeof step === 'object' && typeof step.pending?.then === 'function') {
        return step.pending
      }
      return Promise.resolve(step)
    },
  })
}

export { DecodeError }
