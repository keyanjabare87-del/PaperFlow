import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 开发环境统一走 Vite 代理：浏览器请求 /api/v1/* → FastAPI。
// 默认 8600；可用 PF_PROXY_TARGET 指向别的实例（例如并行验证用的 8601），
// 这样不需要为了联调去停掉用户正在运行的后端。
// 生产环境由同源反向代理提供 /api，前端不硬编码后端地址。
const proxyTarget = process.env.PF_PROXY_TARGET?.trim() || 'http://127.0.0.1:8600'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: proxyTarget,
        changeOrigin: true,
      },
    },
  },
  preview: {
    port: 4173,
    strictPort: true,
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
          antd: ['antd', '@ant-design/icons'],
          data: ['@tanstack/react-query', 'axios', 'react-markdown', 'remark-gfm'],
        },
      },
    },
  },
})
