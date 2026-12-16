<#
Delete the screenshots produced by wechat-text-export, after a confirmation.

Screenshots are the bulky intermediate product (about 250 KB each, so a
10k-message export is roughly 500 MB). The transcript in corpus\ and the OCR
text in work\ocr\ are everything needed downstream, so the PNGs can go once the
export is reviewed.

This file ships with the skill and is copied next to the data by
autoscroll_capture.ps1, so the .bat in <data root> is always double-clickable.

Root resolution, in order:
  1. -Root if given
  2. the folder this script sits in (its normal home: the data root)
  3. the default export folder
#>
param(
    [string]$Root = "",
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Test-DataRoot([string]$path) {
    if ([string]::IsNullOrWhiteSpace($path)) { return $false }
    if (-not (Test-Path -LiteralPath $path)) { return $false }
    $subs = Get-ChildItem -LiteralPath $path -Directory -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.FullName "screenshots") }
    return [bool]$subs
}

if ([string]::IsNullOrWhiteSpace($Root)) {
    $candidates = @($PSScriptRoot, (Join-Path $PSScriptRoot '..\..\..\captured_data'))
    foreach ($c in $candidates) {
        if (Test-DataRoot $c) { $Root = $c; break }
    }
    if ([string]::IsNullOrWhiteSpace($Root)) {
        # nothing to clean anywhere: fall back so the message below is accurate
        $Root = $PSScriptRoot
    }
}

if (-not (Test-Path -LiteralPath $Root)) {
    Write-Host ""
    Write-Host "找不到目录：$Root" -ForegroundColor Red
    Write-Host "用法：cleanup_screenshots.bat [数据根目录]"
    exit 1
}

$subjects = Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue |
    Where-Object { Test-Path (Join-Path $_.FullName "screenshots") }

if (-not $subjects) {
    Write-Host ""
    Write-Host "在 $Root 下没有找到任何 screenshots 目录，无需清理。" -ForegroundColor Yellow
    Write-Host "（如果你还没导出过，先运行 autoscroll_capture.ps1 采集。）"
    exit 0
}

$rows = @()
$totalFiles = 0
$totalBytes = 0

foreach ($s in $subjects) {
    $dir = Join-Path $s.FullName "screenshots"
    $files = Get-ChildItem -LiteralPath $dir -Filter *.png -File -ErrorAction SilentlyContinue
    if (-not $files) { continue }
    $bytes = ($files | Measure-Object -Property Length -Sum).Sum
    $rows += [pscustomobject]@{
        对象   = $s.Name
        截图数 = $files.Count
        占用MB = [math]::Round($bytes / 1MB, 1)
        路径   = $dir
    }
    $totalFiles += $files.Count
    $totalBytes += $bytes
}

if ($totalFiles -eq 0) {
    Write-Host ""
    Write-Host "screenshots 目录都是空的，无需清理。" -ForegroundColor Yellow
    exit 0
}

Write-Host ""
Write-Host "将要删除的截图：" -ForegroundColor Cyan
$rows | Format-Table -AutoSize

Write-Host ("合计：{0} 张，约 {1} MB" -f $totalFiles, [math]::Round($totalBytes / 1MB, 1)) -ForegroundColor Yellow
Write-Host "保留：work\ocr\*.txt、work\raw.txt、corpus\*.txt、corpus\*.jsonl"
Write-Host ""
Write-Host "删除后无法恢复（截图没有备份）。" -ForegroundColor Red

if (-not $Yes) {
    $answer = Read-Host "确认删除？输入大写 YES 继续，其他任意键取消"
    if ($answer -ne "YES") {
        Write-Host "已取消，未删除任何文件。" -ForegroundColor Green
        exit 0
    }
}

$deleted = 0
foreach ($r in $rows) {
    Get-ChildItem -LiteralPath $r.路径 -Filter *.png -File | Remove-Item -Force -ErrorAction SilentlyContinue
    $deleted += $r.截图数
}

Write-Host ""
Write-Host ("完成：已删除 {0} 张截图，释放约 {1} MB。" -f $deleted, [math]::Round($totalBytes / 1MB, 1)) -ForegroundColor Green
Write-Host "语料仍在：请确认 corpus 目录下的 txt / jsonl 已生成再关闭本窗口。"
