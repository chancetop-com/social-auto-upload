# Discovery and defect receipts have fixed paths without query strings.
function Send-GatewayRequest($Client, [string]$Method, [Uri]$Url, $Body, [string]$SessionToken = '') {
    $timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds().ToString([Globalization.CultureInfo]::InvariantCulture)
    $message = "$Method`n$($Url.DnsSafeHost.ToLowerInvariant())`n$($Url.AbsolutePath)`n$timestamp"
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($Method),$Url)
    try {
        if ($null -ne $Body) {
            $json = $Body | ConvertTo-Json -Compress
            $message += "`n" + $json
            $request.Content = [Net.Http.StringContent]::new($json,[Text.Encoding]::UTF8,'application/json')
        }
        $hmac = [Security.Cryptography.HMACSHA256]::new([Convert]::FromBase64String($env:SAU_CLIENT_SECRET))
        try { $signature = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($message))) }
        finally { $hmac.Dispose() }
        if ($env:SAU_CLIENT_ID) { $request.Headers.Add('x-client-id',$env:SAU_CLIENT_ID) }
        $request.Headers.Add('x-timestamp',$timestamp)
        $request.Headers.Add('x-hmac',$signature)
        if ($SessionToken) { $request.Headers.Add('x-session-token',$SessionToken) }
        return $Client.SendAsync($request,[Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
    } finally { $request.Dispose() }
}

