@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在构建 mooc.exe（uv 管理的虚拟环境）...
uv run build.py
if errorlevel 1 (
    echo.
    echo 构建失败，请查看上方错误。
    exit /b 1
)
echo.
echo 完成：dist\mooc.exe
pause
