/**
 * 界面提示是用户当前会话的默认上下文，不是入账事实或批准。
 * 仅当前真实已选且启用的账本允许上报；短窗/同名重登不能继承旧上下文。
 */
import api from '../api'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'

let lastSent=null,pending=null,latest=null,timer=null
function binding(){
  const account=useAccountStore(),auth=useAuthStore()
  if(!auth.isLoggedIn||!account.currentLedgerWritable||!account.currentLedgerUid||!account.instanceId)return null
  const headers={_boundAccountId:account.currentAccountId,_boundLedgerUid:account.currentLedgerUid,
    _boundLedgerRevision:account.currentLedgerRevision,_boundLedgerGrant:account.currentLedgerGrant,_boundInstanceId:account.instanceId,_boundAuthSession:auth.sessionRevision}
  return {headers,key:JSON.stringify([headers,account.selectionRevision])}
}
function clearPending(){if(timer)clearTimeout(timer);timer=null;pending=null}

export function reportUiContext({route,title,period}={}){
  const scope=binding()
  if(!scope){clearPending();latest=null;return}
  const payload={account_id:Number(scope.headers._boundAccountId),route:route||'',page_title:title||'',period:period||''}
  if(!Number.isInteger(payload.account_id)||payload.account_id<=0){clearPending();return}
  const next={scope,payload,key:JSON.stringify([scope.key,payload])}
  latest=next
  if(next.key===lastSent?.key){clearPending();return}
  clearPending()
  pending=next
  timer=setTimeout(async()=>{
    timer=null
    const job=pending;pending=null
    if(!job||binding()?.key!==job.scope.key)return
    try{
      await api.post('/ui-context',job.payload,job.scope.headers)
      // 迟到成功仅可更新本会话同账本的已发送标记，不跨会话复用。
      if(binding()?.key===job.scope.key&&latest?.key===job.key)lastSent=job
    }catch{/* 可选元数据，不影响用户业务，不自动重发 */}
  },300)
}

export function reportPeriod(period){
  const scope=binding()
  if(!scope){clearPending();latest=null;return}
  // 期间变动继承本次选择中已经观测到的页面，不能偷用旧账套/旧会话上报。
  const current=latest?.scope.key===scope.key?latest.payload:null
  if(!current?.route)return
  reportUiContext({route:current.route,title:current.page_title,period:period||''})
}
