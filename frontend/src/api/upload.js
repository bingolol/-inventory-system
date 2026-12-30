import api from './index'

function imageForm(formData,businessType,recordId) {
  formData.append('business_type',businessType)
  formData.append('record_id',String(recordId))
  return formData
}
export const listImages = (businessType, recordId, scope) =>
  api.get('/attachments/images',{...scope,params:{business_type:businessType,record_id:recordId}})
export const fetchImage = (id, scope) =>
  api.get('/attachments/images/' + encodeURIComponent(id),{...scope,responseType:'blob'})
export const uploadImage = (formData,businessType,recordId,scope) =>
  api.post('/upload/image',imageForm(formData,businessType,recordId),{
    ...scope,headers:{'Content-Type':'multipart/form-data'},timeout:30000,
  })
export const replaceImage = (formData,businessType,recordId,oldImageUrl,scope) => {
  imageForm(formData,businessType,recordId)
  formData.append('old_image_url',oldImageUrl)
  return api.put('/upload/image',formData,{...scope,headers:{'Content-Type':'multipart/form-data'},timeout:30000})
}
export const deleteImage = (imageUrl,scope) => api.delete('/upload/image',{...scope,params:{image_url:imageUrl}})
export const bindImage = (id,data,scope) => api.post('/attachments/images/' + encodeURIComponent(id) + '/bind',data,scope)
export default {listImages,fetchImage,uploadImage,replaceImage,deleteImage,bindImage}
