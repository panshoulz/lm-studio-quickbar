@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "SCRIPT_DIR=%~dp0"
set "CFG_JSON=%SCRIPT_DIR%tts_config.json"
if not exist "%CFG_JSON%" set "CFG_JSON=%SCRIPT_DIR%tts_config.example.json"

set "API_HOST=127.0.0.1"
set "API_PORT=9880"
for /f "usebackq tokens=1,* delims==" %%A in (`powershell -NoProfile -Command "$c = Get-Content -Raw -Encoding UTF8 '%CFG_JSON%' | ConvertFrom-Json; Write-Output ('GSV_ROOT=' + $c.gsv_root); if($c.api_host){ Write-Output ('API_HOST=' + $c.api_host) }; if($c.api_port){ Write-Output ('API_PORT=' + $c.api_port) }"`) do (
  if /i "%%A"=="GSV_ROOT" set "GSV_ROOT=%%B"
  if /i "%%A"=="API_HOST" set "API_HOST=%%B"
  if /i "%%A"=="API_PORT" set "API_PORT=%%B"
)

if not exist "%GSV_ROOT%\api_v2.py" (
  echo [Error] GPT-SoVITS api_v2.py not found in: %GSV_ROOT%
  echo Please copy tts_config.example.json to tts_config.json and set gsv_root.
  pause
  exit /b 1
)

set "PY_EXE=%GSV_ROOT%\runtime\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -like '*api_v2.py*' -or $_.CommandLine -like '*lm_auto_tts.py*') -and $_.ProcessId -ne $PID } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1

start "GPT-SoVITS %API_PORT%" /min /D "%GSV_ROOT%" "%PY_EXE%" api_v2.py -a %API_HOST% -p %API_PORT% -c GPT_SoVITS/configs/tts_infer.yaml
echo Waiting for GPT-SoVITS API on %API_HOST%:%API_PORT%...
powershell -NoProfile -Command "$u = 'http://%API_HOST%:%API_PORT%/docs'; $ok=$false; for($i=0;$i -lt 600;$i++){ try{ Invoke-WebRequest -Uri $u -UseBasicParsing -TimeoutSec 2 | Out-Null; $ok=$true; break }catch{ Start-Sleep -Milliseconds 200 } }; if(-not $ok){ exit 1 }"
if errorlevel 1 (
  echo [Error] GPT-SoVITS %API_PORT% startup timed out.
  pause
  exit /b 1
)

set "PYW_EXE=%GSV_ROOT%\runtime\pythonw.exe"
if not exist "%PYW_EXE%" set "PYW_EXE=%PY_EXE%"
start "LM Auto TTS" /min /D "%SCRIPT_DIR%" "%PYW_EXE%" "%SCRIPT_DIR%lm_auto_tts.py"
exit
