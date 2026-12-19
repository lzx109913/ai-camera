@echo off
chcp 65001 >nul
title AI Camera 一键安装
cd /d "%~dp0"
setlocal EnableExtensions

echo.
echo ============================================
echo   AI Camera 一键安装
echo ============================================
echo.

set "PYEXE="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PYEXE=py -3"
if not defined PYEXE (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
    if not errorlevel 1 set "PYEXE=python"
)
if not defined PYEXE (
    echo [错误] 未找到 Python 3.10 或更高版本。
    echo        请先安装 Python: https://www.python.org/downloads/
    echo        安装时请勾选 "Add Python to PATH"。
    pause
    exit /b 1
)

echo [1/5] 创建虚拟环境 .venv ...
%PYEXE% -m venv .venv
if errorlevel 1 (
    echo [错误] 虚拟环境创建失败。
    pause
    exit /b 1
)
set "VPY=%CD%\.venv\Scripts\python.exe"

echo [2/5] 升级 pip ...
"%VPY%" -m pip install --upgrade pip

echo [3/5] 安装依赖 ...
"%VPY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
)

echo [4/5] 准备配置与目录 ...
if not exist data mkdir data
if not exist models mkdir models
if not exist config.json (
    copy /y config.example.json config.json >nul
    echo         已由 config.example.json 生成 config.json
)

echo [5/5] 下载离线检测模型（约 23 MB，首次可能需要几分钟）...
"%VPY%" -c "from pathlib import Path; from app.model_manager import ensure_models; ensure_models(Path('models'))"
if errorlevel 1 echo [提示] 模型下载未完成，程序首次启动时会自动重试。

echo.
echo ============================================
echo   安装完成！
echo   启动监控: 双击 启动-AI监控.bat
echo   网页界面: http://localhost:8080
echo ============================================
echo.
pause
