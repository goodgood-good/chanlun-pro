@echo off
setlocal EnableExtensions DisableDelayedExpansion

REM 切换到安装脚本所在的项目根目录。
set "ROOT_DIR=%~dp0"
cd /d "%ROOT_DIR%"
if errorlevel 1 goto :fail

REM 1. 安装 Poetry，与持续集成环境一致。PATH 中须已有受支持的 Python 3.10 或更高版本。
echo 1. Installing poetry...
python -m pip install poetry
if errorlevel 1 goto :fail

REM 2. 安装项目依赖，默认只安装核心组件。
REM    可选依赖组包括 hk、usmart、cn-extra 和 futures。
REM    例如使用 poetry install --extras hk --extras usmart。
REM          poetry install --all-extras
echo 2. Installing dependencies...
python -m poetry install
if errorlevel 1 goto :fail
python -m poetry run python -m playwright install chromium
if errorlevel 1 goto :fail

REM 3. 首次安装时从模板创建 config.py。
echo 3. Preparing config file...
if not exist "%ROOT_DIR%src\chanlun\config.py" (
    copy "%ROOT_DIR%src\chanlun\config.py.demo" "%ROOT_DIR%src\chanlun\config.py" >nul
    if errorlevel 1 goto :fail
)

REM 4. 设置 Python 模块搜索路径 PYTHONPATH。
set "PYTHONPATH=%ROOT_DIR%src"

REM 5. 运行环境检查。
echo 5. Running env check...
python -m poetry run python "%ROOT_DIR%check_env.py"
if errorlevel 1 goto :fail

echo Install complete.
pause
exit /b 0

:fail
echo Installation failed. See errors above.
exit /b 1
