from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows 的文件共享语义")
def test_qmt_log_rotation_preserves_the_writing_handle(tmp_path):
    manager = Path(__file__).resolve().parents[1] / "ops/manage_qmt_runtime.ps1"
    check = tmp_path / "rotate.ps1"
    check.write_text(
        r"""param([string]$Manager)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$tree = [Management.Automation.Language.Parser]::ParseFile($Manager, [ref]$tokens, [ref]$errors)
if ($errors) { throw $errors[0] }
# 单独载入轮转函数，避免启动真实行情客户端。
$rotation = $tree.EndBlock.Statements | Where-Object Name -eq 'Invoke-QmtTaskLogRotation'
. ([scriptblock]::Create($rotation.Extent.Text))
$dir = New-Item -ItemType Directory -Path (Join-Path $PSScriptRoot 'no_console')
$log = Join-Path $dir.FullName 'ChanlunProQmtStartup-123456789abc.stdout.log'
foreach ($round in 1, 2) {
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $writer = [IO.File]::Open($log, [IO.FileMode]::Create, [IO.FileAccess]::Write, $share)
    try {
        $writer.SetLength(8MB)
        [void]$writer.Seek(0, [IO.SeekOrigin]::End)
        Invoke-QmtTaskLogRotation $PSScriptRoot
        $writer.WriteByte([byte]$round)
    } finally { $writer.Dispose() }
    if ([IO.File]::Exists($log)) { throw '当前路径未轮转' }
    $reader = [IO.File]::OpenRead($log + '.1')
    try {
        [void]$reader.Seek(-1, [IO.SeekOrigin]::End)
        if ($reader.Length -ne 8MB + 1 -or $reader.ReadByte() -ne $round) { throw '轮转丢失最后一次写入' }
    } finally { $reader.Dispose() }
}
[IO.File]::WriteAllText($log, 'small')
Invoke-QmtTaskLogRotation $PSScriptRoot
if ([IO.File]::ReadAllText($log) -ne 'small') { throw '未达到阈值的文件被轮转' }
""",
        encoding="utf-8-sig",
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(check), str(manager)],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )
