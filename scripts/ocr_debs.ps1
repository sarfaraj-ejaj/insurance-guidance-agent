# Download the pinned OCR .deb files on the HOST into .wheelhouse/debs and verify them.
# The manifest is infra/docker/ocr-debs.txt: url filename size [md5]. Nothing is executed on the host.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$root = Split-Path -Parent $PSScriptRoot
$dest = Join-Path $root ".wheelhouse\debs"
New-Item -ItemType Directory -Force $dest | Out-Null
foreach ($line in Get-Content (Join-Path $root "infra\docker\ocr-debs.txt")) {
    if ($line -match '^\s*(#|$)') { continue }
    $url, $name, $size, $md5 = -split $line
    $path = Join-Path $dest $name
    if (-not (Test-Path -LiteralPath $path)) {
        Invoke-WebRequest -Uri $url -OutFile $path -UseBasicParsing
    }
    $item = Get-Item -LiteralPath $path
    if ($item.Length -ne [long]$size) { Remove-Item -LiteralPath $path; throw "size mismatch: $name" }
    if ($md5 -and (Get-FileHash -LiteralPath $path -Algorithm MD5).Hash -ne $md5) {
        Remove-Item -LiteralPath $path; throw "checksum mismatch: $name"
    }
}
Write-Host "ocr debs ready: $((Get-ChildItem $dest -Filter *.deb).Count)"
