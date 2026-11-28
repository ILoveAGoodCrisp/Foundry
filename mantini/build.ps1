$ErrorActionPreference = 'Stop'
& python (Join-Path $PSScriptRoot 'packaging/prepare.py') @args
exit $LASTEXITCODE