function Test-InstallLockFree([string]$StateDir) {
    # desktop.py takes state/install.lock around the program switch; never rob
    # a live installer of its .install-backup.
    $lockPath = Join-Path $StateDir 'install.lock'
    if (!(Test-Path -LiteralPath $lockPath -PathType Leaf)) { return $true }
    $stream = $null
    try {
        $stream = [IO.File]::Open($lockPath, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
        try {
            $stream.Lock(0, 1)
            $stream.Unlock(0, 1)
            return $true
        } catch [IO.IOException] {
            return $false
        }
    } catch [IO.IOException] {
        return $false
    } finally {
        if ($stream) { $stream.Dispose() }
    }
}

function Write-AtomicText([string]$Path, [string]$Value) {
    $dir = Split-Path -Parent $Path
    $tmp = Join-Path $dir ('.' + (Split-Path -Leaf $Path) + '.' + [Guid]::NewGuid().ToString('N'))
    try {
        $utf8NoBom = [Text.UTF8Encoding]::new($false)
        [IO.File]::WriteAllText($tmp, $Value, $utf8NoBom)
        if (Test-Path -LiteralPath $Path -PathType Leaf) {
            [IO.File]::Replace($tmp, $Path, $null)
        } else {
            [IO.File]::Move($tmp, $Path)
        }
    } finally {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
}

function Install-Approved([string]$Root) {
    $Root = [IO.Path]::GetFullPath($Root)
    $state = Join-Path $Root 'state'
    [void][IO.Directory]::CreateDirectory($state)
    $idPath = Join-Path $state 'machine-id'
    $tokenPath = Join-Path $state 'session-token'
    $migrating = ($env:SAU_BOOTSTRAP_MIGRATE -eq '1')
    $program = Join-Path $Root 'program'
    if (!(Test-Path -LiteralPath $program -PathType Container) -and
        (Test-Path -LiteralPath (Join-Path $Root 'cli-service.cmd') -PathType Leaf)) {
        if (!(Test-InstallLockFree $state)) {
            throw 'Another installer is active; retry after it finishes'
        }
        $backups = @((Join-Path $Root '.install-backup'))
        $backups += @(Get-ChildItem -LiteralPath $Root -Directory -Filter '.install-*' -ErrorAction SilentlyContinue |
            ForEach-Object { Join-Path $_.FullName 'previous-program' })
        foreach ($backup in $backups) {
            if ((Test-Path -LiteralPath (Join-Path $backup 'release.json') -PathType Leaf) -and
                !((Get-Item -LiteralPath $backup -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                Move-Item -LiteralPath $backup -Destination $program
                break
            }
        }
    }
    if (Test-Path -LiteralPath (Join-Path $Root 'cli-service.cmd') -PathType Leaf) {
        if (!(Test-Path -LiteralPath (Join-Path $Root 'release-host.ps1')) -or
            (!(Test-Path -LiteralPath (Join-Path $program 'release.revision')) -and
             !(Test-Path -LiteralPath (Join-Path $program 'package.sha256')))) {
            throw 'This directory requires a fresh signed desktop installation'
        }
        if (!(Test-Path -LiteralPath (Join-Path $program 'release.revision'))) { $migrating = $true }
        $pyExe = @(
            (Join-Path $program 'runtime\Scripts\python.exe'),
            (Join-Path $program 'runtime\python.exe')
        ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        $supportsSessionToken = $false
        if (!$migrating -and $pyExe) {
            $previous = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                & $pyExe -IB -c "import sau_worker.auth as a, sys; sys.exit(0 if 'session_token' in getattr(a.GatewayAuth, '__dataclass_fields__', {}) else 1)" 2>$null
                $supportsSessionToken = ($LASTEXITCODE -eq 0)
            } finally {
                $ErrorActionPreference = $previous
            }
        }
        if (!$migrating -and $supportsSessionToken) {
            $previous = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                & (Join-Path $Root 'cli-service.cmd') start
                $startCode = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $previous
            }
            if ($startCode -ne 0) { throw "Installed worker could not start" }
            return
        }
        $migrating = $true
    }
    $gateway = if ($env:SAU_GATEWAY_URL) { $env:SAU_GATEWAY_URL.TrimEnd('/') } else { 'https://publish-task-gateway-web-api.connexup-dev.net' }
    $uri = [Uri]$gateway
    if (!$uri.IsAbsoluteUri -or !$uri.Host -or $uri.UserInfo -or $uri.Query -or $uri.Fragment -or
        ($uri.Scheme -ne 'https' -and !($uri.Scheme -eq 'http' -and $uri.Host -in @('localhost','127.0.0.1','[::1]')))) {
        throw 'Invalid Gateway origin'
    }
    if (!$env:SAU_CLIENT_SECRET -or [Convert]::ToBase64String([Convert]::FromBase64String($env:SAU_CLIENT_SECRET)) -cne $env:SAU_CLIENT_SECRET) {
        throw 'Set SAU_CLIENT_SECRET to the enrolled Base64 secret'
    }
    $machineId = if (Test-Path -LiteralPath $idPath -PathType Leaf) {
        $existingId = [IO.File]::ReadAllText($idPath).Trim()
        if ($existingId -cnotmatch '^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$') {
            throw 'Invalid machine-id on disk'
        }
        $existingId
    } else {
        $newId = [Guid]::NewGuid().ToString('D').ToLowerInvariant()
        Write-AtomicText $idPath $newId
        $newId
    }
    Add-Type -AssemblyName System.Net.Http
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromMinutes(15)
    $dir = Join-Path $Root ('.approval.' + [Guid]::NewGuid())
    [void][IO.Directory]::CreateDirectory($dir)
    $oldAssignment = $env:SAU_BOOTSTRAP_ASSIGNMENT
    $oldMachineId = $env:SAU_BOOTSTRAP_MACHINE_ID
    $oldSessionToken = $env:SAU_BOOTSTRAP_SESSION_TOKEN
    $oldMigrate = $env:SAU_BOOTSTRAP_MIGRATE
    try {
        $existingToken = ""
        if (Test-Path -LiteralPath $tokenPath -PathType Leaf) {
            $existingToken = [IO.File]::ReadAllText($tokenPath).Trim()
            if ($existingToken -cnotmatch '^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$') {
                throw 'Invalid session-token on disk'
            }
        }
        $authBody = @{device_id=$machineId; version='bootstrap'}
        if ($existingToken) { $authBody.token = $existingToken }
        $authResp = Send-GatewayRequest $client POST "$gateway/session" $authBody
        try {
            [void]$authResp.EnsureSuccessStatusCode()
            $authReply = $authResp.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
            $issuedToken = [string]$authReply.token
            if ($issuedToken -cnotmatch '^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$') {
                throw 'Invalid session token'
            }
            Write-AtomicText $tokenPath $issuedToken
            $sessionToken = $issuedToken
        } finally { $authResp.Dispose() }
        $env:SAU_BOOTSTRAP_MACHINE_ID = $machineId
        $env:SAU_BOOTSTRAP_SESSION_TOKEN = $sessionToken
        $env:SAU_BOOTSTRAP_MIGRATE = if ($migrating) { '1' } else { '0' }
        $body = @{machineId=$machineId; target='windows-x86_64'}
        $revPath = Join-Path $Root 'program\release.revision'
        $manifestPath = Join-Path $Root 'program\release.json'
        $currentRev = ''
        if (Test-Path -LiteralPath $revPath -PathType Leaf) {
            $currentRev = [IO.File]::ReadAllText($revPath).Trim()
        } elseif (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
            try { $currentRev = [string](Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json).revision } catch { $currentRev = '' }
        }
        if ($currentRev -cmatch '^[0-9a-f]{40}$') {
            $body.revision = $currentRev
        }
        $response = Send-GatewayRequest $client POST "$gateway/session/release/discover" $body $sessionToken
        try {
            [void]$response.EnsureSuccessStatusCode()
            $reply = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        } finally { $response.Dispose() }
        $a = if ($reply.assignment) { $reply.assignment } else { $reply.approved }
        if (!$a) { throw 'No eligible release yet; retry after the current batch' }
        if ($a.target -cne 'windows-x86_64' -or $a.revision -cnotmatch '^[0-9a-f]{40}$') {
            throw 'Invalid release revision or target'
        }
        if ($reply.assignment) {
            $env:SAU_BOOTSTRAP_ASSIGNMENT = Join-Path $dir 'assignment.json'
            [IO.File]::WriteAllText($env:SAU_BOOTSTRAP_ASSIGNMENT, ($a | ConvertTo-Json -Compress))
        }
        & (Join-Path $PSScriptRoot 'bootstrap.ps1') -Revision $a.revision -InstallRoot $Root
    } catch {
        if ($reply.assignment -and $_.Exception.Message -eq 'Verified native release failed the paired worker/CLI check') {
            $defect = @{machineId=$body.machineId;releaseId=$a.releaseId;batchId=$a.batchId;phase='defect';reason=$_.Exception.Message}
            $report = Send-GatewayRequest $client POST "$gateway/session/release/progress" $defect $sessionToken
            try { [void]$report.EnsureSuccessStatusCode() } finally { $report.Dispose() }
        }
        throw
    } finally {
        $env:SAU_BOOTSTRAP_ASSIGNMENT = $oldAssignment
        $env:SAU_BOOTSTRAP_MACHINE_ID = $oldMachineId
        $env:SAU_BOOTSTRAP_SESSION_TOKEN = $oldSessionToken
        $env:SAU_BOOTSTRAP_MIGRATE = $oldMigrate
        $client.Dispose()
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
