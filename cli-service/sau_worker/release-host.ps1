param([string]$Mode)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
while ($true) {
    if (Test-Path -LiteralPath '.versions/rollback') {
        if (Test-Path -LiteralPath '.versions/previous') {
            if (Test-Path -LiteralPath 'program') { [IO.Directory]::Move("$PSScriptRoot/program", "$PSScriptRoot/.versions/rejected") }
            [IO.Directory]::Move("$PSScriptRoot/.versions/previous", "$PSScriptRoot/program")
        }
    } elseif (Test-Path -LiteralPath '.versions/switch') {
        if (Test-Path -LiteralPath '.versions/next') {
            if (Test-Path -LiteralPath 'program') { [IO.Directory]::Move("$PSScriptRoot/program", "$PSScriptRoot/.versions/previous") }
            [IO.Directory]::Move("$PSScriptRoot/.versions/next", "$PSScriptRoot/program")
        }
        if (!(Test-Path 'program/release.revision') -or [IO.File]::ReadAllText("$PSScriptRoot/program/release.revision") -ne [IO.File]::ReadAllText("$PSScriptRoot/.versions/switch")) {
            if (!(Test-Path '.versions/previous') -and !(Test-Path 'program/release.revision')) { throw 'Missing complete installation' }
            [IO.File]::WriteAllText("$PSScriptRoot/.versions/repair","")
            [IO.File]::WriteAllText("$PSScriptRoot/.versions/rollback","")
            continue
        }
    }
    if ($Mode -eq 'recover') { exit 0 }
    if ((Test-Path 'state/disabled') -or (Test-Path 'state/uninstalled')) { exit 0 }
    if (Test-Path -LiteralPath '.versions/previous') {
        try {
            & "$PSScriptRoot/program/runtime/Scripts/python.exe" -IB -m sau_worker.desktop _probe-install
            $ok = $LASTEXITCODE -eq 0
        } catch { $ok = $false }
        if (!$ok) {
            [IO.File]::WriteAllText("$PSScriptRoot/.versions/rollback", "")
            continue
        }
    }
    & "$PSScriptRoot/program/runtime/Scripts/python.exe" -IB -m sau_worker.desktop _supervise
    if ($LASTEXITCODE -ne 75) { exit $LASTEXITCODE }
}
