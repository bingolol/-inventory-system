import {createPinia,setActivePinia} from 'pinia'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
// Genuine store state; only the server request in an isolated unit fixture is mocked.
export function fixtureLedger(pinia=createPinia()){
 setActivePinia(pinia)
 const store=useAccountStore(),auth=useAuthStore()
 store.bindInstance('isolated-unit-instance')
 const books=[{id:11,name:'合成甲账',ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'},
  {id:22,name:'合成乙账',ledger_uid:'b'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'}]
 store.setAccounts(books);store.setCurrentAccount(11)
 auth.username='合成登录';auth.role='admin';auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000
 return {pinia,store,auth,books}
}
