import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发态经 Vite 代理访问本地 Go API；生产由 Nginx 同源转发。
export default defineConfig({
  plugins: [vue()],
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8091',
      '/healthz': 'http://127.0.0.1:8091',
    },
  },
})
