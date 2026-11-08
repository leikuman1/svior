$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot
try {
    uv sync --locked --all-extras
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed' }
    uv run --locked pytest -q
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed; build stopped' }
    uv run --locked pyinstaller --noconfirm svior.spec
    if ($LASTEXITCODE -ne 0) { throw 'Executable packaging failed' }
    Get-Item 'dist/svior.exe' | Select-Object FullName, Length
} finally {
    Pop-Location
}
