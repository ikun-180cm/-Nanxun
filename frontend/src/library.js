import { reactive, watch } from 'vue'

const key = 'nanxun.library.v1'
const blank = () => ({ accounts: [], failures: 0, lockedUntil: 0, last: '' })
export const proofMode = ['dedication','chat'].includes(new URLSearchParams(location.search).get('proof'))
export const shelf = reactive(proofMode ? blank() : JSON.parse(localStorage.getItem(key) || 'null') || blank())
if (!proofMode) watch(shelf, () => localStorage.setItem(key, JSON.stringify(shelf)), { deep: true, flush: 'sync' })
export const draft = () => ({ personaId: '', name: '', prompt: '', contact: '', lines: '', audio: '', file: '', scores: [0,0,0,0], pet: '', picture: '', mod: '', relation: 'friend', gender: 'female' })
export function volume(name) {
  return { name, settings: {}, draft: draft(), people: [], bin: [], reached: 2, initiated: false, firstId: '', sleeve: Math.floor(Math.random()*3) }
}
export async function digest(text, salt) {
  const material = await crypto.subtle.importKey('raw', new TextEncoder().encode(text), 'PBKDF2', false, ['deriveBits'])
  const bytes = await crypto.subtle.deriveBits({name:'PBKDF2', salt:new TextEncoder().encode(salt), iterations:120000, hash:'SHA-256'}, material, 256)
  return Array.from(new Uint8Array(bytes), n=>n.toString(16).padStart(2,'0')).join('')
}
export function prune(book) {
  const kept = book.bin.filter(p => Date.now() - p.deleted < 3*86400000)
  if (kept.length !== book.bin.length) book.bin = kept
}
/** 导出：后端整库备份 + 本机书页状态，合成一个能离线读懂的 JSON。 */
export async function exportBook(book) {
  const { people, bin, settings, draft, name } = book
  const local = { version: 1, name, settings, people, bin, draft }
  let server = null
  try {
    const tk = localStorage.getItem('nanxun.token')
    const res = await fetch('/api/system/backup', { headers: tk ? { Authorization: `Bearer ${tk}` } : {} })
    if (res.ok) server = await res.json()
  } catch { /* 离线也能导出本机书页 */ }
  const payload = {
    exported_at: new Date().toISOString(),
    local,
    server,
    note: server ? 'server 为账号在小艺这边的全部数据；local 为本机书页与草稿。' : '未能连接本地服务，仅导出本机书页状态。',
  }
  const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' }))
  const a = document.createElement('a')
  a.href = url
  a.download = `南熏集-藏书备份-${new Date().toISOString().slice(0, 10)}.json`
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 1500)
  return { server: !!server, counts: server?.counts || null }
}
