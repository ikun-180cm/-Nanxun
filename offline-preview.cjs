// Produce a portable visual review copy from Vite's compiled entry.
// 构建产物在 <app>/frontend/dist，输出 HTML 放在项目根；与从哪个目录启动无关。
const fs = require('node:fs')
const path = require('node:path')
const out = path.join(__dirname, 'frontend', 'dist')
let html = fs.readFileSync(path.join(out, 'index.html'), 'utf8')
html = html.replace(/<link[^>]+href="([^"]+\.css)"[^>]*>/g, (_, file) =>
  `<style>${fs.readFileSync(path.join(out, file), 'utf8')}</style>`)
html = html.replace(/<script[^>]+src="([^"]+\.js)"[^>]*><\/script>/g, (_, file) =>
  `<script type="module">${fs.readFileSync(path.join(out,file),'utf8').replace(/<\/script/gi,'<\\/script')}</script>`)
fs.writeFileSync(path.join(__dirname,'南熏集-一阶段预览.html'),html)
