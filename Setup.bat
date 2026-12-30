@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "SCRIPT_DIR=%~dp0"

set "PY_EXE="
for /f "delims=" %%P in ('where python.exe 2^>nul') do (
  echo %%P | find /I "WindowsApps" >nul
  if errorlevel 1 (
    if not defined PY_EXE set "PY_EXE=%%P"
  )
)

if not defined PY_EXE (
  for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%D\python.exe" if not defined PY_EXE set "PY_EXE=%%D\python.exe"
  )
)

if not defined PY_EXE (
  for /d %%D in ("%USERPROFILE%\GPT-SoVITS*" "C:\GPT-SoVITS*" "D:\GPT-SoVITS*") do (
    if exist "%%D\runtime\python.exe" if not defined PY_EXE set "PY_EXE=%%D\runtime\python.exe"
  )
)

if not defined PY_EXE (
  echo [錯誤] 找不到 Python 3.8+。
  echo 請先安裝官方 Python（安裝時勾選 Add Python to PATH）：https://www.python.org/downloads/
  echo 或將 GPT-SoVITS 內建的 runtime\python.exe 加入環境變數後重試。
  pause
  exit /b 1
)

"%PY_EXE%" "%SCRIPT_DIR%setup_gui.py"
if errorlevel 1 pause
exit /b 0
