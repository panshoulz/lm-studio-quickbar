# LM Studio QuickBar (+ Auto-TTS & Strata Console)

> **Disclaimer / 免責與 AI 生成說明**  
> This project (code & documentation) was generated with AI assistance (**Antigravity / Gemini**). It is provided **"AS IS"** without warranty of any kind — use at your own risk; the author is not responsible for any issues, data loss, or damages caused by using this software.  
> 本專案程式碼與說明文件由 AI 輔助生成（**Antigravity / Gemini**），僅按「現狀（AS IS）」分享供參考；使用前請自行評估風險，若因使用本程式導致任何問題或損失，作者概不負責。

A lightweight, Windows-native companion suite for **LM Studio** containing three **modular** tools (each module is optional — bring your own models, **no model weights included**):

| 模組 / Module | 功能說明 | 需要什麼？ / Requirements | 必裝？ |
| :--- | :--- | :--- | :---: |
| **1. Titlebar QuickBar** (`lm_quick_bar.py`) | 貼在 LM Studio 標題列的零依賴深色浮動快捷條（支援多螢幕 / 高 DPI / 即時 VRAM / 語音 `停止・重讀・Reset・TTS ▾` 內嵌深色調音面板與權重／參考語氣匯入 / Server 紅黃綠 LED 狀態燈與卸載浮動通知 / 隨 LM Studio 自動開關） | Windows 10/11 + LM Studio + Python 3.8+（零額外套件） | 核心 |
| **2. Auto-TTS 無視窗語音引擎** (`auto-tts/`) | 背景無視窗即時監聽 LM Studio 回覆（支援 MCP 多步驟工具呼叫）並透過 GPT-SoVITS 低延遲串流朗讀，內建 5 層防復讀、防吞字前導預留（40ms）、省略號與數字正規化、參數即時熱重載與語音自動錄製 | 另外自備 **GPT-SoVITS v2Pro** 整合包 + `numpy` / `sounddevice` | 選配 |
| **3. Strata 控制台** (`strata-console/`) | 互動式批次切換工具，含即時 VRAM 顯示、`CTX / KV / Think / Temp / Slot` 切換與一鍵重啟 | 另外自備 **Strata** + LM Studio 插件 **`yuanjumay/strata-endpoint`** | 選配 |

> **只想用標題列快捷條 + VRAM 監控？** 完全不需要安裝 GPT-SoVITS 或 Strata，直接執行 `Setup.bat` 時把語音路徑留空即可！

---

## 小白 3 步快速安裝 / Quick Start for Beginners (Recommended)

不會用 Git 也完全沒關係，照這 3 步就能跑起來：

1. **下載專案**：點擊本頁面右上角綠色按鈕 **`<> Code`** → **`Download ZIP`** → 解壓縮到任意資料夾。
2. **一鍵部署**：雙擊解壓縮後的 **`Setup.bat`** 開啟圖形化安裝精靈：
   - 選擇工具安裝總目錄（預設 `%USERPROFILE%\LM_Tools`，**絕對不會改動** LM Studio 安裝目錄）。
   - 確認自動偵測到的 **LM Studio.exe**（支援安裝在 D 槽或自訂路徑；支援 OneDrive 桌面）。
   - *（選填）* 如有 GPT-SoVITS 整合包，指定目錄並可勾選自動下載預裝語音模型（內建 **`hf-mirror.com` 國內鏡像加速** 與自動備援），或直接留空之後再匯入。
   - 點擊 **「開始一鍵部署」**，等待完成提示。
3. **啟動使用**：雙擊桌面的 **LM Studio** 圖示，標題列就會自動出現迷你快捷條！
   - **工作列釘選用戶注意**：請先取消釘選工作列上的舊 LM Studio 圖示，再把桌面更新後的新圖示重新釘選回工作列。
   - **語音控制（`語音` + `TTS ▾`）**：啟動語音後背景無視窗運行；直接點標題列 **`TTS ▾`** 即可展開統一深色調音面板，即時調整語氣／串流模式／滑桿，或點 **「匯入權重」** / **「匯入語氣」** 分別加入 `.ckpt`、`.pth` 與 `.wav`。
   - **Strata 按鈕（`Strata`）**：若尚未安裝模型，控制台會提示按 **`[M]`** 開啟模型資料夾；若要在 LM Studio 聊天視窗內直接呼叫 Strata，請在 LM Studio 左側插件商店搜尋並一鍵安裝 **`yuanjumay/strata-endpoint`**。

