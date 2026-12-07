import { createApp } from 'vue'
import App from './App.vue'
import MonitorApp from './components/MonitorApp.vue'
import DigestApp from './components/DigestApp.vue'
import './style.css'

// 无 vue-router：按路径挂载对应页面（Vite dev 与 Nginx 均有 SPA 路径回退）。
const path = window.location.pathname.replace(/\/+$/, '')
createApp(path === '/monitor' ? MonitorApp : path === '/digest' ? DigestApp : App).mount('#app')
