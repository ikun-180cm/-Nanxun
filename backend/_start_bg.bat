@echo off
cd /d "%~dp0"
set "PYTHONPATH=%~dp0;%~dp0pylib"
set "IMPORT_LOCAL_OCR_LIB=%~dp0envs\_paddle_venv\Lib\site-packages"
if not exist runtime mkdir runtime
start "" /b "%~dp0envs\py312\pythonw.exe" -u serve.py 1> runtime\pw.out.log 2> runtime\pw.err.log
