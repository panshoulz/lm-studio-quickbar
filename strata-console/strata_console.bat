@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "SCRIPT_DIR=%~dp0"
set "STRATA=%LOCALAPPDATA%\Strata\terminal\current\bin\strata.cmd"
set "CFG_FILE=%SCRIPT_DIR%strata_console_cfg.txt"
set "SLOTS_FILE=%SCRIPT_DIR%strata_slots.txt"
if not exist "%SLOTS_FILE%" set "SLOTS_FILE=%SCRIPT_DIR%strata_slots.example.txt"
set "PROBE_PS=%SCRIPT_DIR%strata_probe.ps1"
set "HOST=127.0.0.1"
set "PORT=8080"
set "BASE_URL=http://%HOST%:%PORT%"

set "MODEL_ROOT=%USERPROFILE%\Strata\Model"
set "M1_NAME=slot1"
set "M1_ARGS=--family qwen4-35b-a3b --model slot1 --custom-label slot1"
set "M2_NAME=slot2"
set "M2_ARGS=--family qwen4-35b-a3b --model slot2 --custom-label slot2"
set "M3_NAME=slot3"
set "M3_ARGS=--family qwen4-35b-a3b --model slot3 --custom-label slot3"
set "M4_NAME=slot4"
set "M4_ARGS=--family qwen4-35b-a3b --model slot4 --custom-label slot4"

if exist "%SLOTS_FILE%" (
  for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%SLOTS_FILE%") do (
    if /i "%%A"=="MODEL_ROOT" call set "MODEL_ROOT=%%B"
    if /i "%%A"=="M1_NAME" set "M1_NAME=%%B"
    if /i "%%A"=="M1_ARGS" set "M1_ARGS=%%B"
    if /i "%%A"=="M2_NAME" set "M2_NAME=%%B"
    if /i "%%A"=="M2_ARGS" set "M2_ARGS=%%B"
    if /i "%%A"=="M3_NAME" set "M3_NAME=%%B"
    if /i "%%A"=="M3_ARGS" set "M3_ARGS=%%B"
    if /i "%%A"=="M4_NAME" set "M4_NAME=%%B"
    if /i "%%A"=="M4_ARGS" set "M4_ARGS=%%B"
  )
)

set "M1_DIR=%MODEL_ROOT%\%M1_NAME%"
set "M2_DIR=%MODEL_ROOT%\%M2_NAME%"
set "M3_DIR=%MODEL_ROOT%\%M3_NAME%"
set "M4_DIR=%MODEL_ROOT%\%M4_NAME%"

set "SLOT=1"
set "CTX=64k"
set "KV=q4_0"
set "THINK=high"
set "S_TEMP=0.85"
set "LAST_MODE=text"

call :load_txt
call :validate_cfg
call :slot_bind

set "MODEL_STATE=Not Loaded"
set "IS_RUNNING=0"
set "GPU_VRAM=N/A"
set "S1=Idle"
set "S2=Idle"
set "S3=Idle"
set "S4=%CTX%"
set "S5=%THINK%"
set "S6=Idle"
set "S7=Idle"
set "S8=Idle"
set "S9=Slot%SLOT%"
set "ST=%S_TEMP%"
set "SK=%KV%"
set "SW=Idle"
set "LAST_CODE=0"
set "LAST_TIME=-"

call :sync_state probe
call :refresh_vram

