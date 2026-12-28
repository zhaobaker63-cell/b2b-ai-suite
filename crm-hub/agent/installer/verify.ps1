param(
    [switch]$Quick
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pkgDir = Split-Path -Parent $scriptDir
$project = Split-Path -Parent $pkgDir
$python = Join-Path $project "04-运行环境\runtime\crm-venv\Scripts\python.exe"
$gates = Join-Path $scriptDir "release_gates.py"

if (!(Test-Path -LiteralPath $python)) {
    Write-Error "CRM Python runtime not found: $python"
    exit 2
}
if (!(Test-Path -LiteralPath $gates)) {
    Write-Error "Release gate runner not found: $gates"
    exit 3
}

$argsList = @('-B', $gates)
if ($Quick) { $argsList += '--quick' }
& $python @argsList
exit $LASTEXITCODE
