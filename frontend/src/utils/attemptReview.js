import {ElMessageBox} from 'element-plus'
// Confirm exactly the displayed server-held facts. No new key, rewritten payload or
// automatic reauthorization when session/membership changed.
export function canResolveAttempt(attempt,disposition){
  if(!attempt||attempt.state==='needs_review')return false
  if(['current','session_changed'].includes(attempt.scope_state))return true
  return attempt.scope_state==='lifecycle_changed'&&(
    (disposition==='discard_not_recorded'&&attempt.state==='reserved'&&attempt.can_discard_not_recorded===true)||
    (disposition==='acknowledge_recorded'&&attempt.state==='committed'))
}

export async function attemptReviewParameters(attempt,scopeIsCurrent,details,verb='继续原次操作',disposition){
  if(!attempt||!scopeIsCurrent()||attempt.state==='needs_review')return null
  const lifecycle=attempt.scope_state==='lifecycle_changed'
  if(lifecycle ? !canResolveAttempt(attempt,disposition) : !['current','session_changed'].includes(attempt.scope_state))return null
  const needs=lifecycle||attempt.requires_reauthorization===true||attempt.scope_state==='session_changed'
  if(!needs)return {}
  if(typeof attempt.review_fingerprint!=='string'||!attempt.review_fingerprint||!details?.length)return null
  try{
    await ElMessageBox.confirm([lifecycle?'账套生命周期已变化，旧执行批准已失效。':'已重新登录或授权发生变化，旧批准不会继承。',...details,
      lifecycle?'本次只处理原次控制记录并留痕，不执行旧原次，不删除真实原单或凭证。':'只对上述服务器保存的原次事实重新确认，不生成新请求。'].join('\n'),
      verb,{confirmButtonText:'重新确认原次',cancelButtonText:'取消',type:'warning'})
  }catch{return null}
  if(!scopeIsCurrent())return null
  return{reconfirm_original:true,review_fingerprint:attempt.review_fingerprint}
}
