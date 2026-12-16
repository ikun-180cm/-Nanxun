import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

// 后端地址：开发态一律走本机 8000，代理到 /api 下，
// 前端代码里只写 '/api/...'，打包成 Electron 时由主进程同源托管 dist 并转发同一前缀。
const BACKEND = process.env.HEC_BACKEND || 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [vue()],
  // 构建前清空 dist：避免旧 hash 的 JS/CSS 堆积（Vite 只会在 outDir=dist 内清理，
  // 不碰 backend 下的数据库/上传/向量库等真实数据）。
  build: { emptyOutDir: true },
  base: './', // 供 Electron 使用相对路径
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src')
    }
  },
  server: {
    host: '127.0.0.1',
    port: 5197,
    strictPort: true,
    proxy: {
      '/api': {
        target: BACKEND,
        changeOrigin: true,
        // 后端有 SSE（通话）、长轮询（采集进度）和文件上传，全部原样透传
        ws: true,
        proxyTimeout: 120000,
        timeout: 120000,
      },
      // 桌宠/采集的静态资源也挂在后端
      '/static': { target: BACKEND, changeOrigin: true },
      // 记忆海（旧系统的 3D 页）挂在后端 /sea 下
      '/sea': { target: BACKEND, changeOrigin: true },
    }
  }
})
