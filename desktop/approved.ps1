# Discovery, package fetches and defect receipts have fixed paths without query strings.
function Send-GatewayRequest($Client, [string]$Method, [Uri]$Url, $Body) {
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
        $request.Headers.Add('x-client-id',$env:SAU_CLIENT_ID)
        $request.Headers.Add('x-timestamp',$timestamp)
        $request.Headers.Add('x-hmac',$signature)
        return $Client.SendAsync($request,[Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
    } finally { $request.Dispose() }
}

function Install-Approved([string]$Root) {
    $Root = [IO.Path]::GetFullPath($Root)
    $state = Join-Path $Root 'state'
    [void][IO.Directory]::CreateDirectory($state)
    $idPath = Join-Path $state 'machine-id'
    if ($env:SAU_CLIENT_ID -and (Test-Path -LiteralPath $idPath) -and [IO.File]::ReadAllText($idPath).Trim() -cne $env:SAU_CLIENT_ID) {
        throw 'SAU_CLIENT_ID differs from the enrolled machine-id'
    }
    if ((Test-Path -LiteralPath (Join-Path $Root 'release-host.ps1')) -and
        (Test-Path -LiteralPath (Join-Path $Root 'program/runtime/Lib/site-packages/sau_worker/auth.py'))) {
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
    if ($env:SAU_CLIENT_ID -cnotmatch '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\z') {
        throw 'Set SAU_CLIENT_ID to the enrolled machine UUID'
    }
    if (!$env:SAU_CLIENT_SECRET -or [Convert]::ToBase64String([Convert]::FromBase64String($env:SAU_CLIENT_SECRET)) -cne $env:SAU_CLIENT_SECRET) {
        throw 'Set SAU_CLIENT_SECRET to the enrolled Base64 secret'
    }
    $body = @{machineId=$env:SAU_CLIENT_ID; target='windows-x86_64'}
    $existing = Test-Path -LiteralPath (Join-Path $Root 'program/package.sha256')
    if ($existing) {
        $body.sha256 = [IO.File]::ReadAllText((Join-Path $Root 'program/package.sha256')).Trim()
        $body.revision = ([IO.File]::ReadAllText((Join-Path $Root 'program/release.json')) | ConvertFrom-Json).revision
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
    try {
        $response = Send-GatewayRequest $client POST "$gateway/session/release/discover" $body
        try {
            [void]$response.EnsureSuccessStatusCode()
            $reply = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        } finally { $response.Dispose() }
        $a = if ($reply.assignment) { $reply.assignment } elseif (!$existing) { $reply.approved }
        if (!$a) { throw 'No eligible release yet; retry after the current batch' }
        if ($a.target -cne 'windows-x86_64' -or $a.revision -cnotmatch '^[0-9a-f]{40}$' -or
            $a.sha256 -cnotmatch '^[0-9a-f]{64}$' -or $a.url -cne ("/session/release/packages/" + $a.sha256)) {
            throw 'Invalid package source or pin'
        }
        $archive = Join-Path $dir ("sau-desktop-" + $a.revision + "-windows-x86_64.zip")
        $download = Send-GatewayRequest $client GET ($gateway+$a.url) $null
        [void]$download.EnsureSuccessStatusCode()
        $file = [IO.File]::Create($archive)
        try { $download.Content.CopyToAsync($file).GetAwaiter().GetResult() | Out-Null } finally { $file.Dispose(); $download.Dispose() }
        if ($reply.assignment) {
            $env:SAU_BOOTSTRAP_ASSIGNMENT = Join-Path $dir 'assignment.json'
            [IO.File]::WriteAllText($env:SAU_BOOTSTRAP_ASSIGNMENT, ($a | ConvertTo-Json -Compress))
        }
        & (Join-Path $PSScriptRoot 'bootstrap.ps1') -Revision $a.revision -Sha256 $a.sha256 -ArtifactDir $dir -InstallRoot $Root
    } catch {
        if ($reply.assignment -and $_.Exception.Message -eq 'Verified native package failed the paired worker/CLI check') {
            $defect = @{machineId=$body.machineId;releaseId=$a.releaseId;batchId=$a.batchId;phase='defect';reason=$_.Exception.Message}
            $report = Send-GatewayRequest $client POST "$gateway/session/release/progress" $defect
            try { [void]$report.EnsureSuccessStatusCode() } finally { $report.Dispose() }
        }
        throw
    } finally {
        $env:SAU_BOOTSTRAP_ASSIGNMENT = $oldAssignment
        $client.Dispose()
        Remove-Item -LiteralPath $dir -Recurse -Force
    }
}
