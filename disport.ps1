$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) { throw '最初に uv sync --frozen をこのフォルダーで実行してください' }
& $python -X utf8 -m disport @args
exit $LASTEXITCODE
