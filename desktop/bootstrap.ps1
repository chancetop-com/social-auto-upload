[CmdletBinding(DefaultParameterSetName='Approved')]
param(
    [Parameter(Mandatory,ParameterSetName='Pinned')][ValidatePattern('^[0-9a-f]{40}$')][string]$Revision,
    [Parameter(ParameterSetName='Approved')][switch]$Approved,
    [switch]$Migrate,
    [string]$InstallRoot = (Join-Path $env:LOCALAPPDATA 'social-auto-upload')
)
$ErrorActionPreference = 'Stop'

# Windows PowerShell 5.1 turns redirected native stderr into terminating
# NativeCommandError records while $ErrorActionPreference is Stop. External
# commands whose stderr is expected (progress output, probe failures, a missing
# Git object) must run under Continue; $LASTEXITCODE stays authoritative.
function Invoke-External {
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [string]$StandardErrorPath = '',
        [switch]$DiscardStandardError
    )
    $previous = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        if ($StandardErrorPath) {
            & $FilePath @ArgumentList 2> $StandardErrorPath
        } elseif ($DiscardStandardError) {
            & $FilePath @ArgumentList 2> $null
        } else {
            & $FilePath @ArgumentList
        }
    } finally {
        $ErrorActionPreference = $previous
    }
}

$uvLockDefect = 'hash mismatch|hashes are required|missing a hash|does not match the hashes|does not match the expected hash|invalid requirement|failed to parse'
$uvSourceDefect = 'failed to parse|pyproject\.toml|build backend returned an error|syntaxerror|importerror|modulenotfounderror|attributeerror|does not appear to be a python project|invalid metadata'
$uvSolverDefect = 'no solution found|no wheels with a matching|no matching distribution|unsatisfiable'
$uvTransient = 'failed to fetch|failed to download|error sending request|request failed|client error|timed out|timeout|temporary failure|name or service not known|nodename nor servname|network is unreachable|network was disabled|connection refused|connection reset|broken pipe|could not connect|proxy|ssl|tls|certificate|no cached|not found in the cache|offline|failed to resolve requirements from `build-system.requires`|failed to resolve requirements from build-system.requires|failed to install build dependencies|http status 429|http status 500|http status 502|http status 503|http status 504|502 bad gateway|503 service unavailable|504 gateway timeout'

function Assert-UvInstall([int]$Code, [string]$ErrPath, [string]$Kind, [string]$Fallback) {
    $detail = if (Test-Path -LiteralPath $ErrPath -PathType Leaf) { Get-Content -LiteralPath $ErrPath -Raw } else { '' }
    if ($detail) { [Console]::Error.Write($detail) }
    if ($Code -eq 0) { return }
    $defect = if ($Kind -eq 'source') { $uvSourceDefect } else { $uvLockDefect }
    if ($detail -match "(?i)$defect") {
        throw 'Verified native release failed the paired worker/CLI check'
    }
    if ($Kind -eq 'lock' -and $detail -notmatch "(?i)$uvTransient" -and $detail -match "(?i)$uvSolverDefect") {
        throw 'Verified native release failed the paired worker/CLI check'
    }
    throw $Fallback
}

