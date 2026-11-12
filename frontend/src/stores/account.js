import { defineStore } from 'pinia'

export const useAccountStore = defineStore('account', {
  state: () => ({
    currentAccountId: localStorage.getItem('currentAccountId') || '',
    instanceId: localStorage.getItem('currentAccountInstanceId') || '',
    connectionError: '',
    accounts: [],
    // GT-D10：任意页面都可请求打开「账本设置」补录小微资格事实
    settingsRequested: 0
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
    },
    requestAccountSettings() {
      this.settingsRequested += 1
    }
  }
})
