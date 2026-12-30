# LM Studio QuickBar (+ Auto-TTS & Strata Console)

> **Disclaimer / 免責與 AI 生成說明**  
> This project (code & documentation) was generated with AI assistance (**Antigravity / Gemini**). It is provided **"AS IS"** without warranty of any kind — use at your own risk; the author is not responsible for any issues, data loss, or damages caused by using this software.  
> 本專案程式碼與說明文件由 AI 輔助生成（**Antigravity / Gemini**），僅按「現狀（AS IS）」分享供參考；使用前請自行評估風險，若因使用本程式導致任何問題或損失，作者概不負責。

A lightweight, Windows-native companion suite for **LM Studio** containing three modular tools (bring your own models — **no model weights included**):

1. **Titlebar QuickBar (`lm_quick_bar.py`)** — Zero-dependency Win32 Owner-bound (`GWLP_HWNDPARENT`) floating dock that sticks to LM Studio's title bar without blocking other windows, tracks multi-monitor / high-DPI movement, monitors live NVIDIA VRAM, and toggles sidecar tools by TCP port.
2. **GPT-SoVITS Auto-TTS Console (`auto-tts/`)** — Watches LM Studio replies in real time and speaks via GPT-SoVITS `api_v2.py` with low-latency PCM16 streaming (`mode 2/3`), short-sentence merge, multi-reference tone presets, a collapsible history sidebar (auto-recorded by date + permanent save), and a dedicated **Import Weights** dialog with **separate `.ckpt` (GPT) and `.pth` (SoVITS) file pickers**.
3. **Strata Console (`strata-console/`)** — Clean interactive batch switcher for Strata with live VRAM header, `CTX / KV / Think / Temp / Slot` toggles, `[M]` quick-open model folder, `[R]` one-key restart, and accurate port probing.

---

## Requirements / 環境需求

- **QuickBar (`lm_quick_bar.py`)**: Windows 10/11 + Python 3.8+ (standard library only, **zero pip dependencies**).
  - Using a portable Python (e.g. GPT-SoVITS `runtime\pythonw.exe`) or Python not on `PATH`? Set `"pythonw_path"` in `config.json`.
  - Non-NVIDIA GPU (AMD / Intel)? Set `"show_vram": false` in `config.json` to hide the VRAM label.
- **Auto-TTS (`auto-tts/`)**: Requires `numpy` and `sounddevice` (for streaming PCM playback):
  ```powershell
  pip install -r auto-tts\requirements.txt
  ```

---

## One-Click GUI Setup (Recommended) / 傻瓜式一鍵圖形化安裝（推薦）

1. Download or clone this repository and double-click **`Setup.bat`**.
2. In the setup window:
   - Choose where to install all tools (default: `%USERPROFILE%\LM_Tools` — never modifies LM Studio's install folder).
   - Confirm auto-detected **LM Studio.exe** and optionally pick your **GPT-SoVITS** folder & local `.ckpt` / `.pth` / `.wav` files (or let it auto-download from `model_pack.json`).
   - Click **「開始一鍵部署」** — it creates all folders, writes every `config.json` / `tts_config.json`, checks `numpy` & `sounddevice`, and binds your Desktop LM Studio shortcut automatically!
3. Double-click your **LM Studio** Desktop icon → the titlebar QuickBar appears automatically!
   - **Taskbar users**: unpin the old Taskbar icon and re-pin the updated Desktop shortcut.
   - **Voice (`語音`)**: open the console and click **「匯入權重」** anytime to separately pick `.ckpt` (GPT) and `.pth` (SoVITS).
   - **Strata**: if no model is installed yet, the console displays a step-by-step first-time model installation guide — press **`[M]`** to open the model folder.

### Optional: Auto-Download Voice Model Pack (Hugging Face / Releases)
Because GitHub has a 100 MB per-file limit, model weights are not bundled directly in git. To enable one-click auto-download in `Setup.bat`:
1. Upload your `.ckpt`, `.pth`, and reference `.wav` to **Hugging Face** (or GitHub Releases).
2. Copy `model_pack.example.json` → `model_pack.json` and paste the direct download URLs (`gpt_url`, `sovits_url`, `ref_wav_url`) and `ref_text`.

---

## Manual Setup / 手動設定方式

### 1. Titlebar QuickBar (Root Folder)
```powershell
Copy-Item config.example.json config.json
# Edit config.json to point buttons to your .bat/.exe scripts (and optional pythonw_path)
powershell -ExecutionPolicy Bypass -File .\install_shortcut.ps1
```
- **Important / 重要提醒**：If you normally launch LM Studio from a **Taskbar pinned icon**, unpin the old icon first and re-pin the updated Desktop shortcut — otherwise Windows will keep launching the old unlinked shortcut!
- Restore original LM Studio shortcut anytime: `powershell -ExecutionPolicy Bypass -File .\install_shortcut.ps1 -Uninstall`
- Drag `⠿` to reposition; double-click `⠿` to reset to center-left of title bar.

### 2. GPT-SoVITS Auto-TTS (`auto-tts/`)
```powershell
Copy-Item auto-tts\tts_config.example.json auto-tts\tts_config.json
```
1. Edit `auto-tts\tts_config.json`: set `gsv_root` to your local GPT-SoVITS folder and configure at least one valid reference `.wav` + transcript under `ref_presets`.
2. Run `auto-tts\start_auto_tts.bat` (automatically reads `gsv_root`, `api_host`, and `api_port` from `tts_config.json`).
3. Click **「匯入權重」** in the console to separately pick your **GPT (`.ckpt`)** and **SoVITS (`.pth`)** weight files — they are automatically copied into your GPT-SoVITS weights folders and refreshed in the dropdowns.

### 3. Strata Console (`strata-console/`)
```powershell
Copy-Item strata-console\strata_slots.example.txt strata-console\strata_slots.txt
```
1. Run `strata-console\strata_console.bat`.
2. Press **`[M]`** to open the `Strata\Model` folder and drop in your model directories, then edit `strata_slots.txt` to match your model names and `--family` / `--model` arguments.

---

## License

[MIT](LICENSE)
