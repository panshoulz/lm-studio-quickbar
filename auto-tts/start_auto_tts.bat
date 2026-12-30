@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "SCRIPT_DIR=%~dp0"
set "CFG_JSON=%SCRIPT_DIR%tts_config.json"
if not exist "%CFG_JSON%" set "CFG_JSON=%SCRIPT_DIR%tts_config.example.json"

for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "(Get-Content -Raw -Encoding UTF8 '%CFG_JSON%' | ConvertFrom-Json).gsv_root"`) do set "GSV_ROOT=%%P"

if not exist "%GSV_ROOT%\api_v2.py" (
  echo [Error] GPT-SoVITS api_v2.py not found in: %GSV_ROOT%
  echo Please copy tts_config.example.json to tts_config.json and set gsv_root.
  pause
  exit /b 1
)

set "PY_EXE=%GSV_ROOT%\runtime\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -like '*api_v2.py*' -or $_.CommandLine -like '*lm_auto_tts.py*') -and $_.ProcessId -ne $PID } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1

start "GPT-SoVITS 9880" /min /D "%GSV_ROOT%" "%PY_EXE%" api_v2.py -a 127.0.0.1 -p 9880 -c GPT_SoVITS/configs/tts_infer.yaml
echo Waiting for GPT-SoVITS API on 127.0.0.1:9880...
powershell -NoProfile -Command "$u = 'http://127.0.0.1:9880/docs'; $ok=$false; for($i=0;$i -lt 600;$i++){ try{ Invoke-WebRequest -Uri $u -UseBasicParsing -TimeoutSec 2 | Out-Null; $ok=$true; break }catch{ Start-Sleep -Milliseconds 200 } }; if(-not $ok){ exit 1 }"
if errorlevel 1 (
  echo [Error] GPT-SoVITS 9880 startup timed out.
  pause
  exit /b 1
)

start "LM Auto TTS" /min /D "%SCRIPT_DIR%" "%PY_EXE%" "%SCRIPT_DIR%lm_auto_tts.py"
exit
