import api, { baseURL } from './index'
import {createLedgerScope} from '../utils/ledgerScope'

export const getExportUrl = (type, format = 'excel', params = {}) => {
  const query = new URLSearchParams({ format, ...params }).toString()
  return `${baseURL}/export/${type}?${query}`
}

/**
 * 通用导出下载（blob → 文件）
 */
export const downloadBlob = (blob, fallbackName, format, disposition) => {
  if(!(blob instanceof Blob)||!blob.size||/json|html/i.test(blob.type))throw new Error('下载文件尚未核实为合法导出内容')
  let filename = fallbackName
  if (disposition) {
    const match = disposition.match(/filename\*=UTF-8''(.+)/i)
    if (match) filename = decodeURIComponent(match[1])
    // Do not use a path from a response as a browser download path.
    if(!filename||/[\\/\x00-\x1f]/.test(filename))filename=fallbackName
  }
  let mime = 'application/octet-stream'
  if (format === 'csv') {
    mime = 'text/csv'
  } else if (filename.endsWith('.xls')) {
    mime = 'application/vnd.ms-excel'
  } else if (filename.endsWith('.xlsx')) {
    mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
  }
  const url = window.URL.createObjectURL(new Blob([blob], { type: mime }))
  const link = document.createElement('a')
  link.href = url
  link.setAttribute('download', filename)
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  setTimeout(()=>window.URL.revokeObjectURL(url),1000)
}

export const exportFile = async (type, format = 'excel', params = {},binding) => {
  const authority=createLedgerScope(),scope=binding||authority.capture()
  if(!scope.verified||!authority.same(scope))return false
  const res = await api.get(`/export/${type}`, {
    ...scope.api,params: { format, ...params },
    responseType: 'blob'
  })
  if(!authority.same(scope))return false
  const disposition = res.headers['content-disposition']
  downloadBlob(res.data, `${type}.${format === 'csv' ? 'csv' : 'xlsx'}`, format, disposition)
  return true
}

export const exportProductsBatch = async (productIds, format = 'excel',binding) => {
  const authority=createLedgerScope(),scope=binding||authority.capture()
  if(!scope.verified||!authority.same(scope))return false
  const res = await api.get('/export/products-batch', {
    ...scope.api,params: { product_ids: productIds.join(','), format },
    responseType: 'blob'
  })
  if(!authority.same(scope))return false
  const ext = format === 'csv' ? 'csv' : 'xlsx'
  downloadBlob(res.data, `库存商品导出_${productIds.length}条.${ext}`, format, null)
  return true
}

const reportForm = (reportType, date, template, fingerprint) => {
  const form = new FormData()
  form.append('report_type', reportType)
  form.append('date', date)
  form.append('template', template)
  if (fingerprint) form.append('expected_fingerprint', fingerprint)
  return form
}

export const previewCWBBTemplate = (reportType, date, template,scope) => api.post('/export/cwbb-xqykjzz/preview', reportForm(reportType, date, template),scope)

export const exportCWBBXQYKJZZ = async (reportType, date, template, fingerprint,scope) => {
  try {
    return await api.post('/export/cwbb-xqykjzz', reportForm(reportType, date, template, fingerprint), { ...scope,responseType: 'blob' })
  } catch (error) {
    if (error.response?.data instanceof Blob) {
      try { error.response.data = JSON.parse(await error.response.data.text()) } catch { /* 保留统一错误处理器的默认提示 */ }
    }
    throw error
  }
}

export default { getExportUrl, exportFile, exportProductsBatch, exportCWBBXQYKJZZ, previewCWBBTemplate }
