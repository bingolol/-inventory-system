import { defineStore } from 'pinia'

export const useAccountStore = defineStore('account', {
  state: () => ({
    currentAccountId: localStorage.getItem('currentAccountId') || '',
    instanceId: localStorage.getItem('currentAccountInstanceId') || '',
    connectionError: '',
    accounts: []
  }),

  getters: {
    currentAccount: (state) => {
      return state.accounts.find(a => String(a.id) === state.currentAccountId) || { id: state.currentAccountId }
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
      const sid = String(id)
      this.currentAccountId = sid
      localStorage.setItem('currentAccountId', sid)
    },
    setAccounts(list) {
      this.accounts = list
    }
  }
})
