$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot 'frontend')
try {
    $node = '.\.tools\node-v22.16.0-win-x64\node.exe'
    if (!(Test-Path $node)) { $node = 'node' }
    & $node '.\node_modules\vite\bin\vite.js'
} finally { Pop-Location }
