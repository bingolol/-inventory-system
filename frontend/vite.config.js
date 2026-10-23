import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { loadIsolatedRuntime } from './tests/support/isolated-runtime.js'
import path from 'node:path'

const isolatedRuntime = loadIsolatedRuntime({ required: false })

export default defineConfig({
  plugins: [vue()],
  cacheDir: isolatedRuntime ? path.join(isolatedRuntime.workspace, 'vite-cache') : undefined,
  server: {
    host: '0.0.0.0',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: isolatedRuntime?.backend_url || process.env.E2E_BACKEND_URL || 'http://localhost:8000',
        changeOrigin: true
      }
    }
  },
  test: {
    environment: 'happy-dom',
    include: ['tests/unit/**/*.test.js', 'tests/unit/**/*.spec.js'],
    coverage: {
      reporter: ['text', 'json', 'html'],
      include: ['src/utils/**/*.js', 'src/composables/**/*.js', 'src/stores/**/*.js']
    }
  }
})
