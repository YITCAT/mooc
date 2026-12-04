@echo off
chcp 65001 >nul
title YITCAT 刷课助手
cd /d "%~dp0"
set "EXE="
if exist "%~dp0mooc.exe" set "EXE=%~dp0mooc.exe"
if exist "%~dp0dist\mooc.exe" set "EXE=%~dp0dist\mooc.exe"
if not defined EXE (
    echo 找不到 mooc.exe。请把本文件和 mooc.exe 放一起。
    pause
    exit /b 1
)
echo 正在启动 YITCAT 刷课助手...
echo.
"%EXE%" %*
echo.
echo ============================================
echo 程序已结束。按任意键关闭窗口。
echo ============================================
pause >nul
