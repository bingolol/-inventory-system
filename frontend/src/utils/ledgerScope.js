import {useAccountStore,validLedgerGrant,validLedgerRevision} from '../stores/account'
import {useAuthStore} from '../stores/auth'

// Page-level snapshot. All new workflows carry exactly the same live ledger identity,
// member authorization generation, lifecycle and browser login. This is NOT a credential;
// the server independently validates the authenticated principal and write transaction.
export function createLedgerScope(){
  const account=useAccountStore(),auth=useAuthStore()
  const key=()=>JSON.stringify([account.instanceId,account.currentAccountId,account.currentLedgerUid,
    account.currentLedgerRevision,account.currentLedgerGrant,account.currentLedgerState,account.selectionRevision,auth.sessionRevision,auth.username])
  const capture=()=>({
    key:key(),
    verified:Boolean(account.instanceId&&account.currentAccountId&&account.currentLedgerUid&&
      validLedgerRevision(account.currentLedgerRevision)&&validLedgerGrant(account.currentLedgerGrant)&&auth.isLoggedIn),
    writable:account.currentLedgerWritable&&auth.isLoggedIn,
    api:{_boundInstanceId:account.instanceId,_boundAccountId:String(account.currentAccountId),_boundLedgerUid:account.currentLedgerUid,
      _boundLedgerRevision:account.currentLedgerRevision,_boundLedgerGrant:account.currentLedgerGrant,_boundAuthSession:auth.sessionRevision},
  })
  const same=snapshot=>snapshot!=null&&snapshot.key===key()
  return{key,capture,same,account,auth}
}
