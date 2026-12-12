function ConvertTo-ProcessStartDate {
    [CmdletBinding()]
    param([Parameter(Mandatory = $true)][object]$Value)

    if ($Value -is [datetime]) {
        return [datetime]$Value
    }
    if ($Value -is [datetimeoffset]) {
        return ([datetimeoffset]$Value).LocalDateTime
    }

    $text = [string]$Value
    try {
        return [Management.ManagementDateTimeConverter]::ToDateTime($text)
    } catch {
        $parsed = [datetime]::MinValue
        if ([datetime]::TryParse($text, [ref]$parsed)) {
            return $parsed
        }
        throw "Unsupported process creation date: $text"
    }
}

function Test-WebWatchdogCommand {
    param(
        [string]$CommandLine,
        [Parameter(Mandatory = $true)][string]$ProjectRoot,
        [Parameter(Mandatory = $true)][int]$Port
    )
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $false }
    # 只接受本项目两种启动方式传递的独立参数，路径可含空格和方括号。
    $tokens = @([regex]::Matches($CommandLine, '"[^"]*"|[^\s"]+') | ForEach-Object { $_.Value.Trim('"') })
    $values = @{}
    for ($i = 0; $i -lt $tokens.Count; $i++) {
        $option = $tokens[$i]
        if ($option -in @('-Command', '-EncodedCommand', '-c', '-enc')) { return $false }
        if ($option -notin @('-File', '-ProjectRoot', '-WebPort')) { continue }
        if ($values.ContainsKey($option) -or $i + 1 -ge $tokens.Count) { return $false }
        $i++
        $values[$option] = $tokens[$i]
    }
    return (
        $values['-File'] -eq (Join-Path $ProjectRoot 'ops\watch_web.ps1') -and
        $values['-ProjectRoot'] -eq $ProjectRoot -and
        $values['-WebPort'] -eq [string]$Port
    )
}

