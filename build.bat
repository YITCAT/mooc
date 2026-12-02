@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在构建 mooc.exe（使用项目虚拟环境 .venv）...
.venv\Scripts\python.exe build.py
if errorlevel 1 (
    echo.
    echo 构建失败，请查看上方错误。
    exit /b 1
)
echo.
echo 完成：dist\mooc.exe
pause
