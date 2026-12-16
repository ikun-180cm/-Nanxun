; 南熏集 · 安装向导资源勾选 + 安装阶段同步下载（分发路线C）
; 三个单选：核心模型 / 核心+语音 / 暂不下载
; 勾选后，安装文件复制完成时用包内精简Python同步下载所选模型
; 下载完才进入"完成"页

!ifndef BUILD_UNINSTALLER

!include LogicLib.nsh
!include nsDialogs.nsh

Var Dialog
Var RadCore
Var RadFull
Var RadNone
Var DownloadPref

; ---- 勾选页：创建控件 ----
Function fnResourcePage
  nsDialogs::Create 1018
  Pop $Dialog
  ${If} $Dialog == error
    Abort
  ${EndIf}

  ${NSD_CreateLabel} 0 0 100% 24u "选择要安装的模型资源"
  Pop $0
  ${NSD_CreateLabel} 0 26u 100% 48u "模型约 4.5GB，将在安装完成后自动下载。也可选「暂不下载」，稍后在应用内手动安装。"
  Pop $0

  ${NSD_CreateRadioButton} 10u 80u 100% 14u "核心模型（检索+精排+情绪，约 4.5GB）— 推荐"
  Pop $RadCore
  ${NSD_CreateRadioButton} 10u 100u 100% 14u "核心 + 语音包（再加语音识别/合成，约 5.7GB）"
  Pop $RadFull
  ${NSD_CreateRadioButton} 10u 120u 100% 14u "暂不下载（进入应用后再手动下载）"
  Pop $RadNone

  ${NSD_Check} $RadCore
  nsDialogs::Show
FunctionEnd

; ---- 勾选页：离开时记录选择 ----
Function fnResourcePageLeave
  ${NSD_GetState} $RadFull $0
  ${If} $0 == ${BST_CHECKED}
    StrCpy $DownloadPref "full"
  ${Else}
    ${NSD_GetState} $RadNone $0
    ${If} $0 == ${BST_CHECKED}
      StrCpy $DownloadPref "none"
    ${Else}
      StrCpy $DownloadPref "core"
    ${EndIf}
  ${EndIf}
FunctionEnd

; ---- 安装文件写完后：同步下载 ----
!macro customInstall
  ; 记录偏好（供应用首次启动核对）
  CreateDirectory "$INSTDIR\resources\backend\runtime"
  FileOpen $9 "$INSTDIR\resources\backend\runtime\download_pref.json" w
  ${If} $DownloadPref == "full"
    FileWrite $9 '{"tier": "full", "status": "installing"}'
  ${ElseIf} $DownloadPref == "none"
    FileWrite $9 '{"tier": "none", "status": "skipped"}'
  ${Else}
    FileWrite $9 '{"tier": "core", "status": "installing"}'
  ${EndIf}
  FileClose $9

  ; 「暂不下载」或静默安装（无UI）就跳过下载
  ${If} $DownloadPref == "none"
    Goto done_download
  ${EndIf}
  ${If} ${Silent}
    ; 静默安装不阻塞在下载上，写 core+pending 交给应用首次启动兜底
    StrCpy $8 "core"
    FileOpen $9 "$INSTDIR\resources\backend\runtime\download_pref.json" w
    FileWrite $9 '{"tier": "core", "status": "pending"}'
    FileClose $9
    Goto done_download
  ${EndIf}

  ; 包内精简Python + 下载脚本
  ; $INSTDIR\resources\python\python.exe  $INSTDIR\resources\backend\tools\fetch_models.py
  ${If} $DownloadPref == "full"
    StrCpy $8 "full"
  ${Else}
    StrCpy $8 "core"
  ${EndIf}

  ; 告知用户即将下载（避免以为卡死）
  MessageBox MB_OK "即将下载模型资源（约 4.5GB~5.7GB），需要几分钟到几十分钟，取决于网速。$\r$\n下载期间安装向导会暂停响应，请耐心等待，不要关闭窗口。"

  ; 同步执行下载（阻塞直到完成），输出写到日志
  ExecWait '"$INSTDIR\resources\python\python.exe" -u "$INSTDIR\resources\backend\tools\fetch_models.py" $8 --json' $7

  ; 回写状态
  FileOpen $9 "$INSTDIR\resources\backend\runtime\download_pref.json" w
  ${If} $7 == "0"
    FileWrite $9 '{"tier": "$8", "status": "done"}'
  ${Else}
    FileWrite $9 '{"tier": "$8", "status": "error", "exit": "$7"}'
  ${EndIf}
  FileClose $9

  done_download:
!macroend

; ---- 在「选定安装位置」之后插入勾选页 ----
!macro customPageAfterChangeDir
  Page custom fnResourcePage fnResourcePageLeave
!macroend

!endif
