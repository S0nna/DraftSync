$ErrorActionPreference = 'Stop'
$directory = Join-Path $env:USERPROFILE '.draftsync-pilot'
$identity = Join-Path $env:USERPROFILE '.ssh\draftsync_pilot_ed25519'
$knownHosts = Join-Path $directory 'known_hosts'
$log = Join-Path $directory 'monitor.log'
$statusPath = Join-Path $directory 'status.json'
$previous = $null
if (Test-Path -LiteralPath $statusPath) {
    try { $previous = Get-Content -Raw -LiteralPath $statusPath | ConvertFrom-Json }
    catch { Add-Content -LiteralPath $log -Value ("{0} Invalid previous monitor status: {1}" -f (Get-Date -Format o), $_.Exception.Message) }
}
function Show-PilotAlert([string]$title, [string]$message) {
    Add-Type -AssemblyName System.Windows.Forms
    $window = New-Object System.Windows.Forms.Form
    $window.TopMost = $true
    $window.ShowInTaskbar = $false
    $window.Opacity = 0
    try {
        $window.Show()
        $window.Activate()
        [System.Windows.Forms.MessageBox]::Show($window, $message, $title, 'OK', 'Error') | Out-Null
    } finally { $window.Dispose() }
}
$service = 'unreachable'
$authentication = 'unknown'
try {
    $result = & ssh.exe -i $identity -o BatchMode=yes -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$knownHosts" -o ConnectTimeout=10 server@10.0.0.111 'systemctl --user is-active draftsync-collector.service; test -f ~/draftsync-pilot/collector-data/auth-failure.json && echo AUTH || echo OK' 2>&1
    if ($LASTEXITCODE -ne 0) { throw "Cannot query the pilot (SSH exit $LASTEXITCODE): $result" }
    if ($result.Count -ne 2 -or $result[1] -notin @('AUTH', 'OK')) { throw "Unexpected pilot status: $result" }
    $service = "$($result[0])"
    $authentication = "$($result[1])"
} catch {
    Add-Content -LiteralPath $log -Value ("{0} {1}" -f (Get-Date -Format o), $_.Exception.Message)
}
$now = Get-Date
$unhealthySince = $null
$serviceAlerted = $false
if ($service -ne 'active') {
    if ($previous -and $previous.unhealthySince) {
        try { $unhealthySince = [datetime]::Parse($previous.unhealthySince) } catch { $unhealthySince = $now }
        $serviceAlerted = $previous.serviceAlerted -eq $true
    } else { $unhealthySince = $now }
}
$state = @{ checked = $now.ToString('o'); service = $service; authentication = $authentication
    unhealthySince = if ($unhealthySince) { $unhealthySince.ToString('o') } else { $null }
    serviceAlerted = $serviceAlerted }
$state | ConvertTo-Json | Set-Content -LiteralPath $statusPath
if ($authentication -eq 'AUTH') {
    Show-PilotAlert 'DraftSync: Riot authentication failed' 'Riot rejected the collector API key (HTTP 401 or 403). Replace the key on the Linux pilot machine. This message returns until a Riot request succeeds.'
} elseif ($unhealthySince -and -not $serviceAlerted -and ($now - $unhealthySince).TotalMinutes -ge 10) {
    $state.serviceAlerted = $true
    $state | ConvertTo-Json | Set-Content -LiteralPath $statusPath
    Show-PilotAlert 'DraftSync: collector needs attention' 'The pilot service has been inactive or unreachable for at least 10 minutes. Check the Linux service and network. This does not indicate that the Riot API key needs replacing.'
}
if ($service -eq 'unreachable') { exit 1 }
