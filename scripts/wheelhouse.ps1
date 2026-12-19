# Download Linux wheels for the locked workspace on the HOST (fast network) into .wheelhouse,
# because Docker's network on this machine is very slow. Nothing is executed on the host.
# Usage: just wheelhouse   (needs uv on PATH and the Windows `py` launcher)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
New-Item -ItemType Directory -Force .wheelhouse | Out-Null

$req = Join-Path $root ".wheelhouse\requirements.txt"
uv export --all-packages --no-hashes --no-emit-workspace --frozen -o "$env:TEMP\guidance-reqs.txt" | Out-Null
# Pinned list from the lock file, then the build backend and the unlocked extras used in tests.
(Get-Content "$env:TEMP\guidance-reqs.txt" | Where-Object { $_ -match '^[A-Za-z0-9]' }) | Set-Content $req
foreach ($extra in "pypdf>=5", "fpdf2>=2.8") {
    if (-not (Select-String -Path $req -Pattern ("^" + ($extra -replace '[>=].*', '')) -Quiet)) {
        Add-Content $req $extra
    }
}

py -m pip download -r $req hatchling editables --only-binary=:all: `
    --platform manylinux_2_28_x86_64 --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 `
    --platform musllinux_1_2_x86_64 --platform any `
    --python-version 3.12 --implementation cp --abi cp312 --abi abi3 --abi none `
    -d .wheelhouse --disable-pip-version-check
# Node.js (Linux) for pyright, extracted only; never executed on the host.
if (-not (Test-Path .wheelhouse\node\bin\node)) {
    $v = "v26.15.0"
    $tmp = Join-Path $env:TEMP "guidance-node"
    New-Item -ItemType Directory -Force $tmp | Out-Null
    Invoke-WebRequest -Uri "https://nodejs.org/dist/$v/node-$v-linux-x64.tar.xz" -OutFile "$tmp\node.tar.xz" -UseBasicParsing
    New-Item -ItemType Directory -Force .wheelhouse\node | Out-Null
    tar -xf "$tmp\node.tar.xz" -C .wheelhouse\node --strip-components=1
}
Write-Host "wheelhouse ready: $((Get-ChildItem .wheelhouse -Filter *.whl).Count) wheels"
# OCR system packages for the dev image (Slice 6).
& (Join-Path $PSScriptRoot "ocr_debs.ps1")
