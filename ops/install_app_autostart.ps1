[CmdletBinding(DefaultParameterSetName = 'App')]
param(
    [string]$ProjectRoot,
    [Parameter(ParameterSetName = 'App')]
    [Parameter(ParameterSetName = 'Qmt')]
    [Parameter(ParameterSetName = 'Web')]
    [ValidateRange(1, 65535)][int]$WebPort = 9900,
    [Parameter(ParameterSetName = 'App')]
    [Parameter(ParameterSetName = 'Qmt')]
    [Parameter(ParameterSetName = 'Web')]
    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')][string]$PremarketStart = '08:20',
    [Parameter(ParameterSetName = 'Qmt')][switch]$QmtOnly,
    [Parameter(ParameterSetName = 'Web')][switch]$WebOnly,
    [Parameter(Mandatory = $true, ParameterSetName = 'Frp')][switch]$FrpOnly,
    [Parameter(ParameterSetName = 'Frp')][ValidateRange(1, 8)][int]$PoolSize = 3,
    [Parameter(ParameterSetName = 'Frp')][ValidateRange(2, 60)][int]$PollSeconds = 10
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'deploy_common.ps1')
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = Split-Path -Parent $PSScriptRoot
}
$ProjectRoot = [IO.Path]::GetFullPath($ProjectRoot)
$qmtScript = Join-Path $ProjectRoot 'ops\manage_qmt_runtime.ps1'
$webScript = Join-Path $ProjectRoot 'ops\watch_web.ps1'
$frpScript = Join-Path $ProjectRoot 'ops\watch_frp_web_pool.ps1'
$required = if ($FrpOnly) {
    $frpScript
} elseif ($WebOnly) {
    $webScript
} elseif ($QmtOnly) {
    $qmtScript
} else {
    $qmtScript, $webScript
}
foreach ($file in $required) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "未找到任务入口：$file" }
}

# 沿用既有任务名。QMT 和 Web 按项目目录和端口区分，FRP 只按项目目录区分。
$base = $ProjectRoot.TrimEnd('\')
$scope = if ($FrpOnly) { $base.ToLowerInvariant() } else { '{0}|{1}' -f $base.ToUpperInvariant(), $WebPort }
$sha = [Security.Cryptography.SHA256]::Create()
try { $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($scope)) }
finally { $sha.Dispose() }
$token = ([BitConverter]::ToString($digest)).Replace('-', '').Substring(0, 12).ToLowerInvariant()
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

function Register-StartupTask {
    param(
        [string]$Name, [string]$ScriptPath, [string]$ScriptArguments, [string]$Description,
        [int]$IntervalMinutes = 5, [int]$RestartCount = 3, [TimeSpan]$TimeLimit = [TimeSpan]::Zero,
        [switch]$DelayLogon, [switch]$Premarket, [switch]$OwnProcessTree
    )
    $command = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" {1}' -f $ScriptPath, $ScriptArguments
    $action = New-NoConsoleTaskAction -ProjectRoot $ProjectRoot -Label $Name -FilePath 'powershell.exe' `
        -Argument $command -WorkingDirectory $ProjectRoot -OwnProcessTree:$OwnProcessTree
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $user
    if ($DelayLogon) { $logon.Delay = 'PT10S' }
    $triggers = @($logon)
    if ($Premarket) {
        $time = [datetime]::Today.Add([TimeSpan]::ParseExact($PremarketStart, 'hh\:mm', [Globalization.CultureInfo]::InvariantCulture))
        $triggers += New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $time
    }
    $triggers += New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -MultipleInstances IgnoreNew -RestartCount $RestartCount -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit $TimeLimit
    $options = @{}
    if ($Description) { $options.Description = $Description }
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $triggers -Principal $principal -Settings $settings @options -Force | Out-Null
    Start-ScheduledTask -TaskName $Name
}

if ($FrpOnly) {
    $name = "ChanlunFrpWebPool-$token"
    $arguments = '-ProjectRoot "{0}" -PoolSize {1} -PollSeconds {2}' -f $ProjectRoot, $PoolSize, $PollSeconds
    Register-StartupTask -Name $name -ScriptPath $frpScript -ScriptArguments $arguments -OwnProcessTree
    [pscustomobject]@{TaskName=$name; User=$user; PoolSize=$PoolSize; State=(Get-ScheduledTask -TaskName $name).State}
    return
}

if (-not $WebOnly) {
    $qmtTask = "ChanlunProQmtStartup-$token"
    Register-StartupTask -Name $qmtTask -ScriptPath $qmtScript -ScriptArguments '-Action Ensure -StartupTimeoutSeconds 120 -WarmupSeconds 0' `
        -DelayLogon -Premarket -IntervalMinutes 1 -TimeLimit (New-TimeSpan -Minutes 5) `
        -Description 'Ensure the configured QMT client and market-data catalog after sign-in, before trading and every minute.'
}
if (-not $QmtOnly) {
    $name = "ChanlunProWebWatchdog-$token"
    $arguments = '-ProjectRoot "{0}" -WebPort {1}' -f $ProjectRoot, $WebPort
    Register-StartupTask -Name $name -ScriptPath $webScript -ScriptArguments $arguments -Premarket -RestartCount 10 `
        -Description 'Keep the chanlun-pro chart Web service alive.'
    Write-Output ('WATCHDOG-INSTALLED task={0} user={1} port={2} premarket={3}' -f $name,$user,$WebPort,$PremarketStart)
}
if (-not $WebOnly) {
    Write-Output ('APP-AUTOSTART-INSTALLED user={0} qmt_task={1} web_port={2} premarket={3} recovery=1m' -f $user,$qmtTask,$WebPort,$PremarketStart)
}
