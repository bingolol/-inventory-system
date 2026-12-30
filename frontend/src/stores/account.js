import { defineStore } from 'pinia'

export const useAccountStore = defineStore('account', {
  state: () => ({
    currentAccountId: localStorage.getItem('currentAccountId') || '',
    currentLedgerUid: localStorage.getItem('currentLedgerUid') || '',
    instanceId: localStorage.getItem('currentAccountInstanceId') || '',
    connectionError: '',
    accounts: [],
    // GT-D10：任意页面都可请求打开「账本设置」补录小微资格事实
    settingsRequested: 0
  }),

  getters: {
    currentAccount: (state) => {
      return state.accounts.find(a => String(a.id) === state.currentAccountId && a.ledger_uid === state.currentLedgerUid)
        || { id: state.currentAccountId }
    }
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
      this.currentAccountId = uid ? String(account.id) : ''
      this.currentLedgerUid = uid
      localStorage.setItem('currentAccountId', this.currentAccountId)
      localStorage.setItem('currentLedgerUid', uid)
    },
    setAccounts(list) {
      this.accounts = list
      if (!this.currentAccount.ledger_uid) this.setCurrentAccount('')
    },
    requestAccountSettings() {
      this.settingsRequested += 1
    }
  }
})
