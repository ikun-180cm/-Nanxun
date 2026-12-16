param(
    [string]$Root = "",
    [string]$Subject = "SUBJ01",
    [string]$Contact = "",
    [string]$MyNick = "",
    [string]$TargetNick = "",
    [string]$ProcessName = "Weixin",
    [int]$ScrollClicks = 6,
    [int]$DelayMs = 420,
    [int]$CropLeftPx = 0,
    [int]$TopSkipPx = 0,
    [int]$BottomSkipPx = 0,
    [int]$StillFramesToStop = 3,
    [int]$MaxFrames = 800,
    [switch]$Calibrate,
    [switch]$SelectOnly,
    [switch]$NoContactSearch,
    [switch]$NoMaximize,
    [switch]$NoRewind
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms

$winapi = Join-Path (Split-Path -Parent $PSScriptRoot) "lib\WinApi.dll"
[Reflection.Assembly]::Load([IO.File]::ReadAllBytes($winapi)) | Out-Null

[void][WCap]::SetProcessDPIAware()

# ---------------- 1. resource location ----------------
$DefaultRoot = (Join-Path $PSScriptRoot '..\..\..\captured_data')
if ([string]::IsNullOrWhiteSpace($Root)) {
    Write-Host ""
    Write-Host "本次采集产生的截图与最终文本放在哪里？"
    $typed = Read-Host "资源存放位置（直接回车 = $DefaultRoot）"
    if ([string]::IsNullOrWhiteSpace($typed)) { $Root = $DefaultRoot } else { $Root = $typed }
}
if (-not (Test-Path -LiteralPath $Root)) { New-Item -ItemType Directory -Force -Path $Root | Out-Null }

$subjRoot  = Join-Path $Root $Subject
$shotDir   = Join-Path $subjRoot "screenshots"
$workDir   = Join-Path $subjRoot "work"
$corpusDir = Join-Path $subjRoot "corpus"
foreach ($d in @($shotDir, $workDir, (Join-Path $workDir "ocr"), $corpusDir)) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

Write-Host "根目录 : $Root"
Write-Host "对象   : $Subject"

# Ship the one-click cleanup next to the data, so it is double-clickable from
# the export folder instead of living only inside the skill directory.
foreach ($f in @("cleanup_screenshots.bat", "cleanup_screenshots.ps1")) {
    $srcFile = Join-Path $PSScriptRoot $f
    if (Test-Path -LiteralPath $srcFile) {
        Copy-Item -LiteralPath $srcFile -Destination (Join-Path $Root $f) -Force
    }
}

# ---------------- 2. find window ----------------
# 微信 4.x 的登录窗/托盘提示窗也会落在候选里；
# 这里按「面积最大的窗口」挑主界面，并且对「最小化/收进托盘（不可见）」的窗口做一次还原。
$candidates = @()
foreach ($n in @($ProcessName, "WeChat", "Weixin")) {
    $candidates += Get-Process -Name $n -ErrorAction SilentlyContinue
}
$h = [IntPtr]::Zero
if ($candidates.Count -gt 0) {
    $pids = [int[]]@($candidates | ForEach-Object { [int]$_.Id })
    $h = [WFind]::FindOrRestoreByPids($pids)
    if ($h -ne [IntPtr]::Zero) {
        Write-Host "微信窗口（按 PID 取最大并还原）: $h"
    }
}
if ($h -eq [IntPtr]::Zero) {
    # 主窗口有时不在 Get-Process 能看到的进程里（本机只看到 WeChatAppEx），按标题再找一次。
    $h = [WFind]::FindOrRestoreByTitles(@('微信', 'WeChat', 'Weixin'))
    if ($h -ne [IntPtr]::Zero) {
        Write-Host "微信窗口（按标题取最大并还原）: $h"
    }
}
if ($h -eq [IntPtr]::Zero) {
    throw "没有找到微信窗口。请先打开微信、登录、打开目标会话，再重试。（尝试过: $ProcessName / WeChat / Weixin）"
}

# 登录窗/小弹窗不算主界面：尺寸太小时直接给出人话，别让它去截一张没用的图
$wr = New-Object WCRECT
[void][WCap]::GetWindowRect($h, [ref]$wr)
$ww = $wr.Right - $wr.Left
$wh = $wr.Bottom - $wr.Top
if ($ww -lt 600 -or $wh -lt 450) {
    throw "微信还没进入主界面（当前窗口只有 ${ww}x${wh}）。请先在微信里完成登录、停在聊天主窗口，再回来点开始采集。"
}

# remember placement so we can put the window back (also on error)
$script:place = New-Object WPLACE
$script:place.length = [System.Runtime.InteropServices.Marshal]::SizeOf([type][WPLACE])
[void][WCap]::GetWindowPlacement($h, [ref]$script:place)

function Restore-Window {
    if (-not $NoMaximize) {
        try { [void][WCap]::SetWindowPlacement($h, [ref]$script:place) } catch { }
    }
}

try {
    [void][WCap]::SetForegroundWindow($h)
    Start-Sleep -Milliseconds 400

    if ($true) {   # 选择阶段也先最大化（用户要求：先全屏再查找联系人）
        Write-Host "最大化微信窗口（结束后自动还原）"
        [void][WCap]::ShowWindow($h, 3)   # SW_MAXIMIZE
        Start-Sleep -Milliseconds 900
        Start-Sleep -Milliseconds 900     # wait for the layout animation
        $rcMax = New-Object WCRECT
        [void][WCap]::GetWindowRect($h, [ref]$rcMax)
        $maxW = $rcMax.Right - $rcMax.Left
        $maxH = $rcMax.Bottom - $rcMax.Top
        Write-Host ("窗口尺寸：{0}x{1}" -f $maxW, $maxH)
        if ($maxW -lt 300 -or $maxH -lt 200) {
            # 微信 4.x 偶尔把窗口缩成一条（实测 237x39），说明这次没铺好，退回原尺寸
            Write-Host "窗口被缩成一条了，还原原尺寸再继续"
            try { [void][WCap]::SetWindowPlacement($h, [ref]$script:place) } catch { }
            Start-Sleep -Milliseconds 600
        }
        elseif ($maxW -lt 900) {
            Write-Host "窗口没能铺满屏幕，标题截图可能对偏；建议先把微信拖大一点再重试。"
        }
    }
    else {
        Write-Host "跳过最大化（-NoMaximize），按当前窗口尺寸采集"
    }

    # ---------------- 3. pick contact ----------------
    function Send-Keys([string]$keys, [int]$pause = 250) {
        [System.Windows.Forms.SendKeys]::SendWait($keys)
        Start-Sleep -Milliseconds $pause
    }

    if (-not $NoContactSearch -and -not [string]::IsNullOrWhiteSpace($Contact)) {
        Write-Host "正在定位联系人：$Contact"
        [void][WCap]::SetForegroundWindow($h)
        Start-Sleep -Milliseconds 400

        $focused = $false
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            if ([WCap]::Focus($h)) { $focused = $true; break }
            Write-Host "置前第 $attempt 次失败，重试…"
            Start-Sleep -Milliseconds 400
        }
        if (-not $focused) {
            # 最后手段：点一下窗口中心，让微信自己抢焦点（AttachThreadInput 之后仍失败时很常见）
            $rcFocus = New-Object WCRECT
            [void][WCap]::GetWindowRect($h, [ref]$rcFocus)
            $cx = [int](($rcFocus.Left + $rcFocus.Right) / 2)
            $cy = [int](($rcFocus.Top + $rcFocus.Bottom) / 2)
            [void][WCap]::SetCursorPos($cx, $cy)
            Start-Sleep -Milliseconds 120
            [WCap]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
            Start-Sleep -Milliseconds 60
            [WCap]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
            Start-Sleep -Milliseconds 600
            $focused = ([WCap]::GetForegroundWindow() -eq $h)
        }
        if (-not $focused) {
            throw "微信窗口没能置前（3 次重试 + 点击激活都失败）。常见原因：被其他窗口完全遮挡，或运行在另一个虚拟桌面上。请先手动点一下微信窗口，再点「返回重来」。"
        }

        # 按实际使用流程来：点微信搜索框 → 输入昵称 → 点第一条搜索结果。
        # 不用 Ctrl+F，也不按回车：微信 4.x 里回车经常落到空处，点了结果才真的打开会话。
        function Click-At([int]$x, [int]$y) {
            [void][WCap]::SetCursorPos($x, $y)
            Start-Sleep -Milliseconds 120
            [WCap]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
            Start-Sleep -Milliseconds 60
            [WCap]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
            Start-Sleep -Milliseconds 220
        }

        $rcS = New-Object WCRECT
        [void][WCap]::GetWindowRect($h, [ref]$rcS)
        $sw = $rcS.Right - $rcS.Left
        $sh = $rcS.Bottom - $rcS.Top
        # 左栏宽度基本固定（约 430px），纵向位置随窗口高度变；
        # 以前固定 +182 只对 971 高的窗口成立，最大化成 1570 就会点到别的会话。
        if ($sw -gt 1600) {
            $searchX = [int]($rcS.Left + 190)
            $resX = [int]($rcS.Left + 190)
        } else {
            $searchX = [int]($rcS.Left + $sw * 0.160)
            $resX = [int]($rcS.Left + $sw * 0.190)
        }
        # 搜索框中心实测在窗口高度 5.5% 处；结果第一条在 18.8% 处
        $searchY = [int]($rcS.Top + $sh * 0.055)
        $resY = [int]($rcS.Top + $sh * 0.188)

        Write-Host ("点击搜索框 ({0},{1}) 窗口 {2}x{3}" -f $searchX, $searchY, $sw, $sh)
        Click-At $searchX $searchY
        Start-Sleep -Milliseconds 400
        Send-Keys "^a" 120
        Set-Clipboard -Value $Contact
        Start-Sleep -Milliseconds 150
        Send-Keys "^v" 1200

        # 搜索结果浮层会晚一点出来，等它渲染完再点（resX/resY 已在上方按比例算好）
        Start-Sleep -Milliseconds 900
        Write-Host ("点击搜索结果第一条 ({0},{1})" -f $resX, $resY)
        Click-At $resX $resY
        Start-Sleep -Milliseconds 1600

    }

    # ---------------- 3.5 header shot（不依赖联系人搜索，直接拍当前会话标题） ----------------
    $r0 = New-Object WCRECT
    [void][WCap]::GetWindowRect($h, [ref]$r0)
    $pw = $r0.Right - $r0.Left
    $ph = $r0.Bottom - $r0.Top
    # 用窗口矩形按比例裁剪，避免依赖 WCap 里没有声明的客户区 API
    $headerX = [int]$r0.Left
    $headerY = [int]($r0.Top + $ph * 0.035)
    $headerW = [int]$pw
    $headerH = [int]([Math]::Max(90, $ph * 0.105))
    if ($headerW -gt 80 -and $headerH -gt 30) {
        $hb = New-Object System.Drawing.Bitmap $headerW, $headerH
        $hg = [System.Drawing.Graphics]::FromImage($hb)
        $hg.CopyFromScreen($headerX, $headerY, 0, 0, (New-Object System.Drawing.Size $headerW, $headerH))
        $hg.Dispose()
        $hb.Save((Join-Path $workDir "header.png"), [System.Drawing.Imaging.ImageFormat]::Png)
        $hb.Dispose()
        Write-Host "已保存 header.png，请先核对联系人是否正确"
    }

    if ($SelectOnly) {
        Write-Host "SelectOnly：已切到目标会话，未开始采集。"
        return
    }

    # ---------------- 4. crop (maximized => stable geometry) ----------------
    function Get-ClientCrop {
        $r = New-Object WCRECT
        [void][WCap]::GetWindowRect($h, [ref]$r)
        $w = $r.Right - $r.Left
        $ht = $r.Bottom - $r.Top
        if ($w -le 200 -or $ht -le 200) { throw "窗口太小或已最小化（$w x $ht）" }

        if ($CropLeftPx -gt 0) {
            $leftPad = $CropLeftPx
        } else {
            # icon rail + session list: ~17% of width on WeChat 4.x, no absolute cap
            # (an absolute cap clipped the session list on wide/high-DPI windows)
            $leftPad = [int]([Math]::Min($w * 0.30, [Math]::Max(240, $w * 0.172)))
        }
        if ($TopSkipPx -gt 0) {
            $topPad = $TopSkipPx
        } else {
            $topPad = [int]([Math]::Min(130, [Math]::Max(80, $ht * 0.08)))
        }

        $x = $r.Left + $leftPad
        $y = $r.Top + $topPad
        $cw = $r.Right - $x
        $bottomPad = $(if ($BottomSkipPx -gt 0) { $BottomSkipPx } else { [int]($ht * 0.20) })
        $ch = $r.Bottom - $y - $bottomPad
        if ($cw -lt 120 -or $ch -lt 120) { throw "聊天区裁剪后太小（$cw x $ch）" }

        return [pscustomobject]@{ X = $x; Y = $y; W = $cw; H = $ch; WinW = $w; WinH = $ht; Rect = $r; LeftPad = $leftPad; TopPad = $topPad }
    }

    $crop = Get-ClientCrop
    Write-Host ("窗口 {0} x {1} -> 采集区 {2} x {3}（左裁 {4}px，上裁 {5}px）" -f $crop.WinW, $crop.WinH, $crop.W, $crop.H, $crop.LeftPad, $crop.TopPad)

    if ($Calibrate) {
        $full = New-Object System.Drawing.Bitmap $crop.WinW, $crop.WinH
        $fg = [System.Drawing.Graphics]::FromImage($full)
        $fg.CopyFromScreen($crop.Rect.Left, $crop.Rect.Top, 0, 0, (New-Object System.Drawing.Size $crop.WinW, $crop.WinH))
        $fg.Dispose()
        $full.Save((Join-Path $workDir "calibration.png"), [System.Drawing.Imaging.ImageFormat]::Png)
        $full.Dispose()

        $one = New-Object System.Drawing.Bitmap $crop.W, $crop.H
        $og = [System.Drawing.Graphics]::FromImage($one)
        $og.CopyFromScreen($crop.X, $crop.Y, 0, 0, (New-Object System.Drawing.Size $crop.W, $crop.H))
        $og.Dispose()
        $one.Save((Join-Path $workDir "calibration_chat.png"), [System.Drawing.Imaging.ImageFormat]::Png)
        $one.Dispose()

        Write-Host "校准图：work\calibration_chat.png（只应有聊天气泡）"
        return
    }

    # ---------------- 5. capture loop ----------------
    function Get-AHash([System.Drawing.Bitmap]$src) {
        $s = New-Object System.Drawing.Bitmap 16, 16
        $gg = [System.Drawing.Graphics]::FromImage($s)
        $gg.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $gg.DrawImage($src, 0, 0, 16, 16)
        $gg.Dispose()
        $vals = New-Object int[] 256
        $i = 0
        for ($yy = 0; $yy -lt 16; $yy++) {
            for ($xx = 0; $xx -lt 16; $xx++) {
                $c = $s.GetPixel($xx, $yy)
                $vals[$i] = [int](($c.R + $c.G + $c.B) / 3)
                $i++
            }
        }
        $s.Dispose()
        $sum = 0; foreach ($v in $vals) { $sum += $v }
        $avg = $sum / 256
        $sb = New-Object System.Text.StringBuilder
        foreach ($v in $vals) { if ($v -ge $avg) { [void]$sb.Append("1") } else { [void]$sb.Append("0") } }
        return $sb.ToString()
    }

    function Get-Hamming([string]$a, [string]$b) {
        if ($a.Length -ne $b.Length) { return 64 }
        $d = 0
        for ($i = 0; $i -lt $a.Length; $i++) { if ($a[$i] -ne $b[$i]) { $d++ } }
        return $d
    }

    Get-ChildItem -LiteralPath $shotDir -Filter *.png -ErrorAction SilentlyContinue | Remove-Item -Force

    [void][WCap]::SetForegroundWindow($h)
    Start-Sleep -Milliseconds 400
    if ([WCap]::GetForegroundWindow() -ne $h) {
        throw "微信窗口没能置前，已中止。请先手动点一下微信窗口再重试。"
    }
    $cx = $crop.X + [int]($crop.W / 2)
    $cy = $crop.Y + [int]($crop.H / 2)
    [void][WCap]::SetCursorPos($cx, $cy)

    # Rewind to the newest message first. A previous run (or the user) may have
    # left the view scrolled up; starting mid-history would silently skip every
    # newer message and produce a transcript that looks complete but is missing
    # the most recent half.
    if (-not $NoRewind) {
        Write-Host "先回到底部（最新消息）..."
        $prevD = $null
        $stillD = 0
        $guard = 0
        while ($stillD -lt 3 -and $guard -lt 240) {
            $guard++
            $probe = New-Object System.Drawing.Bitmap $crop.W, $crop.H
            $pg = [System.Drawing.Graphics]::FromImage($probe)
            $pg.CopyFromScreen($crop.X, $crop.Y, 0, 0, (New-Object System.Drawing.Size $crop.W, $crop.H))
            $pg.Dispose()
            $hcur = Get-AHash $probe
            $probe.Dispose()
            if ($null -ne $prevD) {
                if ((Get-Hamming $prevD $hcur) -le 2) { $stillD++ } else { $stillD = 0 }
            }
            $prevD = $hcur
            if ($stillD -ge 3) { break }
            [void][WCap]::SetCursorPos($cx, $cy)
            for ($i = 0; $i -lt 6; $i++) {
                [WCap]::mouse_event(0x0800, 0, 0, -120, [UIntPtr]::Zero)
                Start-Sleep -Milliseconds 15
            }
            Start-Sleep -Milliseconds 120
        }
        Write-Host "已回到底部。"
    }

    $prev = $null
    $still = 0
    $n = 0
    $baseW = $crop.WinW
    $baseH = $crop.WinH

    Write-Host "开始采集（从新到旧）。期间不要移动窗口或鼠标。"
    while ($n -lt $MaxFrames) {
        $n++

        $now = New-Object WCRECT
        [void][WCap]::GetWindowRect($h, [ref]$now)
        if (($now.Right - $now.Left) -ne $baseW -or ($now.Bottom - $now.Top) -ne $baseH) {
            throw "采集中窗口尺寸变化（$($now.Right - $now.Left) x $($now.Bottom - $now.Top)），已停止。"
        }

        $bmp = New-Object System.Drawing.Bitmap $crop.W, $crop.H
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen($crop.X, $crop.Y, 0, 0, (New-Object System.Drawing.Size $crop.W, $crop.H))
        $g.Dispose()

        $file = Join-Path $shotDir ("{0:D4}.png" -f $n)
        $bmp.Save($file, [System.Drawing.Imaging.ImageFormat]::Png)

        $cur = Get-AHash $bmp
        $bmp.Dispose()

        $diff = -1
        if ($null -ne $prev) {
            $diff = Get-Hamming $prev $cur
            if ($diff -le 2) {
                $still++
                # 与上一帧几乎相同（到顶或加载中），不保存、不计数，避免重复帧污染语料
                Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
                $n = $n - 1
            } else { $still = 0 }
        }
        $prev = $cur
        Write-Host ("frame {0,4}  diff={1}" -f $n, $diff)

        if ($still -ge $StillFramesToStop) {
            # A stall is NOT proof of reaching the top: WeChat lazily fetches older
            # messages, and a slow fetch looks exactly like the end of history.
            # Wait, look again, and only stop if the screen is genuinely frozen.
            Write-Host "画面暂停，等待 3 秒确认是否真的到顶..."
            Start-Sleep -Milliseconds 3000
            $probe = New-Object System.Drawing.Bitmap $crop.W, $crop.H
            $pg = [System.Drawing.Graphics]::FromImage($probe)
            $pg.CopyFromScreen($crop.X, $crop.Y, 0, 0, (New-Object System.Drawing.Size $crop.W, $crop.H))
            $pg.Dispose()
            $probeHash = Get-AHash $probe
            $probe.Dispose()
            if ((Get-Hamming $prev $probeHash) -le 2) {
                Write-Host "确认：画面已静止 -> 到顶，停止。"
                break
            }
            Write-Host "只是加载慢，继续采集。"
            $still = 0
            $prev = $probeHash
            continue
        }

        # WeChat scrolls a fixed amount per wheel EVENT and ignores the delta
        # magnitude, so a bigger dwData does nothing. Send real repeated notches.
        [void][WCap]::SetCursorPos($cx, $cy)
        for ($i = 0; $i -lt $ScrollClicks; $i++) {
            [WCap]::mouse_event(0x0800, 0, 0, 120, [UIntPtr]::Zero)
            Start-Sleep -Milliseconds 15
        }
        Start-Sleep -Milliseconds $DelayMs
    }

    $manifest = @{
        root       = $Root
        subject    = $Subject
        contact    = $Contact
        myNick     = $MyNick
        targetNick = $TargetNick
        frames     = $n
        maximized  = (-not $NoMaximize)
        shotDir    = (Resolve-Path $shotDir).Path
        crop       = @{ x = $crop.X; y = $crop.Y; w = $crop.W; h = $crop.H; leftPad = $crop.LeftPad; topPad = $crop.TopPad }
        window     = @{ w = $crop.WinW; h = $crop.WinH }
        capturedAt = (Get-Date).ToString("o")
        order      = "newest-first: 0001 = 最新一屏；合并时按编号倒序处理"
    } | ConvertTo-Json -Depth 5

    $manifest | Set-Content -Path (Join-Path $workDir "manifest.json") -Encoding UTF8

    Write-Host ""
    Write-Host "完成：$n 帧 -> $shotDir"
    Write-Host "下一步：逐张 OCR 到 work\ocr\0001.txt ...，再运行 merge_ocr.py"
}
finally {
    Restore-Window
    Write-Host "窗口位置已还原。"
}