:menu
cls
set "ANY_MODEL=0"
if exist "%M1_DIR%" set "ANY_MODEL=1"
if exist "%M2_DIR%" set "ANY_MODEL=1"
if exist "%M3_DIR%" set "ANY_MODEL=1"
if exist "%M4_DIR%" set "ANY_MODEL=1"
echo ========================================================================
echo   Strata Console ^| Slot[%SLOT%]: %MODEL_NAME% [%MODEL_STATE%]
echo   CTX: %CTX% ^| KV: %KV% ^| THINK: %THINK% ^| T: %S_TEMP% ^| Mode: %LAST_MODE%
echo   VRAM: %GPU_VRAM% ^| Code: %LAST_CODE% ^| %LAST_TIME%
echo   Models: %MODEL_ROOT%
if "%ANY_MODEL%"=="0" (
  echo ------------------------------------------------------------------------
  echo   [首次使用提示] 目前尚未偵測到任何已安裝的 Strata 模型！
  echo     1. 請先按 [M] 開啟模型總資料夾：%MODEL_ROOT%
  echo     2. 把下載好的模型資料夾放進去（例如 %MODEL_ROOT%\my-model\）
  echo     3. 用記事本打開 strata_slots.txt，把 M1_NAME / M1_ARGS 改成你的模型
  echo     4. 回到這裡按 [1] 純文字啟動 或 [2] 含看圖啟動 即可使用！
  echo     5. 如需在 LM Studio 內連接 Strata，請於 LM Studio 插件商店搜尋安裝：yuanjumay/strata-endpoint
)
echo ------------------------------------------------------------------------
echo   [1] Start Text   / 啟動(純文字)     : %S1%
echo   [2] Start Vision / 啟動(含看圖)     : %S2%
echo   [3] Unload       / 卸載清顯存       : %S3%
echo   [4] CTX          / 32k/64k/96k      : %S4%
echo   [5] Think        / off/low/h/xh     : %S5%
echo   [6] Status       / 運行狀態         : %S6%
echo   [7] Monitor      / 即時監控         : %S7%
echo   [8] Logs         / 即時日誌         : %S8%
echo   [9] Slot         / 切換槽位 1-4     : %S9%
echo   [M] Models       / 開啟模型資料夾
echo   [K] KV Cache     / q4_0/q8_0/f16    : %SK%
echo   [T] Temp         / 溫度設定         : %ST%
echo   [R] Restart      / 重啟套用目前設定
echo   [F] Refresh      / 刷新狀態與顯存
echo   [W] Web          / 開啟 #monitor    : %SW%
echo   [0] Exit         / 離開
echo ========================================================================
choice /c 1234567890TWKRFM /n /m "Select [0-9, M, K, T, R, F, W]: "
if errorlevel 16 goto open_models
if errorlevel 15 goto do_refresh
if errorlevel 14 goto do_restart
if errorlevel 13 goto kv_menu
if errorlevel 12 goto web
if errorlevel 11 goto temp
if errorlevel 10 exit /b 0
if errorlevel 9 goto slot
if errorlevel 8 goto logs
if errorlevel 7 goto monitor
if errorlevel 6 goto status
if errorlevel 5 goto think
if errorlevel 4 goto ctx
if errorlevel 3 goto unload
if errorlevel 2 goto start_vision
if errorlevel 1 goto start_text
goto menu

:open_models
if not exist "%MODEL_ROOT%" mkdir "%MODEL_ROOT%" >nul 2>&1
start "" "%MODEL_ROOT%"
goto menu

:do_refresh
call :sync_state probe
call :refresh_vram
goto menu

:do_restart
call :stop_silent
if /i "%LAST_MODE%"=="vision" goto start_vision
goto start_text

:start_text
set "VISION_VAL=off"
set "LAST_MODE=text"
goto start_run

:start_vision
set "VISION_VAL=on"
set "LAST_MODE=vision"
goto start_run

