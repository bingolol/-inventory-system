import api from './index'
export const getFixedAssets = (params,scope) => api.get('/fixed-assets', { ...scope,params })
export const createFixedAsset = (data) => api.post('/fixed-assets', data)
export const updateFixedAsset = (id, data) => api.put(`/fixed-assets/${id}`, data)
export const disposeFixedAsset = (id, disposalPrice, disposalDate,bankAccountId,scope) => api.post(`/fixed-assets/${id}/dispose`, null, { ...scope,params: { disposal_price: disposalPrice, disposal_date: disposalDate,...(bankAccountId!=null?{bank_account_id:bankAccountId}:{}) } })
export const depreciateFixedAsset = (id, period) => api.post(`/fixed-assets/${id}/depreciate`, null, { params: { period } })
export const batchDepreciateFixedAssets = (period) => api.post('/fixed-assets/batch-depreciate', null, { params: { period } })
export default {
  getFixedAssets, createFixedAsset, updateFixedAsset, disposeFixedAsset,
  depreciateFixedAsset, batchDepreciateFixedAssets,
}