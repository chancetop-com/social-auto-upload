[CmdletBinding(DefaultParameterSetName='Approved')]
param(
    [Parameter(Mandatory,ParameterSetName='Pinned')][ValidatePattern('^[0-9a-f]{40}$')][string]$Revision,
    [Parameter(ParameterSetName='Approved')][switch]$Approved,
    [switch]$Migrate,
    [string]$InstallRoot = (Join-Path $env:LOCALAPPDATA 'social-auto-upload')
)
$ErrorActionPreference = 'Stop'

function Assert-UvInstall([int]$Code, [string]$ErrPath, [string]$Fallback) {
    $detail = if (Test-Path -LiteralPath $ErrPath -PathType Leaf) { Get-Content -LiteralPath $ErrPath -Raw } else { '' }
    if ($detail) { [Console]::Error.Write($detail) }
    if ($Code -eq 0) { return }
    if ($detail -match '(?i)hash mismatch|hashes are required|missing a hash|does not match the hashes|does not match the expected hash|invalid requirement|failed to parse|no solution found|no wheels with a matching|no matching distribution|unsatisfiable|pyproject\.toml|build backend returned an error') {
        throw 'Verified native release failed the paired worker/CLI check'
    }
    throw $Fallback
}

$nativeCpu = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($nativeCpu -ne 'AMD64') { throw "Unsupported Windows architecture: $nativeCpu" }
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

$uvBin = if ($env:SAU_UV_BIN) { $env:SAU_UV_BIN } else {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { $cmd.Source } else {
        $cand = @((Join-Path $env:USERPROFILE '.local/bin/uv.exe'), (Join-Path $env:LOCALAPPDATA 'uv/uv.exe')) | Where-Object { Test-Path $_ } | Select-Object -First 1
        if (!$cand) { throw 'uv not found; install uv or set SAU_UV_BIN' }
        $cand
    }
}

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
        & git init --bare $cache | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'git init --bare failed' }
    }
    & git --git-dir $cache cat-file -e "$Revision^{commit}" 2>$null
    if ($LASTEXITCODE -ne 0) {
        & git --git-dir $cache fetch --depth=1 $repoUrl $Revision 2>$null
        if ($LASTEXITCODE -ne 0) {
            & git --git-dir $cache fetch $repoUrl '+refs/heads/*:refs/remotes/origin/*' '+refs/tags/*:refs/tags/*'
            if ($LASTEXITCODE -ne 0) { throw 'Git fetch failed for release revision' }
        }
        & git --git-dir $cache cat-file -e "$Revision^{commit}"
        if ($LASTEXITCODE -ne 0) { throw 'Release commit not found in repository' }
    }
    $zip = Join-Path $stage 'source.zip'
    & git --git-dir $cache archive --format=zip --output $zip $Revision
    if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $source)

    $lock = Join-Path $source 'desktop/requirements.lock'
    if (!(Test-Path -LiteralPath $lock) -or !(Test-Path -LiteralPath (Join-Path $source 'pyproject.toml')) -or !(Test-Path -LiteralPath (Join-Path $source 'cli-service/pyproject.toml'))) {
        throw 'Verified native release failed the paired worker/CLI check'
    }
    $pyVer = if ($env:SAU_PYTHON_VERSION) { $env:SAU_PYTHON_VERSION } else { '3.11' }
    $runtime = Join-Path $image 'runtime'
    & $uvBin venv --no-config --python $pyVer $runtime
    if ($LASTEXITCODE -ne 0) { throw 'uv venv failed' }
    $py = Join-Path $runtime 'Scripts/python.exe'
    $pipArgs = @('pip', 'install', '--no-config', '--python', $py, '--only-binary', ':all:', '--require-hashes', '-r', $lock)
    if ($env:SAU_PIP_INDEX_URL) { $pipArgs += @('--default-index', $env:SAU_PIP_INDEX_URL) }
    $uvErr = Join-Path $stage 'uv.err'
    & $uvBin @pipArgs 2>$uvErr
    Assert-UvInstall $LASTEXITCODE $uvErr 'uv pip install dependencies failed'
    $localArgs = @('pip', 'install', '--no-config', '--python', $py, '--no-deps')
    if ($env:SAU_PIP_INDEX_URL) { $localArgs += @('--default-index', $env:SAU_PIP_INDEX_URL) }
    $localArgs += @($source, (Join-Path $source 'cli-service'))
    & $uvBin @localArgs 2>$uvErr
    Assert-UvInstall $LASTEXITCODE $uvErr 'uv pip install local packages failed'
    $ver = (& $py -IB -c 'import sau_worker; print(sau_worker.__version__)').Trim()
    if ($LASTEXITCODE -ne 0 -or !$ver) { throw 'Verified native release failed the paired worker/CLI check' }
    $manifest = @{schema=1; revision=$Revision; target=$target; version=$ver} | ConvertTo-Json -Compress
    [IO.File]::WriteAllText((Join-Path $image 'release.json'), $manifest)
    if ($env:SAU_BOOTSTRAP_ASSIGNMENT) {
        try {
            & $py -IB -m sau_worker.desktop _verify $Revision $target
            if ($LASTEXITCODE -ne 0) { throw 'Probe failed' }
        } catch { throw 'Verified native release failed the paired worker/CLI check' }
    }
    & $py -IB -m sau_worker.desktop install $InstallRoot $Revision $target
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