:start_run
if not exist "%STRATA%" (
  echo [Error] strata.cmd not found: %STRATA%
  pause
  goto menu
)
if not exist "%MODEL_DIR%" (
  echo.
  echo ========================================================================
  echo [尚未安裝模型] 找不到目前槽位 [%SLOT%] 的模型資料夾：
  echo   %MODEL_DIR%
  echo.
  echo 請照以下步驟完成第一次安裝模型：
  echo   1. 回到主選單按 [M] 開啟模型資料夾（%MODEL_ROOT%）
  echo   2. 將你下載的 Strata 模型資料夾放進該目錄
  echo   3. 編輯 strata_slots.txt，確認 M%SLOT%_NAME 與 M%SLOT%_ARGS 對應正確
  echo   4. 再按 [1] 或 [2] 啟動模型！
  echo ========================================================================
  pause
  goto menu
)
call :sync_state probe
if "%IS_RUNNING%"=="1" call :stop_silent
set "MODEL_STATE=Loading"
call :save_txt
call :apply_cfg
if /i "%THINK%"=="off" (set "THINK_ARGS=--thinking off --effort off") else (set "THINK_ARGS=--thinking on --effort %THINK%")
call "%STRATA%" launch %MODEL_ARGS% --model-path "%MODEL_DIR%" --context %CTX% --kv %KV% --drafting auto --draft-vocab cjk --set prefill=16384 --set STRATA_PIN_BY_NEED=1 --vision %VISION_VAL% %THINK_ARGS% --port %PORT% --no-tui --yes
set "RC=%errorlevel%"
if not "%RC%"=="0" (
  set "MODEL_STATE=Failed"
  set "LAST_CODE=%RC%"
  set "LAST_TIME=%time:~0,8%"
  call :refresh_vram
  pause
  goto menu
)
set "LAST_CODE=0"
set "LAST_TIME=%time:~0,8%"
call :sync_state wait
call :refresh_vram
goto menu

:stop_silent
if exist "%STRATA%" call "%STRATA%" launch --stop >nul 2>&1
if exist "%PROBE_PS%" powershell -NoProfile -ExecutionPolicy Bypass -File "%PROBE_PS%" -Mode stop -Port %PORT% >nul 2>&1
timeout /t 2 /nobreak >nul
exit /b 0

:unload
call :stop_silent
set "MODEL_STATE=Unloaded"
set "IS_RUNNING=0"
set "S1=Idle"
set "S2=Idle"
set "S3=Unloaded"
set "S6=Stopped"
set "LAST_CODE=0"
set "LAST_TIME=%time:~0,8%"
call :sync_state probe
call :refresh_vram
goto menu

:ctx
choice /c 1230 /n /m "CTX [1]32k [2]64k [3]96k [0]Back: "
if errorlevel 4 goto menu
if errorlevel 3 (set "CTX=96k" & goto ctx_done)
if errorlevel 2 (set "CTX=64k" & goto ctx_done)
if errorlevel 1 (set "CTX=32k" & goto ctx_done)
goto menu
:ctx_done
call :save_txt
set "S4=%CTX%"
goto menu

:kv_menu
choice /c 1230 /n /m "KV [1]q4_0 [2]q8_0 [3]f16 [0]Back: "
if errorlevel 4 goto menu
if errorlevel 3 (set "KV=f16" & goto kv_done)
if errorlevel 2 (set "KV=q8_0" & goto kv_done)
if errorlevel 1 (set "KV=q4_0" & goto kv_done)
goto menu
:kv_done
call :save_txt
set "SK=%KV%"
goto menu

:think
choice /c 12340 /n /m "Think [1]off [2]low [3]high [4]xhigh [0]Back: "
if errorlevel 5 goto menu
if errorlevel 4 (set "THINK=xhigh" & goto think_done)
if errorlevel 3 (set "THINK=high" & goto think_done)
if errorlevel 2 (set "THINK=low" & goto think_done)
if errorlevel 1 (set "THINK=off" & goto think_done)
goto menu
:think_done
call :save_txt
call :apply_cfg
set "S5=%THINK%"
goto menu

:temp
choice /c 12340 /n /m "Temp [1]0.3 [2]0.6 [3]0.85 [4]1.0 [0]Back: "
if errorlevel 5 goto menu
if errorlevel 4 (set "S_TEMP=1.0" & goto temp_done)
if errorlevel 3 (set "S_TEMP=0.85" & goto temp_done)
if errorlevel 2 (set "S_TEMP=0.6" & goto temp_done)
if errorlevel 1 (set "S_TEMP=0.3" & goto temp_done)
goto menu
:temp_done
call :save_txt
call :apply_cfg
set "ST=%S_TEMP%"
goto menu