$nativeCpu = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($nativeCpu -ne 'AMD64') { throw "Unsupported Windows architecture: $nativeCpu" }
$uvBin = if ($env:SAU_UV_BIN) { $env:SAU_UV_BIN } else {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { $cmd.Source } else {
        @((Join-Path $env:USERPROFILE '.local/bin/uv.exe'), (Join-Path $env:LOCALAPPDATA 'uv/uv.exe')) | Where-Object { Test-Path $_ } | Select-Object -First 1
    }
}
$envFile = Join-Path $InstallRoot 'state/.env'
if ((Test-Path -LiteralPath $envFile -PathType Leaf) -and $env:SAU_BOOTSTRAP_ENV_LOADED -ne '1') {
    if (!$uvBin) { throw 'uv not found; install uv or set SAU_UV_BIN' }
    $params = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath, '-InstallRoot', $InstallRoot)
    if ($Revision) { $params += @('-Revision', $Revision) } else { $params += '-Approved' }
    if ($Migrate) { $params += '-Migrate' }
    & $uvBin run --no-project --script (Join-Path $PSScriptRoot 'bootstrap_env.py') $envFile (Get-Process -Id $PID).Path @params
    exit $LASTEXITCODE
}
if ($PSCmdlet.ParameterSetName -eq 'Approved') {
    $oldMigrate = $env:SAU_BOOTSTRAP_MIGRATE
    try {
        if ($Migrate) { $env:SAU_BOOTSTRAP_MIGRATE = '1' }
        . (Join-Path $PSScriptRoot 'approved.ps1')
        Install-Approved $InstallRoot
    } finally {
        $env:SAU_BOOTSTRAP_MIGRATE = $oldMigrate
    }
    return
}
$target = 'windows-x86_64'
$InstallRoot = [IO.Path]::GetFullPath($InstallRoot)
$state = Join-Path $InstallRoot 'state'
[void][IO.Directory]::CreateDirectory($state)
$stage = Join-Path $InstallRoot ('.bootstrap.' + [Guid]::NewGuid())
$source = Join-Path $stage 'source'
$image = Join-Path $stage 'image'
[void][IO.Directory]::CreateDirectory($source)
[void][IO.Directory]::CreateDirectory($image)

if (!$uvBin) { throw 'uv not found; install uv or set SAU_UV_BIN' }

$repoUrl = if ($env:SAU_REPO_URL) {
    $env:SAU_REPO_URL
} elseif ($env:SAU_GITHUB_TOKEN -and !$env:SAU_GIT_SSH_KEY) {
    'https://github.com/chancetop-com/social-auto-upload.git'
} else {
    'git@github.com:chancetop-com/social-auto-upload.git'
}
$cache = Join-Path $state 'repo.git'
$oldPrompt = $env:GIT_TERMINAL_PROMPT
$oldSsh = $env:GIT_SSH_COMMAND
$oldCfgCount = $env:GIT_CONFIG_COUNT
$oldCfgKey = $env:GIT_CONFIG_KEY_0
$oldCfgVal = $env:GIT_CONFIG_VALUE_0
$oldBytecode = $env:PYTHONDONTWRITEBYTECODE
$oldMigrate = $env:SAU_BOOTSTRAP_MIGRATE

