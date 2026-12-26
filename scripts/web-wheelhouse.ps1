# Fill .wheelhouse/npm-cache on the HOST (fast network) from apps/web/package-lock.json, because Docker's
# network on this machine is very slow. This is the ONLY web step allowed network access.
# Packages are unpacked with --ignore-scripts (no install scripts run); typescript is pure JavaScript.
# It installs in a temp copy so apps/web/node_modules on the host is not touched.
# Usage: just web-wheelhouse   (needs npm on PATH)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$web = Join-Path $root "apps\web"
$cache = Join-Path $root ".wheelhouse\npm-cache"
$tmp = Join-Path $env:TEMP "guidance-web-wheelhouse"
New-Item -ItemType Directory -Force $cache | Out-Null
if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
New-Item -ItemType Directory -Force $tmp | Out-Null
foreach ($f in "package.json", "package-lock.json", ".npmrc") {
    if (Test-Path (Join-Path $web $f)) { Copy-Item (Join-Path $web $f) $tmp }
}
Push-Location $tmp
try {
    npm ci --ignore-scripts --no-audit --no-fund --cache $cache
    if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
} finally {
    Pop-Location
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}
Write-Host "npm cache filled: $cache"