:slot
if exist "%M1_DIR%" (set "E1=OK") else (set "E1=Empty")
if exist "%M2_DIR%" (set "E2=OK") else (set "E2=Empty")
if exist "%M3_DIR%" (set "E3=OK") else (set "E3=Empty")
if exist "%M4_DIR%" (set "E4=OK") else (set "E4=Empty")
echo [1] %M1_NAME% (%E1%)   [2] %M2_NAME% (%E2%)
echo [3] %M3_NAME% (%E3%)   [4] %M4_NAME% (%E4%)
choice /c 12340 /n /m "Slot 1-4 (0 Back): "
if errorlevel 5 goto menu
if errorlevel 4 (set "SLOT=4" & goto slot_done)
if errorlevel 3 (set "SLOT=3" & goto slot_done)
if errorlevel 2 (set "SLOT=2" & goto slot_done)
if errorlevel 1 (set "SLOT=1" & goto slot_done)
goto menu
:slot_done
call :slot_bind
call :save_txt
set "S9=Slot%SLOT%"
if "%IS_RUNNING%"=="0" set "MODEL_STATE=Switched"
goto menu

:status
if exist "%STRATA%" call "%STRATA%" status
set "LAST_CODE=%errorlevel%"
set "LAST_TIME=%time:~0,8%"
call :sync_state probe
call :refresh_vram
pause
goto menu

:monitor
if exist "%STRATA%" call "%STRATA%" monitor
set "S7=Done"
goto menu

:logs
if exist "%STRATA%" call "%STRATA%" logs
set "S8=Done"
goto menu

:web
start "" "%BASE_URL%/#monitor"
set "SW=Opened"
goto menu

:validate_cfg
setlocal EnableDelayedExpansion
set "_SLOT=1"
set "_CTX=64k"
set "_KV=q4_0"
set "_THINK=high"
set "_TEMP=0.85"
set "_MODE=text"
for %%W in (1 2 3 4) do if "!SLOT!"=="%%W" set "_SLOT=%%W"
for %%W in (32k 64k 96k) do if /i "!CTX!"=="%%W" set "_CTX=%%W"
for %%W in (q4_0 q8_0 f16) do if /i "!KV!"=="%%W" set "_KV=%%W"
for %%W in (off low high xhigh) do if /i "!THINK!"=="%%W" set "_THINK=%%W"
for %%W in (0.3 0.6 0.85 1.0) do if "!S_TEMP!"=="%%W" set "_TEMP=%%W"
for %%W in (text vision) do if /i "!LAST_MODE!"=="%%W" set "_MODE=%%W"
endlocal & set "SLOT=%_SLOT%" & set "CTX=%_CTX%" & set "KV=%_KV%" & set "THINK=%_THINK%" & set "S_TEMP=%_TEMP%" & set "LAST_MODE=%_MODE%"
exit /b 0

:slot_bind
if "%SLOT%"=="1" (set "MODEL_NAME=%M1_NAME%" & set "MODEL_DIR=%M1_DIR%" & set "MODEL_ARGS=%M1_ARGS%")
if "%SLOT%"=="2" (set "MODEL_NAME=%M2_NAME%" & set "MODEL_DIR=%M2_DIR%" & set "MODEL_ARGS=%M2_ARGS%")
if "%SLOT%"=="3" (set "MODEL_NAME=%M3_NAME%" & set "MODEL_DIR=%M3_DIR%" & set "MODEL_ARGS=%M3_ARGS%")
if "%SLOT%"=="4" (set "MODEL_NAME=%M4_NAME%" & set "MODEL_DIR=%M4_DIR%" & set "MODEL_ARGS=%M4_ARGS%")
exit /b 0

:load_txt
if not exist "%CFG_FILE%" exit /b 0
setlocal EnableDelayedExpansion
set "_SLOT=%SLOT%"
set "_CTX=%CTX%"
set "_KV=%KV%"
set "_THINK=%THINK%"
set "_TEMP=%S_TEMP%"
set "_MODE=%LAST_MODE%"
for /f "usebackq tokens=1,2 delims==" %%A in (`findstr /i /r /c:"^SLOT=[1-4]$" /c:"^CTX=32k$" /c:"^CTX=64k$" /c:"^CTX=96k$" /c:"^KV=q4_0$" /c:"^KV=q8_0$" /c:"^KV=f16$" /c:"^THINK=off$" /c:"^THINK=low$" /c:"^THINK=high$" /c:"^THINK=xhigh$" /c:"^S_TEMP=0\.3$" /c:"^S_TEMP=0\.6$" /c:"^S_TEMP=0\.85$" /c:"^S_TEMP=1\.0$" /c:"^LAST_MODE=text$" /c:"^LAST_MODE=vision$" "%CFG_FILE%"`) do (
  if /i "%%A"=="SLOT" set "_SLOT=%%B"
  if /i "%%A"=="CTX" set "_CTX=%%B"
  if /i "%%A"=="KV" set "_KV=%%B"
  if /i "%%A"=="THINK" set "_THINK=%%B"
  if /i "%%A"=="S_TEMP" set "_TEMP=%%B"
  if /i "%%A"=="LAST_MODE" set "_MODE=%%B"
)
endlocal & set "SLOT=%_SLOT%" & set "CTX=%_CTX%" & set "KV=%_KV%" & set "THINK=%_THINK%" & set "S_TEMP=%_TEMP%" & set "LAST_MODE=%_MODE%"
exit /b 0

:save_txt
(
  echo SLOT=%SLOT%
  echo CTX=%CTX%
  echo KV=%KV%
  echo THINK=%THINK%
  echo S_TEMP=%S_TEMP%
  echo LAST_MODE=%LAST_MODE%
) > "%CFG_FILE%"
exit /b 0

:refresh_vram
set "GPU_VRAM=N/A"
for /f "tokens=1,2 delims=, " %%A in ('nvidia-smi "--query-gpu=memory.used,memory.total" "--format=csv,noheader,nounits" 2^>nul') do (
  set "GPU_VRAM=%%A / %%B MB"
)
exit /b 0

:sync_state
if not exist "%PROBE_PS%" exit /b 0
set "PROBE_MODE=%~1"
if not defined PROBE_MODE set "PROBE_MODE=probe"
set "LIVE_TMP=%TEMP%\strata_live_%RANDOM%_%RANDOM%.txt"
if exist "%LIVE_TMP%" del /f /q "%LIVE_TMP%" >nul 2>&1
if /i "%PROBE_MODE%"=="wait" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%PROBE_PS%" -Mode wait -Url "%BASE_URL%/v1/models" -Port %PORT% -TimeoutSec 15 -OutFile "%LIVE_TMP%"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%PROBE_PS%" -Mode probe -Url "%BASE_URL%/v1/models" -Port %PORT% -OutFile "%LIVE_TMP%"
)
set "HAS_LIVE="
if exist "%LIVE_TMP%" findstr /r /c:"[^ ]" "%LIVE_TMP%" >nul 2>&1 && set "HAS_LIVE=1"
if not defined HAS_LIVE (
  if exist "%LIVE_TMP%" del /f /q "%LIVE_TMP%" >nul 2>&1
  set "IS_RUNNING=0"
  set "MODEL_STATE=Not Loaded"
  set "S1=Idle"
  set "S2=Idle"
  set "S6=Stopped"
  set "LAST_TIME=%time:~0,8%"
  exit /b 0
)
set "IS_RUNNING=1"
del /f /q "%LIVE_TMP%" >nul 2>&1
set "MODEL_STATE=Running"
set "S6=Running"
set "S3=Idle"
if /i "%LAST_MODE%"=="vision" (set "S2=Running" & set "S1=Idle") else (set "S1=Running" & set "S2=Idle")
set "LAST_TIME=%time:~0,8%"
exit /b 0

:apply_cfg
if not exist "%PROBE_PS%" exit /b 1
powershell -NoProfile -ExecutionPolicy Bypass -File "%PROBE_PS%" -Mode cfg -Think "%THINK%" -Temp "%S_TEMP%"
exit /b %errorlevel%