try {
    if ($Migrate) { $env:SAU_BOOTSTRAP_MIGRATE = '1' }
    $env:GIT_TERMINAL_PROMPT = '0'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    if ($env:SAU_GIT_SSH_KEY) {
        $env:GIT_SSH_COMMAND = "ssh -i `"$($env:SAU_GIT_SSH_KEY)`" -o IdentitiesOnly=yes -o BatchMode=yes"
    }
    if ($env:SAU_GITHUB_TOKEN) {
        $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("x-access-token:$($env:SAU_GITHUB_TOKEN)"))
        $env:GIT_CONFIG_COUNT = '1'
        $env:GIT_CONFIG_KEY_0 = 'http.https://github.com/.extraHeader'
        $env:GIT_CONFIG_VALUE_0 = "AUTHORIZATION: basic $b64"
    }
    if (!(Test-Path -LiteralPath (Join-Path $cache 'HEAD'))) {
        $null = Invoke-External git @('init', '--bare', $cache) -DiscardStandardError
        if ($LASTEXITCODE -ne 0) { throw 'git init --bare failed' }
    }
    $null = Invoke-External git @('--git-dir', $cache, 'cat-file', '-e', "$Revision^{commit}") -DiscardStandardError
    if ($LASTEXITCODE -ne 0) {
        $null = Invoke-External git @('--git-dir', $cache, 'fetch', '--depth=1', $repoUrl, $Revision) -DiscardStandardError
        if ($LASTEXITCODE -ne 0) {
            Invoke-External git @('--git-dir', $cache, 'fetch', $repoUrl, '+refs/heads/*:refs/remotes/origin/*', '+refs/tags/*:refs/tags/*')
            if ($LASTEXITCODE -ne 0) { throw 'Git fetch failed for release revision' }
        }
        Invoke-External git @('--git-dir', $cache, 'cat-file', '-e', "$Revision^{commit}")
        if ($LASTEXITCODE -ne 0) { throw 'Release commit not found in repository' }
    }
    $zip = Join-Path $stage 'source.zip'
    Invoke-External git @('--git-dir', $cache, 'archive', '--format=zip', '--output', $zip, $Revision)
    if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $source)

    $lock = Join-Path $source 'desktop/requirements.lock'
    if (!(Test-Path -LiteralPath $lock) -or !(Test-Path -LiteralPath (Join-Path $source 'pyproject.toml')) -or !(Test-Path -LiteralPath (Join-Path $source 'cli-service/pyproject.toml'))) {
        throw 'Verified native release failed the paired worker/CLI check'
    }
    $pyVer = if ($env:SAU_PYTHON_VERSION) { $env:SAU_PYTHON_VERSION } else { '3.11' }
    $runtime = Join-Path $image 'runtime'
    Invoke-External $uvBin @('venv', '--no-config', '--python', $pyVer, $runtime)
    if ($LASTEXITCODE -ne 0) { throw 'uv venv failed' }
    $py = Join-Path $runtime 'Scripts/python.exe'
    $pipArgs = @('pip', 'install', '--no-config', '--python', $py, '--only-binary', ':all:', '--require-hashes', '-r', $lock)
    if ($env:SAU_PIP_INDEX_URL) { $pipArgs += @('--default-index', $env:SAU_PIP_INDEX_URL) }
    $uvErr = Join-Path $stage 'uv.err'
    Invoke-External $uvBin $pipArgs $uvErr
    Assert-UvInstall $LASTEXITCODE $uvErr 'lock' 'uv pip install dependencies failed'
    $localArgs = @('pip', 'install', '--no-config', '--python', $py, '--no-deps')
    if ($env:SAU_PIP_INDEX_URL) { $localArgs += @('--default-index', $env:SAU_PIP_INDEX_URL) }
    $localArgs += @($source, (Join-Path $source 'cli-service'))
    Invoke-External $uvBin $localArgs $uvErr
    Assert-UvInstall $LASTEXITCODE $uvErr 'source' 'uv pip install local packages failed'
    $ver = [string](Invoke-External $py @('-IB', '-c', 'import sau_worker; print(sau_worker.__version__)'))
    $ver = $ver.Trim()
    if ($LASTEXITCODE -ne 0 -or !$ver) { throw 'Verified native release failed the paired worker/CLI check' }
    $manifest = @{schema=1; revision=$Revision; target=$target; version=$ver} | ConvertTo-Json -Compress
    [IO.File]::WriteAllText((Join-Path $image 'release.json'), $manifest)
    if ($env:SAU_BOOTSTRAP_ASSIGNMENT) {
        try {
            Invoke-External $py @('-IB', '-m', 'sau_worker.desktop', '_verify', $Revision, $target)
            if ($LASTEXITCODE -ne 0) { throw 'Probe failed' }
        } catch { throw 'Verified native release failed the paired worker/CLI check' }
    }
    Invoke-External $py @('-IB', '-m', 'sau_worker.desktop', 'install', $InstallRoot, $Revision, $target)
    if ($LASTEXITCODE -ne 0) { throw "Worker installation failed ($LASTEXITCODE)" }
} finally {
    $env:GIT_TERMINAL_PROMPT = $oldPrompt
    $env:GIT_SSH_COMMAND = $oldSsh
    $env:GIT_CONFIG_COUNT = $oldCfgCount
    $env:GIT_CONFIG_KEY_0 = $oldCfgKey
    $env:GIT_CONFIG_VALUE_0 = $oldCfgVal
    $env:PYTHONDONTWRITEBYTECODE = $oldBytecode
    $env:SAU_BOOTSTRAP_MIGRATE = $oldMigrate
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}
