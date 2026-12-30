import api from './index'
function path(entry){if(!['sale_return','purchase_return','inventory_adjust'].includes(entry))throw new Error('未核实的业务原次入口');return '/business-attempts/'+entry}
function original(entry,id){if(!((Number.isInteger(id)&&id>0)||(typeof id==='string'&&/^[A-Za-z0-9_-]{1,128}$/.test(id))))throw new Error('未核实原次编号');return path(entry)+'/'+encodeURIComponent(String(id))}
export const readAttempt=(entry,scope)=>api.get(path(entry),scope)
export const prepareAttempt=(entry,facts,scope)=>api.post(path(entry),facts,scope)
export const executeAttempt=(entry,id,scope,review)=>api.post(original(entry,id)+'/execute',null,{...scope,params:review||{}})
export const finishAttempt=(entry,id,disposition,scope,review)=>api.delete(original(entry,id),{...scope,params:{disposition,...review}})
export default {readAttempt,prepareAttempt,executeAttempt,finishAttempt}
