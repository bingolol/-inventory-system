import { defineStore } from 'pinia'
import api from '../api/index'
import { useAccountStore } from './account'

const STORAGE_KEY_TOKEN = 'auth_access_token'
const STORAGE_KEY_REFRESH = 'auth_refresh_token'
const STORAGE_KEY_USERNAME = 'auth_username'
const STORAGE_KEY_ACCOUNT_ID = 'auth_account_id'
const STORAGE_KEY_EXPIRES = 'auth_expires_at'
const STORAGE_KEY_ROLE = 'auth_role'
const STORAGE_KEY_MUST_CHANGE = 'auth_must_change_password'

function _now() {
  return Date.now()
}

export const useAuthStore = defineStore('auth', {
  state: () => ({
    accessToken: localStorage.getItem(STORAGE_KEY_TOKEN) || '',
    refreshToken: localStorage.getItem(STORAGE_KEY_REFRESH) || '',
    username: localStorage.getItem(STORAGE_KEY_USERNAME) || '',
    accountId: parseInt(localStorage.getItem(STORAGE_KEY_ACCOUNT_ID) || '0'),
    expiresAt: parseInt(localStorage.getItem(STORAGE_KEY_EXPIRES) || '0'),
    role: localStorage.getItem(STORAGE_KEY_ROLE) || '',
    mustChangePassword: localStorage.getItem(STORAGE_KEY_MUST_CHANGE) === '1',
    sessionRevision: 0,
  }),

  getters: {
    isLoggedIn: (state) => !!state.accessToken && _now() < state.expiresAt,
    needsRefresh: (state) => !!state.refreshToken && !!state.accessToken && _now() >= state.expiresAt - 300000,
    isAdmin: (state) => state.role === 'admin',
  },

  actions: {
    _persist() {
      if (this.accessToken) {
        localStorage.setItem(STORAGE_KEY_TOKEN, this.accessToken)
        localStorage.setItem(STORAGE_KEY_REFRESH, this.refreshToken)
        localStorage.setItem(STORAGE_KEY_USERNAME, this.username)
        localStorage.setItem(STORAGE_KEY_ACCOUNT_ID, String(this.accountId))
        localStorage.setItem(STORAGE_KEY_EXPIRES, String(this.expiresAt))
        localStorage.setItem(STORAGE_KEY_ROLE, this.role)
        localStorage.setItem(STORAGE_KEY_MUST_CHANGE, this.mustChangePassword ? '1' : '0')
      }
    },

    _clearStorage() {
      localStorage.removeItem(STORAGE_KEY_TOKEN)
      localStorage.removeItem(STORAGE_KEY_REFRESH)
      localStorage.removeItem(STORAGE_KEY_USERNAME)
      localStorage.removeItem(STORAGE_KEY_ACCOUNT_ID)
      localStorage.removeItem(STORAGE_KEY_EXPIRES)
      localStorage.removeItem(STORAGE_KEY_ROLE)
      localStorage.removeItem(STORAGE_KEY_MUST_CHANGE)
    },

    _applyLoginData(data) {
      this.sessionRevision += 1
      useAccountStore().originalLedgerNotice = null
      this.accessToken = data.access_token
      this.refreshToken = data.refresh_token
      this.username = data.username
      this.accountId = data.account_id
      this.role = data.role || ''
      this.mustChangePassword = !!data.must_change_password
      this.expiresAt = _now() + (data.expires_in || 7200) * 1000
      this._persist()
    },

    async login(username, password) {
      const data = await api.post('/auth/login', { username, password })
      this._applyLoginData(data)
      return data
    },

    async autoLogin() {
      const data = await api.post('/auth/auto-login')
      this._applyLoginData(data)
      return data
    },

    async register(username, password, taxpayerType, urbanTaxRateTier) {
      const data = await api.post('/auth/register', {
        username,
        password,
        taxpayer_type: taxpayerType,
        urban_tax_rate_tier: urbanTaxRateTier,
      })
      this._applyLoginData(data)
      return data
    },

    async refresh() {
      if (!this.refreshToken) return false
      const session = this.sessionRevision
      try {
        const data = await api.post('/auth/refresh', { refresh_token: this.refreshToken }, { _boundAuthSession: session })
        this.accessToken = data.access_token
        // 刷新令牌每次轮换：旧值立即作废，必须存下新值
        if (data.refresh_token) this.refreshToken = data.refresh_token
        this.expiresAt = _now() + (data.expires_in || 7200) * 1000
        this._persist()
        return true
      } catch {
        if (session === this.sessionRevision) this.logout()
        return false
      }
    },

    async checkSession() {
      if (!this.accessToken) return false
      if (this.needsRefresh) {
        return await this.refresh()
      }
      if (!this.isLoggedIn) return false
      try {
        const me = await api.get('/auth/me')
        let changed = false
        if (me.role && me.role !== this.role) {
          this.role = me.role
          changed = true
        }
        if (!!me.must_change_password !== this.mustChangePassword) {
          this.mustChangePassword = !!me.must_change_password
          changed = true
        }
        if (changed) this._persist()
        return true
      } catch {
        return false
      }
    },

    async logout() {
      const session = this.sessionRevision
      try {
        await api.post('/auth/logout')
      } catch {
        // ignore logout errors
      }
      if (session === this.sessionRevision) this.clearSession()
    },

    clearSession() {
      this.sessionRevision += 1
      useAccountStore().originalLedgerNotice = null
      this.accessToken = ''
      this.refreshToken = ''
      this.username = ''
      this.accountId = 0
      this.expiresAt = 0
      this.role = ''
      this.mustChangePassword = false
      this._clearStorage()
    },
  },
})
