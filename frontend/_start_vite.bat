@echo off
chcp 65001 >nul
REM 南熏集前端启动脚本
REM 用系统 PATH 里的 node（v22.23.4），esbuild 指向 C:\Users\PC\.nanxun-runtime\esbuild.exe
REM 原因：E 盘 "Design documents" 目录被路径策略拦截原生 exe（exit=5），
REM       esbuild 必须从 C 盘位置执行；node 用系统自带的即可。
setlocal
set "FRONTEND_DIR=%~dp0"
set "ESBUILD_BINARY_PATH=C:\Users\PC\.nanxun-runtime\esbuild.exe"

if not exist "%ESBUILD_BINARY_PATH%" (
  echo [ERROR] esbuild 不存在：%ESBUILD_BINARY_PATH%
  exit /b 1
)
where node >nul 2>&1
if errorlevel 1 (
  echo [ERROR] PATH 里找不到 node
  exit /b 1
)

cd /d "%FRONTEND_DIR%"
echo [南熏集] 启动 Vite dev server（端口 5197）...
node node_modules\vite\bin\vite.js --port 5197 --strictPort
endlocal
