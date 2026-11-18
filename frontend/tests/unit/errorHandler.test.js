import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('element-plus', () => ({
  ElMessage: { error: vi.fn(), warning: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}))

import { ElMessage } from 'element-plus'
import axios from 'axios'
import { parseError, handleError, isResultUnknown } from '../../src/utils/errorHandler'

beforeEach(() => {
  vi.clearAllMocks()
})

describe('parseError', () => {
  it('parses new error format', () => {
    const error = {
      response: {
        status: 422,
        data: {
          error: {
            code: 'VALIDATION_ERROR',
            message: '名称不能为空',
            action: 'user_input',
            action_data: {},
            data: { field: 'name' },
            ai_instruction: 'STOP_RETRYING'
          }
        }
      }
    }
    const result = parseError(error)
    expect(result.code).toBe('VALIDATION_ERROR')
    expect(result.message).toBe('名称不能为空')
    expect(result.action).toBe('user_input')
    expect(result.status).toBe(422)
  })

  it('parses old detail format (string)', () => {
    const error = {
      response: {
        status: 400,
        data: { detail: '参数错误' }
      }
    }
    const result = parseError(error)
    expect(result.message).toBe('参数错误')
    expect(result.action).toBe('none')
  })

  it('parses old detail format (array)', () => {
    const error = {
      response: {
        status: 422,
        data: {
          detail: [
            { loc: ['body', 'name'], msg: '字段必填' },
            { loc: ['body', 'price'], msg: '必须大于0' }
          ]
        }
      }
    }
    const result = parseError(error)
    expect(result.message).toContain('body.name')
    expect(result.message).toContain('字段必填')
  })

  it('handles network error', () => {
    const error = { config: { url: '/api/products' }, response: undefined, message: 'Network Error' }
    const result = parseError(error)
    expect(result.code).toBe('NETWORK_ERROR')
    expect(result.action).toBe('none')
    expect(result.status).toBe(0)
  })

  it('handles unknown error', () => {
    const error = { response: { status: 500, data: {} } }
    const result = parseError(error)
    expect(result.code).toBe('UNKNOWN')
  })
})

describe('parseError 错误分类', () => {
  it('超时归为 TIMEOUT，文案不是「网络连接失败」', () => {
    const result = parseError({ code: 'ECONNABORTED', message: 'timeout of 30000ms exceeded', config: { url: '/api/month-close' } })
    expect(result.code).toBe('TIMEOUT')
    expect(result.message).toContain('请求超时')
    expect(result.message).not.toContain('网络连接失败')
    expect(result.action).toBe('none')
  })

  it('取消返回取消标记，不归为网络错误', () => {
    const error = { code: 'ERR_CANCELED', name: 'CanceledError', message: 'canceled', config: { url: '/api/products' } }
    const result = parseError(error)
    expect(result.code).toBe('CANCELLED')
    expect(result.cancelled).toBe(true)
    expect(result.code).not.toBe('NETWORK_ERROR')
  })

  it('无 config 的本地错误不冒充网络错误', () => {
    const result = parseError(new TypeError("Cannot read properties of undefined (reading 'id')"))
    expect(result.code).toBe('UNKNOWN_ERROR')
    expect(result.code).not.toBe('NETWORK_ERROR')
  })

  it('取消不弹 toast：handleError 静默返回', () => {
    const error = { code: 'ERR_CANCELED', name: 'CanceledError', message: 'canceled', config: { url: '/api/products' } }
    const result = handleError(error)
    expect(result.code).toBe('CANCELLED')
    expect(ElMessage.error).not.toHaveBeenCalled()
  })
})

describe('isResultUnknown 结果未知判定（T2.7）', () => {
  it('主动取消不是结果未知：请求没有到达后端，不存在「可能已入账」', () => {
    expect(isResultUnknown(new axios.CanceledError('canceled'))).toBe(false)
    expect(isResultUnknown({ __CANCEL__: true, message: 'canceled' })).toBe(false)
  })

  it('无 response（断网/超时/连接被重置）是结果未知', () => {
    expect(isResultUnknown({ config: { url: '/api/x' }, message: 'Network Error' })).toBe(true)
    expect(isResultUnknown({ code: 'ECONNABORTED', message: 'timeout of 30000ms exceeded', config: {} })).toBe(true)
    expect(isResultUnknown({ message: 'socket hang up' })).toBe(true)
  })

  it('5xx 是结果未知：请求可能已到后端并生效', () => {
    expect(isResultUnknown({ response: { status: 500 } })).toBe(true)
    expect(isResultUnknown({ response: { status: 502 } })).toBe(true)
    expect(isResultUnknown({ response: { status: 503 } })).toBe(true)
  })

  it('4xx 有明确业务原因，是已知失败不是结果未知', () => {
    expect(isResultUnknown({ response: { status: 400, data: {} } })).toBe(false)
    expect(isResultUnknown({ response: { status: 404, data: {} } })).toBe(false)
    expect(isResultUnknown({ response: { status: 422, data: {} } })).toBe(false)
  })
})
