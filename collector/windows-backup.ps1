$ErrorActionPreference = 'Stop'
$directory = Join-Path $env:USERPROFILE '.draftsync-pilot'
$identity = Join-Path $env:USERPROFILE '.ssh\draftsync_pilot_ed25519'
$knownHosts = Join-Path $directory 'known_hosts'
$backup = Join-Path $directory 'collector-backup.tar.gz'
$temporary = Join-Path $directory 'collector-backup.download'
$log = Join-Path $directory 'backup.log'
$sshOptions = @('-i', $identity, '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', "UserKnownHostsFile=$knownHosts", '-o', 'ConnectTimeout=10')
try {
    $result = & ssh.exe @sshOptions server@10.0.0.111 'cd ~/draftsync-pilot && ./node-runtime/bin/node collector/backup.mjs collector-backup.tar.gz && sha256sum collector-backup.tar.gz' 2>&1
    if ($LASTEXITCODE -ne 0) { throw "Remote backup failed: $result" }
    $hashLine = $result | Where-Object { $_ -match '^[a-f0-9]{64}  collector-backup\.tar\.gz$' } | Select-Object -Last 1
    if (-not $hashLine) { throw 'Remote backup did not provide a valid checksum.' }
    $expectedHash = $hashLine.Substring(0, 64)
    & scp.exe @sshOptions 'server@10.0.0.111:draftsync-pilot/collector-backup.tar.gz' $temporary
    if ($LASTEXITCODE -ne 0) { throw "Backup download failed (scp exit $LASTEXITCODE)." }
    $actualHash = (Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash
    if ($actualHash -ne $expectedHash) { throw 'Backup checksum mismatch; previous backup retained.' }
    Move-Item -LiteralPath $temporary -Destination $backup -Force
    Add-Content -LiteralPath $log -Value ("{0} Backup verified: {1}" -f (Get-Date -Format o), $backup)
} catch {
    Add-Content -LiteralPath $log -Value ("{0} ERROR: {1}" -f (Get-Date -Format o), $_.Exception.Message)
    exit 1
}
