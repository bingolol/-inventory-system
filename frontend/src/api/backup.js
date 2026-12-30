import api from './index'

// 仅服务列表可用的归档文件名；不接受路径或任意URL。
export const validBackupFilename=filename=>typeof filename==='string'&&/^\d{4}-W\d{2}_(?:\d{6}|\d{8}_\d{6}_[a-f0-9]{32})\.zip$/.test(filename)
export const hotBackup = scope => api.post('/backup/hot',null,scope)
export const listBackups = scope => api.get('/backup/list',scope)
export const downloadBackupFile = (filename,scope) => {
  if(!validBackupFilename(filename))throw new Error('无效备份文件名')
  return api.get('/backup/download/'+encodeURIComponent(filename),{...scope,responseType:'blob'}).then(response=>response.data)
}

export default { hotBackup, listBackups, downloadBackupFile }
