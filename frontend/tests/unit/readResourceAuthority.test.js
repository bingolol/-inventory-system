import {describe,it,expect,vi} from 'vitest'
import {effectScope} from 'vue'
import {fixtureLedger} from './ledgerScopeFixture'
import {httpReadResource} from '../../src/composables/readAdapters'
import {decodePage} from '../../src/composables/readResource'
describe('HTTP read actual authority and late-response invalidation',()=>{
 it('same numeric account but renewed member grant must clear old data and drop an old response',async()=>{
  localStorage.clear();const {store,books}=fixtureLedger();const watcher=effectScope()
  let finish
  const request=vi.fn().mockReturnValueOnce(Promise.resolve({items:[{id:1}],total:1})).mockImplementationOnce(()=>new Promise(resolve=>{finish=resolve}))
  const resource=watcher.run(()=>httpReadResource({request,decode:decodePage}))
  try{
   expect(await resource.reload()).toBe(true);expect(resource.data.value.items).toEqual([{id:1}])
   const pending=resource.reload();expect(resource.data.value).toBeNull()
   store.setAccounts([{...books[0],membership_generation:'c'.repeat(32)},books[1]])
   expect(resource.data.value).toBeNull();finish({items:[{id:999}],total:1})
   expect(await pending).toBe(false);expect(resource.data.value).toBeNull();expect(resource.status.value).not.toBe('success')
   expect(request.mock.calls[1][0]._boundLedgerGrant).toBe('workspace_admin')
  }finally{watcher.stop()}
 })
 it('no verified authorization: no dispatch, not a normal empty list',async()=>{
  localStorage.clear();const {store}=fixtureLedger();store.setCurrentAccount('')
  const request=vi.fn();const watcher=effectScope()
  try{const resource=watcher.run(()=>httpReadResource({request,decode:decodePage}));expect(await resource.reload()).toBe(false);expect(resource.empty.value).toBe(false);expect(request).not.toHaveBeenCalled()}finally{watcher.stop()}
 })
})
