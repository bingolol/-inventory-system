import api from './index'
import accountsApi from './accounts'
import exportApi from './export'
import uploadApi from './upload'
import backupApi from './backup'

// Public version-specific enum contract. The store owns scoped, decoded results.
export const getEnums=()=>api.get('/enums')

export const getLogs = (params) => api.get('/logs', { params })

export const getReconciliations = (params) => api.get('/reconciliations', { params })
export const getReconciliationDetail = (params) => api.get('/reconciliations/detail', { params })

export { getAccounts, updateAccount, createAccount, deleteAccount } from './accounts'
export { getExportUrl, exportFile, exportProductsBatch } from './export'
export { uploadImage, replaceImage, deleteImage } from './upload'
export { hotBackup, listBackups, downloadBackupFile } from './backup'

export default {
  getEnums, getLogs, getReconciliations, getReconciliationDetail,
  ...accountsApi, ...exportApi, ...uploadApi, ...backupApi
}
