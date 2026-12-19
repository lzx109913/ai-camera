@echo off
chcp 65001 >nul
title 发布 AI Camera 到 GitHub
cd /d "%~dp0"
echo.
echo ============================================
echo   发布 AI Camera 到 GitHub
echo ============================================
echo.

where git >nul 2>&1
if errorlevel 1 (
    echo [错误] 没找到 git，请先安装 Git for Windows: https://git-scm.com/download/win
    pause
    exit /b 1
)

where gh >nul 2>&1
if errorlevel 1 (
    echo [提示] 没检测到 GitHub 命令行工具 gh。
    echo        本脚本可以用纯 git 推送，但需要你在 GitHub 网页先建好空仓库，
    echo        并用个人访问令牌 PAT 作为密码（见下方说明）。
    echo.
    echo        也可以安装 gh 后重新运行本脚本，登录一次即可免令牌推送：
    echo        https://cli.github.com/
    echo.
    set "USE_GH=0"
) else (
    gh auth status >nul 2>&1
    if errorlevel 1 (
        echo [提示] gh 已安装但未登录，请先运行: gh auth login
        echo        登录后会重新运行本脚本即可。
        echo.
        set "USE_GH=0"
    ) else (
        set "USE_GH=1"
    )
)

echo 当前仓库状态：
git log --oneline -1
echo.

set /p "REPO=请输入 GitHub 仓库地址（例如 https://github.com/你的用户名/ai-camera.git）: "
if "%REPO%"=="" (
    echo [取消] 未输入地址。
    pause
    exit /b 1
)

echo.
echo 关联远程仓库...
git remote remove origin 2>nul
git remote add origin "%REPO%"
if errorlevel 1 (
    echo [错误] 关联失败，请检查地址。
    pause
    exit /b 1
)

echo 推送到 GitHub（main 分支）...
git branch -M main
git push -u origin main
if errorlevel 1 (
    echo.
    echo [推送失败] 常见原因与处理：
    echo   1. 仓库不存在 / 地址写错 —— 去 GitHub 网页先 New repository 建空仓库。
    echo   2. 未登录 —— 装 gh 并运行 gh auth login；或网页建仓库时用令牌 PAT 当密码。
    echo   3. 远程有初始文件冲突 —— 若是空仓库一般不会有；若报 non-fast-forward，
    echo      先运行: git pull origin main --allow-unrelated-histories 再重推。
    echo.
    pause
    exit /b 1
)

echo.
echo ============================================
echo   发布成功！
echo   仓库地址: %REPO%
echo ============================================
echo.
pause
