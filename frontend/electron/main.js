'use strict';
const { app, BrowserWindow, ipcMain, dialog } = require('electron');
const path = require('node:path');
const backend = require('./backend');

let win = null;

function createWindow(url) {
  win = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1280,
    minHeight: 800,
    frame: false,
    backgroundColor: '#f6f1e9',
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webSecurity: true,
    },
  });

  if (app.isPackaged) {
    // 打包态：后端同源提供页面 + API（前端 BASE='/api' 不用改，也没有 file:// 协议问题）
    win.loadURL(`http://127.0.0.1:${backend.port()}/`);
  } else {
    // 开发模式：加载 Vite 本地服务
    win.loadURL('http://127.0.0.1:5197');
    // 可选：打开开发者工具
    // win.webContents.openDevTools();
  }
  win.once('ready-to-show', () => win.show());
  win.on('closed', () => { win = null; });
}

app.whenReady().then(async () => {
  if (app.isPackaged) {
    const r = await backend.ensure();
    if (!r.ok) {
      dialog.showErrorBox('南熏集 · 后端没起来', r.error || '后端启动失败');
      app.quit();
      return;
    }
  }
  createWindow();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});

app.on('before-quit', () => {
  if (app.isPackaged) backend.stop();
});

ipcMain.handle('app:info', () => ({
  appVersion: app.getVersion(),
  electron: process.versions.electron,
  chrome: process.versions.chrome,
  node: process.versions.node,
  platform: process.platform,
  isolated: true,
  backendUrl: backend.healthUrl(),
  packed: app.isPackaged,
  // 分发版模型就绪状态：false 时前端应提示首次下载核心模型
  modelsReady: backend.modelsReady(),
}));

ipcMain.on('win:minimize', () => win && win.minimize());
ipcMain.on('win:maximize', () => {
  if (!win) return;
  win.isMaximized() ? win.unmaximize() : win.maximize();
});
ipcMain.on('win:close', () => win && win.close());
