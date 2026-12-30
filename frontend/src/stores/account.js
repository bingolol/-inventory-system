import { defineStore } from 'pinia'

export const validLedgerRevision = value => Number.isInteger(value) && value > 0
export const validLedgerGrant=value=>typeof value==='string'&&(value==='workspace_admin'||/^[0-9a-f]{32}$/.test(value))
export const knownLedgerState = value => ['active','disabled','archived'].includes(value)
function revisionOf(account) { return validLedgerRevision(account?.lifecycle_revision) ? account.lifecycle_revision : null }
function grantOf(account){return validLedgerGrant(account?.membership_generation)?account.membership_generation:null}
function stateOf(account) { return knownLedgerState(account?.lifecycle_state) ? account.lifecycle_state : 'unknown' }

export const useAccountStore = defineStore('account', {
  state: () => ({
    currentAccountId: localStorage.getItem('currentAccountId') || '',
    currentLedgerUid: localStorage.getItem('currentLedgerUid') || '',
    instanceId: localStorage.getItem('currentAccountInstanceId') || '',
    connectionError: '',
    // 不从本地缓存追认生命周期；先用服务端发现核实时点与代际。
    confirmedLedgerRevision: null,
    confirmedLedgerGrant:null,
    confirmedLedgerState: 'unknown',
    selectionRevision: 0,
    originalLedgerNotice: null,
    accounts: [],
    // GT-D10：任意页面都可请求打开「账本设置」补录小微资格事实
    settingsRequested: 0
  }),

  getters: {
    currentAccount: (state) => {
      return state.accounts.find(a => String(a.id) === state.currentAccountId && a.ledger_uid === state.currentLedgerUid)
        || { id: state.currentAccountId }
    },
    currentLedgerRevision: (state) => state.confirmedLedgerRevision,
    currentLedgerGrant:(state)=>state.confirmedLedgerGrant,
    currentLedgerState: (state) => state.confirmedLedgerState,
    currentLedgerWritable: (state) => state.confirmedLedgerState==='active' && validLedgerRevision(state.confirmedLedgerRevision) && validLedgerGrant(state.confirmedLedgerGrant)
  },

  actions: {
    bindInstance(instanceId) {
      if (this.instanceId !== instanceId) {
        this.setCurrentAccount('')
        this.accounts = []
        this.instanceId = instanceId
        localStorage.setItem('currentAccountInstanceId', instanceId)
      }
    },
    setCurrentAccount(id) {
      const account = this.accounts.find(item => String(item.id) === String(id))
      const uid = account?.ledger_uid || ''
      const nextId = uid ? String(account.id) : ''
      const revision=revisionOf(account), lifecycle=stateOf(account),grant=grantOf(account)
      if (this.currentAccountId !== nextId || this.currentLedgerUid !== uid ||
          this.confirmedLedgerRevision !== revision || this.confirmedLedgerState !== lifecycle || this.confirmedLedgerGrant!==grant) this.selectionRevision += 1
      this.currentAccountId = nextId
      this.currentLedgerUid = uid
      this.confirmedLedgerRevision=revision
      this.confirmedLedgerGrant=grant
      this.confirmedLedgerState=lifecycle
      localStorage.setItem('currentAccountId', this.currentAccountId)
      localStorage.setItem('currentLedgerUid', uid)
    },
    setAccounts(list) {
      this.accounts = list
      // UID 不一致不能按旧数字 ID 自动追认新账；同账生命周期更新也要销毁旧页面一代。
      if (!this.currentAccount.ledger_uid) this.setCurrentAccount('')
      else this.setCurrentAccount(this.currentAccountId)
    },
    markLedgerAuthorityStale(uid, revision,grant) {
      if(!uid)return
      this.accounts=this.accounts.map(account=> account.ledger_uid===uid &&
        (revision==null || account.lifecycle_revision===revision) && (grant==null||account.membership_generation===grant)
        ? {...account,lifecycle_revision:null,lifecycle_state:'unknown',membership_generation:null} : account)
      if(this.currentLedgerUid===uid)this.setCurrentAccount(this.currentAccountId)
    },
    requestAccountSettings() {
      this.settingsRequested += 1
    }
  }
})
