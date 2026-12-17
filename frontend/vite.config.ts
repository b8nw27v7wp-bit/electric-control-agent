import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vitest/config'

const BACKEND_ORIGIN = 'http://127.0.0.1:8080'

export default defineConfig({
  plugins: [vue()],
  base: '/static/',
  build: {
    outDir: fileURLToPath(new URL('../src/switchboard/web', import.meta.url)),
    emptyOutDir: true,
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': {
        target: BACKEND_ORIGIN,
        changeOrigin: true,
        configure(proxy) {
          // 后端按「同源/监听端口」校验 Origin 防 CSRF；Vite 开发服务器在 5173，
          // 代理必须把 Origin/Referer 改写为后端实际源，否则所有 POST（如 /api/chat）
          // 都会被 403「跨站请求被拒绝」。仅本地开发代理生效，生产由 serve 同源托管。
          proxy.on('proxyReq', (proxyReq) => {
            proxyReq.setHeader('origin', BACKEND_ORIGIN)
            proxyReq.setHeader('referer', `${BACKEND_ORIGIN}/`)
          })
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    include: ['tests/**/*.test.ts'],
    clearMocks: true,
  },
})
