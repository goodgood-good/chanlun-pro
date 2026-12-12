"""只解析运维脚本并测试纯函数，离线测试不操作进程和计划任务。"""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_deployment_scripts_match_exact_watchdog_scope(shell):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} unavailable")
    check = r'''
    $ErrorActionPreference = 'Stop'
    foreach ($file in Get-ChildItem -LiteralPath ops -Filter '*.ps1') {
        $issues = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$null, [ref]$issues)
        if ($issues.Count) { throw "$($file.Name): $issues" }
    }
    . .\ops\deploy_common.ps1
    $root = Join-Path $PWD 'test project [2]'
    $line = 'powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}\ops\watch_web.ps1" -ProjectRoot "{0}" -WebPort 9900' -f $root
    if (-not (Test-WebWatchdogCommand $line $root 9900)) { throw 'quoted paths' }
    if (Test-WebWatchdogCommand $line $root 990) { throw 'partial port' }
    if (Test-WebWatchdogCommand ($line + ' -WebPort 123') $root 9900) { throw 'duplicate port' }
    if (Test-WebWatchdogCommand ($line.Replace('watch_web.ps1','watch_web.ps1.old')) $root 9900) { throw 'wrong script' }
    if (Test-WebWatchdogCommand ($line.Replace(' -File ', ' -Command -File ')) $root 9900) { throw 'non-file invocation' }
    if (Test-WebWatchdogCommand ($line.Replace('[2]" -WebPort','[2]extra" -WebPort')) $root 9900) { throw 'wrong root' }
    if (Test-WebWatchdogCommand '' $root 9900) { throw 'inaccessible command line' }
    '''
    subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", check],
                   cwd=Path(__file__).parents[1], check=True, timeout=30)
