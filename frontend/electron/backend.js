'use strict';
/*
 * 后端生命周期托管（桌面打包态用）。
 *
 * 前端所有请求走同源 /api，后端把 dist 挂在 '/' 上，所以 Electron 只要：
 *   1) 确保后端在 127.0.0.1:8000 跑着（没有就拉起）
 *   2) 让窗口加载 http://127.0.0.1:8000/
 * 前端代码一个字都不用改，也没有 file:// 下的 /api 协议问题。
 *
 * 路径全部相对推导，不写死盘符：
 *   - 开发态 backend  dir = <repo>/backend
 *   - 打包态 backend  dir = <app.getAppPath()>/backend（随包分发）
 * 可用环境变量覆盖：HEC_PYTHON / HEC_BACKEND_DIR / HEC_PORT。
 */
const { spawn } = require('node:child_process');
const http = require('node:http');
const path = require('node:path');
const fs = require('node:fs');
const { app } = require('electron');

const DEFAULT_PORT = 8000;

function port() {
  const p = Number(process.env.HEC_PORT || DEFAULT_PORT);
  return Number.isFinite(p) && p > 0 ? p : DEFAULT_PORT;
}

function backendDir() {
  if (process.env.HEC_BACKEND_DIR) return path.resolve(process.env.HEC_BACKEND_DIR);
  // 打包态：backend 由 extraResources 放到 resources/backend（在 asar 外，Python 能读）
  const appPath = app && app.getAppPath ? app.getAppPath() : path.join(__dirname, '..');
  const resources = process.resourcesPath || path.join(appPath, '..');
  const candidates = [
    path.join(resources, 'backend'),
    path.join(appPath, 'backend'),
    path.join(appPath, '..', 'backend'),
    path.join(__dirname, '..', '..', 'backend'),
  ];
  return candidates.find((d) => fs.existsSync(path.join(d, 'serve.py'))) || candidates[0];
}

function pythonBin() {
  if (process.env.HEC_PYTHON) return process.env.HEC_PYTHON;
  // 分发包内自带 CPU 版 Python 运行时（路线C）；找不到再退回系统 python。
  const resources = process.resourcesPath || '';
  const bundled = path.join(resources, 'python', 'python.exe');
  if (process.platform === 'win32' && fs.existsSync(bundled)) return bundled;
  return process.platform === 'win32' ? 'python' : 'python3';
}

/** 模型是否就绪：core 三件套都在 models/ 下才算。缺失时前端应显示下载引导。 */
function modelsReady() {
  const dir = path.join(backendDir(), 'models');
  const probes = [
    path.join(dir, 'bge-m3', 'config.json'),
    path.join(dir, 'emotion-structbert', 'config.json'),
    path.join(dir, 'models', 'AI-ModelScope--bge-reranker-v2-m3',
              'snapshots', 'master', 'config.json'),
  ];
  return probes.every((p) => fs.existsSync(p));
}

function healthUrl() {
  return `http://127.0.0.1:${port()}/api/health`;
}

function probe() {
  return new Promise((resolve) => {
    const req = http.get(healthUrl(), (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.setTimeout(1500, () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

async function waitReady(timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await probe()) return true;
    await new Promise((r) => setTimeout(r, 700));
  }
  return false;
}

let child = null;

async function ensure() {
  if (await probe()) return { ok: true, started: false, url: healthUrl() };
  const dir = backendDir();
  const script = path.join(dir, 'serve.py');
  if (!fs.existsSync(script)) {
    return { ok: false, error: `找不到后端入口：${script}`, url: healthUrl() };
  }
  // 桌面包必须显式走包内 SQLite：默认数据库是 MySQL（给服务器部署用），
  // 不设 HECS_DB_URL 时打包应用会去连本机 3306，注册/登录全 500。
  const dbPath = path.join(dir, 'db', 'app.db');
  const env = {
    ...process.env,
    PORT: String(port()),
    HOST: '127.0.0.1',
    HECS_DB_URL: process.env.HECS_DB_URL || ('sqlite:///' + dbPath.replace(/\\/g, '/')),
  };
  try {
    child = spawn(pythonBin(), ['-u', 'serve.py'], {
      cwd: dir,
      env,
      stdio: 'ignore',
      windowsHide: true,
      detached: process.platform !== 'win32',
    });
  } catch (exc) {
    return { ok: false, error: `拉起后端失败：${exc.message}`, url: healthUrl() };
  }
  const ready = await waitReady();
  if (!ready) {
    return { ok: false, error: '后端在 60 秒内没有就绪，请看 runtime/backend.log', url: healthUrl() };
  }
  return { ok: true, started: true, url: healthUrl() };
}

function stop() {
  // 走优雅关闭接口，让 serve.py 的退出看门狗收尾、落盘数据。
  try {
    const req = http.request(
      `http://127.0.0.1:${port()}/api/system/shutdown`,
      { method: 'POST', timeout: 3000 },
      () => {},
    );
    req.on('error', () => {});
    req.end();
  } catch { /* ignore */ }
  if (child && !child.killed) {
    setTimeout(() => { try { child.kill(); } catch { /* ignore */ } }, 4000).unref?.();
  }
  child = null;
}

module.exports = { ensure, stop, probe, port, backendDir, healthUrl, modelsReady, pythonBin };
