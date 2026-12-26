@echo off
setlocal
rem Windows 的 nul 会关闭所有 pip 配置文件，安装位置仅由所选解释器决定。
set "PIP_CONFIG_FILE=nul"
chcp 65001 >nul
pushd "%~dp0.." || exit /b 1
set "APP_PYTHON=python"

echo 天气健康风险预测系统
echo 正在检查 Python 环境...
"%APP_PYTHON%" --version >nul 2>&1
if errorlevel 1 set "APP_PYTHON=.venv\Scripts\python.exe"
"%APP_PYTHON%" --version
if errorlevel 1 (
    echo [错误] 未找到 Python，请先安装 Python 3.12。
    goto :failed
)

rem 先离线核对整个依赖清单。需要安装时，只写项目自己的虚拟环境。
echo 正在检查依赖包...
call :check_deps
if not errorlevel 1 goto :database
set "APP_PYTHON=.venv\Scripts\python.exe"
if not exist "%APP_PYTHON%" (
    python -m venv ".venv"
    if errorlevel 1 goto :failed
)
call :check_deps
if errorlevel 1 (
    "%APP_PYTHON%" -m pip --isolated --disable-pip-version-check install -r requirements.txt
    if errorlevel 1 goto :failed
)

:database
echo 正在检查数据库...
"%APP_PYTHON%" -m flask --app app init-db --if-new
if errorlevel 1 goto :failed

echo 正在启动 Flask 应用...
echo 管理员账号和密码请通过安全方式初始化。
echo 按 Ctrl+C 停止服务器。
"%APP_PYTHON%" app.py
if errorlevel 1 goto :failed
pause
popd
exit /b 0

:failed
echo [错误] 启动失败，请查看上方的错误说明。
pause
popd
exit /b 1

:check_deps
"%APP_PYTHON%" -m pip --isolated --disable-pip-version-check install --dry-run --no-index -r requirements.txt >nul 2>&1
exit /b %errorlevel%
