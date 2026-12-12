@echo off
setlocal EnableExtensions DisableDelayedExpansion

REM 通过受控重启入口启动，核验服务就绪状态、代码版本和端口归属后再打开浏览器。双击启动使用有限的等待时间。
set "ROOT_DIR=%~dp0"
cd /d "%ROOT_DIR%"
if errorlevel 1 exit /b 1

set "RESTART_SCRIPT=%ROOT_DIR%ops\restart_web.ps1"
if exist "%RESTART_SCRIPT%" goto :restart
echo ERROR: managed restart script not found: %RESTART_SCRIPT%
exit /b 1

:restart
REM 这是用户使用的完整启动入口。直接执行不带参数的 PowerShell 脚本时，默认只核验 12 个标的，便于快速验证代码变更。
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%RESTART_SCRIPT%" -EnableFullSymbolCatalog -OpenBrowser
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" echo ERROR: managed web restart failed with exit code %EXIT_CODE%.
exit /b %EXIT_CODE%