function Resolve-DeploymentCatalogScope {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ProjectRoot,
        [Parameter(Mandatory = $true)][int]$Port,
        [Nullable[bool]]$ExplicitValue = $null
    )
    if ($null -ne $ExplicitValue) { return [bool]$ExplicitValue }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $scope = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($scope.schema -ne 'chanlun-web-watchdog-deployment-scope-v1' -or
        $scope.enable_full_symbol_catalog -isnot [bool] -or
        [int]$scope.web_port -ne $Port -or
        -not [string]::Equals(
            [IO.Path]::GetFullPath([string]$scope.project_root).TrimEnd('\'),
            [IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\'),
            [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Persisted deployment catalog scope does not match this application'
    }
    return [bool]$scope.enable_full_symbol_catalog
}

function Get-ApplicationFileSha256 {
    param([Parameter(Mandatory = $true)][string]$Path)

    # 使用框架原语而不是 Get-FileHash；后者属于 Microsoft.PowerShell.Utility，
    # 部分精简 Windows CI 环境即使存在 powershell.exe 也未必提供该命令。
    $stream = [IO.File]::Open(
        $Path,
        [IO.FileMode]::Open,
        [IO.FileAccess]::Read,
        [IO.FileShare]::ReadWrite
    )
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
        $stream.Dispose()
    }
}

function Get-ApplicationSourceRevision {
    param([Parameter(Mandatory = $true)][string]$Root)

    $headOutput = @(& git -C $Root rev-parse HEAD 2>$null)
    if ($LASTEXITCODE -ne 0 -or $headOutput.Count -eq 0) {
        throw 'unable to resolve deployment git revision'
    }
    $head = ([string]$headOutput[-1]).Trim()
    if ([string]::IsNullOrWhiteSpace($head)) {
        throw 'deployment git revision is empty'
    }

    $sourcePaths = @('src', 'web/chanlun_chart', 'ops', 'windows_run.bat')
    $paths = @(& git -C $Root -c core.quotePath=false ls-files --cached --others --exclude-standard -- @sourcePaths 2>$null)
    if ($LASTEXITCODE -ne 0) {
        throw 'unable to enumerate application source files'
    }
    $runtimeConfig = 'src/chanlun/config.py'
    if ((Test-Path -LiteralPath (Join-Path $Root $runtimeConfig) -PathType Leaf) -and $paths -notcontains $runtimeConfig) {
        $paths += $runtimeConfig
    }
    $paths = [string[]]@($paths | Sort-Object -Unique)
    # Sort-Object 受区域规则影响，显式使用序数排序。显式比较器确保
    # 部署与验证在不同运行时得到同一个源码身份。
    [Array]::Sort($paths, [StringComparer]::Ordinal)
    $existing = @($paths | Where-Object { Test-Path -LiteralPath (Join-Path $Root $_) -PathType Leaf })
    # 不把路径名通过管道送入原生程序。Windows PowerShell 5.1 可能在标准输入前加
    # BOM，Git 会把它当作首个路径的一部分，并仅在部分代码页下失败。直接计算
    # SHA-256 内容哈希可跨 PowerShell/Python 保持稳定，且仍绑定应用实际使用的字节。
    $hashByPath = @{}
    foreach ($path in $existing) {
        try {
            $hashByPath[$path] = Get-ApplicationFileSha256 -Path (Join-Path $Root $path)
        } catch {
            throw "unable to hash application source file '$path': $($_.Exception.Message)"
        }
    }
    $manifest = New-Object System.Collections.Generic.List[string]
    $manifest.Add("HEAD`t$head")
    foreach ($path in $paths) {
        $hash = if ($hashByPath.ContainsKey($path)) { $hashByPath[$path] } else { 'deleted' }
        # 这里必须使用双引号；PowerShell 单引号字符串会保留字面量 `t，不能生成制表符。
        $manifest.Add(("{0}`t{1}" -f $path, $hash))
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes(($manifest -join "`n"))
        $digest = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
    return ('{0}.tree.{1}' -f $head, $digest.Substring(0, 24))
}

# 保留既有的计划任务身份和进程生命周期设置。
function Get-NoConsoleLauncher {
    [CmdletBinding()]
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    $source = Join-Path $PSScriptRoot 'no_console_launcher.cs'
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $digest = $sha.ComputeHash([IO.File]::ReadAllBytes($source)) }
    finally { $sha.Dispose() }
    $version = ([BitConverter]::ToString($digest)).Replace('-', '').Substring(0, 20).ToLowerInvariant()
    # 将计划任务所需的程序保存在常规缓存清理范围之外。
    $directory = Join-Path $ProjectRoot 'ops\.runtime\no_console_launcher'
    [IO.Directory]::CreateDirectory($directory) | Out-Null
    $target = Join-Path $directory ('no-console-{0}.exe' -f $version)
    if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {
        $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
        if (-not (Test-Path -LiteralPath $compiler)) {
            $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
        }
        if (-not (Test-Path -LiteralPath $compiler)) { throw 'Windows .NET Framework C# compiler is unavailable' }
        $temporary = Join-Path $directory ('build-{0}.exe' -f [guid]::NewGuid().ToString('N'))
        $info = New-Object Diagnostics.ProcessStartInfo
        $info.FileName = $compiler
        $info.Arguments = '/nologo /target:winexe /optimize+ /out:"{0}" "{1}"' -f $temporary, $source
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $build = [Diagnostics.Process]::Start($info)
        try {
            $output = $build.StandardOutput.ReadToEnd()
            $errors = $build.StandardError.ReadToEnd()
            $build.WaitForExit()
            if ($build.ExitCode -ne 0) { throw ('No-console launcher compilation failed: {0} {1}' -f $output, $errors) }
            try { [IO.File]::Move($temporary, $target) }
            catch { if (-not (Test-Path -LiteralPath $target)) { throw } }
        } finally {
            $build.Dispose()
            if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
        }
    }
    return [IO.Path]::GetFullPath($target)
}

function Resolve-NoConsoleExecutable {
    param([Parameter(Mandatory=$true)][string]$FilePath)
    if ([IO.Path]::IsPathRooted($FilePath)) { return $FilePath }
    return (Get-Command -Name $FilePath -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}

function New-NoConsoleTaskAction {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory=$true)][string]$ProjectRoot,
        [Parameter(Mandatory=$true)][string]$FilePath,
        [Parameter(Mandatory=$true)][string]$Argument,
        [Parameter(Mandatory=$true)][string]$Label,
        [switch]$OwnProcessTree,
        [string]$WorkingDirectory = $ProjectRoot
    )
    $launcher = Get-NoConsoleLauncher -ProjectRoot $ProjectRoot
    $executable = Resolve-NoConsoleExecutable -FilePath $FilePath
    $safeLabel = $Label -replace '[^a-zA-Z0-9_.-]', '_'
    $prefix = Join-Path $ProjectRoot ('ops\logs\no_console\{0}' -f $safeLabel)
    [IO.Directory]::CreateDirectory((Split-Path -Parent $prefix)) | Out-Null
    $mode = if ($OwnProcessTree) { '--tree ' } else { '' }
    New-ScheduledTaskAction -Execute $launcher `
        -Argument ('{0}"{1}" "{2}" {3}' -f $mode, $prefix, $executable, $Argument) `
        -WorkingDirectory $WorkingDirectory
}

function Start-NoConsoleProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory=$true)][string]$ProjectRoot,
        [Parameter(Mandatory=$true)][string]$FilePath,
        [Parameter(Mandatory=$true)][string[]]$ArgumentList,
        [Parameter(Mandatory=$true)][string]$RedirectStandardOutput,
        [Parameter(Mandatory=$true)][string]$RedirectStandardError,
        [string]$WorkingDirectory = $ProjectRoot
    )
    if (-not ('Chanlun.Operations.NoConsoleLauncher' -as [type])) {
        [void][Reflection.Assembly]::LoadFrom((Get-NoConsoleLauncher -ProjectRoot $ProjectRoot))
    }
    $executable = Resolve-NoConsoleExecutable -FilePath $FilePath
    return [Chanlun.Operations.NoConsoleLauncher]::Start($executable,
        ($ArgumentList -join ' '), $WorkingDirectory, $RedirectStandardOutput, $RedirectStandardError)
}

# 使用 Windows 任务计划程序独立执行部署，部署进程不依附启动它的终端。
function Invoke-IndependentDeployment {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory=$true)][string]$ScriptPath,
        [Parameter(Mandatory=$true)][string]$ProjectRoot,
        [Parameter(Mandatory=$true)][string[]]$WorkerArguments,
        [Parameter(Mandatory=$true)][int]$TimeoutSeconds
    )
    $taskName = 'ChanlunProDeployment-' + [guid]::NewGuid().ToString('N')
    $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $taskAction = New-NoConsoleTaskAction -ProjectRoot $ProjectRoot -Label $taskName -FilePath 'powershell.exe' `
        -Argument ($WorkerArguments -join ' ') -WorkingDirectory $ProjectRoot
    $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Seconds ($TimeoutSeconds + 300)) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $taskName -Action $taskAction -Principal $principal -Settings $settings `
        -Description ('Independent chanlun deployment: ' + $ScriptPath) -Force | Out-Null
    $requestedAt = Get-Date
    try {
        Start-ScheduledTask -TaskName $taskName
        $deadline = $requestedAt.AddSeconds($TimeoutSeconds + 300)
        while ((Get-Date) -lt $deadline) {
            $task = Get-ScheduledTask -TaskName $taskName
            $info = Get-ScheduledTaskInfo -TaskName $taskName
            if ($info.LastRunTime -ge $requestedAt.AddSeconds(-1) -and [string]$task.State -eq 'Ready') {
                return [int]$info.LastTaskResult
            }
            Start-Sleep -Milliseconds 500
        }
        throw ('Independent deployment is still running; inspect ops/logs. Task: ' + $taskName)
    } finally {
        # 已确认任务完成后才移除。不得停止仍在执行的部署，也不得把长期运行的子服务纳入调用方的作业。
        $remaining = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if ($remaining -and [string]$remaining.State -ne 'Running') {
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
        }
    }
}
