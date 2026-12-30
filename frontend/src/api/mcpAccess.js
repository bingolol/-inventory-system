import api from './index'
const validPairing=id=>typeof id==='string'&&/^[0-9a-f]{32}$/.test(id)
function path(id){
  if(!validPairing(id))throw new Error('配对标识无效')
  return '/mcp-access/'+id
}
export const listPairings=scope=>api.get('/mcp-access',scope)
export const requestPairing=(data,scope)=>api.post('/mcp-access',data,scope)
export const approvePairing=(id,code,scope)=>api.post(path(id)+'/approve',{code},scope)
export const revokePairing=(id,scope)=>api.delete(path(id),scope)
export default {listPairings,requestPairing,approvePairing,revokePairing}