---

## Requirements / 環境需求

- **QuickBar (`lm_quick_bar.py`)**: Windows 10/11 + Python 3.8+ (standard library only, **zero pip dependencies**).
  - `Setup.bat` automatically detects system Python or portable GPT-SoVITS `runtime\python.exe`.
  - Using a custom portable Python? Set `"pythonw_path"` in `config.json`.
  - Non-NVIDIA GPU (AMD / Intel)? Set `"show_vram": false` in `config.json` to hide the VRAM label.
- **Auto-TTS (`auto-tts/`)**: Requires `numpy` and `sounddevice` (auto-checked by `Setup.bat`, or install manually):
  ```powershell
  pip install -r auto-tts\requirements.txt
  ```

### Optional: Auto-Download Voice Model Pack (Hugging Face)
Because GitHub has a 100 MB per-file limit, model weights are not bundled directly in git. This repo includes an optional `model_pack.json` pointing to the **v3 (`270101B` Clean Edition)** community demo pack on Hugging Face ([panshoulz/GPT_SoVITS_v2pro_20250604_Hoshino_Ai_voice_model](https://huggingface.co/panshoulz/GPT_SoVITS_v2pro_20250604_Hoshino_Ai_voice_model), strictly for non-commercial personal research/testing). `Setup.bat` includes a **`hf-mirror.com` mirror acceleration toggle** and automatic fallback if direct connection to `huggingface.co` fails. You can also uncheck it or replace the URLs with your own weights.

---

## Transparency & Security / 權限與檔案異動說明

Because this toolkit uses Windows `.bat`, `.vbs`, and `.ps1` scripts, here is the exact scope of what it modifies:
- **Files created/edited**: Only inside your chosen install directory (default `%USERPROFILE%\LM_Tools`) and your Desktop `LM Studio` shortcut (original shortcut is backed up first).
- **LM Studio install directory**: Never modified.
- **Network traffic**: Strictly local (`127.0.0.1:9880` / `127.0.0.1:8080`), **no telemetry**. External downloads occur only if you explicitly enable `pip install` or the optional Hugging Face `model_pack.json` in `Setup.bat`.
- **Easy uninstall**: Run `powershell -ExecutionPolicy Bypass -File .\install_shortcut.ps1 -Uninstall` to restore your original LM Studio shortcut, then delete your `LM_Tools` folder.

---

## Acknowledgments & Upstream Licenses / 上游開源專案致謝

This project builds on and integrates with the following projects:
- **[GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS)** (MIT License) — Voice cloning and `v2ProPlus` streaming TTS backend
- **[LM Studio](https://lmstudio.ai/)** — Local LLM desktop application
- **[NumPy](https://numpy.org/)** (BSD-3-Clause) & **[python-sounddevice](https://python-sounddevice.readthedocs.io/)** (MIT License) — Used by `auto-tts/` for real-time PCM audio playback
- **`yuanjumay/strata-endpoint`** (LM Studio Plugin, installed separately via LM Studio Plugin Store — **not bundled in this repository**) — Connects LM Studio chat UI to local Strata (`127.0.0.1:8080/v1`)
- Third-party Strata CLI tooling (users provide their own installation and models)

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
2. Run `auto-tts\start_auto_tts.bat` (automatically reads `gsv_root`, `api_host`, and `api_port` from `tts_config.json`, running `lm_auto_tts.py` headlessly via `pythonw.exe`).
3. Click **`TTS ▾`** on the QuickBar to switch presets, adjust sliders (hot-reloaded immediately), or import GPT (`.ckpt`), SoVITS (`.pth`), and reference `.wav` files directly in the unified dark UI.

### 3. Strata Console (`strata-console/`)
```powershell
Copy-Item strata-console\strata_slots.example.txt strata-console\strata_slots.txt
```
1. Run `strata-console\strata_console.bat`.
2. Press **`[M]`** to open the `Strata\Model` folder and drop in your model directories, then edit `strata_slots.txt` to match your model names and `--family` / `--model` arguments.
3. In LM Studio, open the Plugin Store / Discover tab and search **`yuanjumay/strata-endpoint`** to install the Strata connector plugin (not bundled here; install directly from LM Studio).

---

## License

[MIT](LICENSE)
