# LM Studio QuickBar

> **Disclaimer / 免責與 AI 生成說明**  
> This project (code & documentation) was generated with AI assistance (**Antigravity / Gemini**). It is provided **"AS IS"** without warranty of any kind — use at your own risk; the author is not responsible for any issues, data loss, or damages caused by using this software.  
> 本專案程式碼與說明文件由 AI 輔助生成（**Antigravity / Gemini**），僅按「現狀（AS IS）」分享供參考；使用前請自行評估風險，若因使用本程式導致任何問題或損失，作者概不負責。

A lightweight, zero-dependency Windows titlebar dock for **LM Studio** (or any Windows desktop app) — launch sidecar tools (like local TTS / Strata / ComfyUI), toggle services via TCP port indicators, and monitor live NVIDIA GPU VRAM right on LM Studio's title bar.

一個極輕量、零第三方依賴的 **LM Studio 標題列附掛快捷條**（Windows）：直接黏在 LM Studio 標題列上，一鍵開關本機語音 TTS / 其他後端腳本、顯示 Port 綠燈狀態與即時 NVIDIA 顯存（VRAM）。

---

## Features / 功能特色

- **Native Win32 Owner Binding (`GWLP_HWNDPARENT`)**：永遠黏在 LM Studio 視窗正上方；切到其他視窗（瀏覽器、遊戲等）時會自動退到後面，**絕不擋其他程式**。
- **Auto-Follow & Multi-Monitor / High-DPI Ready**：支援多螢幕（包含 spacedesk / iPad 副螢幕）與高 DPI 縮放，移動或最小化 LM Studio 時自動跟隨與隱藏。
- **Zero Background Footprint**：搭配附帶的 VBS 聯動啟動器，與 LM Studio **同開同關**，關掉 LM Studio 後自動退出、零背景常駐佔用。
- **Live Port Status + Toggle & VRAM Monitor**：自動偵測指定本機 Port 亮綠燈 (`●`) / 灰燈 (`○`)，可設定點擊切換開關；內建 `nvidia-smi` 即時顯存顏色提示。
- **Zero Dependencies**：只使用 Python 標準庫（`tkinter` + `ctypes`），不需安裝任何 pip 套件。

---

## Quick Start / 快速開始

### Requirements
- Windows 10 / 11
- Python 3.8+ (with `tkinter`, included in official Windows Python)
- Optional: NVIDIA GPU (`nvidia-smi`) for live VRAM display

### 1. Copy & edit config
```powershell
Copy-Item config.example.json config.json
```
Edit `config.json` to point `launch` (and optional `toggle_stop_cmd`) to your own `.bat`, `.exe`, or commands.

### 2. Test standalone
```powershell
pythonw lm_quick_bar.py
```
- Drag `⠿` to fine-tune position (saved relative to LM Studio's window).
- Double-click `⠿` to reset to the default center-left titlebar dock.
- Click `▾` / `▸` to collapse/expand.

### 3. Link with LM Studio shortcut (auto-open & auto-close)
```powershell
powershell -ExecutionPolicy Bypass -File .\install_shortcut.ps1
```
- Backs up your original Desktop shortcut before updating it (keeping the original LM Studio icon).
- To restore the original shortcut anytime:
```powershell
powershell -ExecutionPolicy Bypass -File .\install_shortcut.ps1 -Uninstall
```

---

## Configuration (`config.json`)

| Key | Type | Description |
|---|---|---|
| `target_process` | string | Target process name to attach to (default `"LM Studio.exe"`) |
| `dock_mode` | string | `"center-left"` (default) or `"top-right"` |
| `dock_offset_y` | int | Vertical offset in pixels from target window top (default `6`) |
| `show_vram` | bool | Show live NVIDIA VRAM indicator (default `true`) |
| `poll_interval_sec` | float | Status/VRAM poll interval in seconds (default `2.0`) |
| `buttons` | array | List of `{ label, launch, port, toggle_stop_cmd }` items |

---

## License

[MIT](LICENSE)
