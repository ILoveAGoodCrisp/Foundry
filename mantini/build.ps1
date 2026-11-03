$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
New-Item -ItemType Directory -Force .tmp | Out-Null
$env:TEMP = (Resolve-Path .tmp).Path
$env:TMP = $env:TEMP
if (-not (Test-Path .venv/Scripts/python.exe)) {
    python -m venv .venv
    if ($LASTEXITCODE) { throw 'Could not create the Python 3.13 environment' }
}
& .venv/Scripts/python.exe -m pip install -e '.[build]'
if ($LASTEXITCODE) { throw 'Could not install desktop/build dependencies' }
& .venv/Scripts/python.exe -m pip install --no-index ../blender/addons/io_scene_foundry/wheels/blam_tags-0.1.11-cp38-abi3-win_amd64.whl
if ($LASTEXITCODE) { throw 'Stage the Foundry blam-tags wheel first' }
& .venv/Scripts/python.exe packaging/build.py
if ($LASTEXITCODE) { throw 'Mantini packaging failed' }
