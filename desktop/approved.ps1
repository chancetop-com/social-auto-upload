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

function Install-Approved([string]$Root) {
    $Root = [IO.Path]::GetFullPath($Root)
    $state = Join-Path $Root 'state'
    [void][IO.Directory]::CreateDirectory($state)
    $idPath = Join-Path $state 'machine-id'
    $tokenPath = Join-Path $state 'session-token'
    if (Test-Path -LiteralPath (Join-Path $Root 'cli-service.cmd') -PathType Leaf) {
        if (!(Test-Path -LiteralPath (Join-Path $Root 'release-host.ps1')) -or
            !(Test-Path -LiteralPath (Join-Path $Root 'program/release.revision'))) {
            throw 'This directory requires a fresh signed desktop installation'
        }
        & (Join-Path $Root 'cli-service.cmd') start
        if ($LASTEXITCODE -ne 0) { throw "Installed worker could not start" }
        return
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
        [IO.File]::ReadAllText($idPath).Trim()
    } else {
        [Guid]::NewGuid().ToString('D')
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
    try {
        $sessionToken = if (Test-Path -LiteralPath $tokenPath -PathType Leaf) {
            [IO.File]::ReadAllText($tokenPath).Trim()
        } else {
            $authResp = Send-GatewayRequest $client POST "$gateway/auth/session" @{deviceId=$machineId}
            try {
                [void]$authResp.EnsureSuccessStatusCode()
                $authReply = $authResp.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
                $authReply.token
            } finally { $authResp.Dispose() }
        }
        $env:SAU_BOOTSTRAP_MACHINE_ID = $machineId
        $env:SAU_BOOTSTRAP_SESSION_TOKEN = $sessionToken
        $body = @{machineId=$machineId; target='windows-x86_64'}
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
        $client.Dispose()
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
