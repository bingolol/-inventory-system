import {ElMessageBox} from 'element-plus'
// Confirm exactly the displayed server-held facts. No new key, rewritten payload or
// automatic reauthorization when session/membership changed.
export async function attemptReviewParameters(attempt,scopeIsCurrent,details,verb='继续原次操作'){
  if(!attempt||!scopeIsCurrent()||!['current','session_changed'].includes(attempt.scope_state)||attempt.state==='needs_review')return null
  const needs=attempt.requires_reauthorization===true||attempt.scope_state==='session_changed'
  if(!needs)return {}
  if(typeof attempt.review_fingerprint!=='string'||!attempt.review_fingerprint||!details?.length)return null
  try{
    await ElMessageBox.confirm(['已重新登录或授权发生变化，旧批准不会继承。',...details,'只对上述服务器保存的原次事实重新确认，不生成新请求。'].join('\n'),
      verb,{confirmButtonText:'重新确认原次',cancelButtonText:'取消',type:'warning'})
  }catch{return null}
  if(!scopeIsCurrent())return null
  return{reconfirm_original:true,review_fingerprint:attempt.review_fingerprint}
}
