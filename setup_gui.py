import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
import urllib.request

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_INSTALL_DIR = os.path.join(os.path.expanduser("~"), "LM_Tools")
DEFAULT_LM_EXE = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "LM Studio", "LM Studio.exe")
DEFAULT_CONV_DIR = os.path.join(os.path.expanduser("~"), ".lmstudio", "conversations")
DEFAULT_STRATA_CMD = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "Strata", "terminal", "current", "bin", "strata.cmd"
)
MODEL_PACK_FILE = os.path.join(REPO_DIR, "model_pack.json")
CREATE_NO_WINDOW = 0x08000000


def _auto_detect_gsv_root():
    """Scan common locations for an unzipped GPT-SoVITS directory containing api_v2.py."""
    roots = [os.path.expanduser("~"), r"C:\\", r"D:\\", r"E:\\"]
    for base in roots:
        if not os.path.isdir(base):
            continue
        try:
            for p in sorted(glob.glob(os.path.join(base, "GPT-SoVITS*")), reverse=True):
                if os.path.isdir(p) and os.path.isfile(os.path.join(p, "api_v2.py")):
                    return p
        except Exception:
            continue
    return ""


def _detect_weight_subdirs(gsv_root):
    """Detect existing GPT/SoVITS weight folder names across v2ProPlus / v4 / v3 / v2."""
    gpt_sub = "GPT_weights_v2ProPlus"
    sov_sub = "SoVITS_weights_v2ProPlus"
    if gsv_root and os.path.isdir(gsv_root):
        for cand in ("GPT_weights_v2ProPlus", "GPT_weights_v4", "GPT_weights_v3", "GPT_weights_v2", "GPT_weights"):
            if os.path.isdir(os.path.join(gsv_root, cand)):
                gpt_sub = cand
                break
        for cand in ("SoVITS_weights_v2ProPlus", "SoVITS_weights_v4", "SoVITS_weights_v3", "SoVITS_weights_v2", "SoVITS_weights"):
            if os.path.isdir(os.path.join(gsv_root, cand)):
                sov_sub = cand
                break
    return gpt_sub, sov_sub


def _detect_pythonw(gsv_root=""):
    if gsv_root:
        cand = os.path.join(gsv_root, "runtime", "pythonw.exe")
        if os.path.isfile(cand):
            return cand
    py_dir = os.path.dirname(sys.executable)
    cand = os.path.join(py_dir, "pythonw.exe")
    if os.path.isfile(cand):
        return cand
    return ""


def _detect_python(gsv_root=""):
    if gsv_root:
        cand = os.path.join(gsv_root, "runtime", "python.exe")
        if os.path.isfile(cand):
            return cand
    return sys.executable


def _load_model_pack():
    if not os.path.isfile(MODEL_PACK_FILE):
        return None
    try:
        with open(MODEL_PACK_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and any(data.get(k) for k in ("gpt_url", "sovits_url", "ref_wav_url")):
            return data
    except Exception:
        pass
    return None


def _download_once(url, dst_path, log_fn):
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "LM-Studio-QuickBar-Setup/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dst_path, "wb") as out:
        total = resp.headers.get("Content-Length")
        total = int(total) if total and total.isdigit() else 0
        got = 0
        last_pct = -10
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            out.write(chunk)
            got += len(chunk)
            if total > 0:
                pct = int(got * 100 / total)
                if pct >= last_pct + 20:
                    last_pct = pct
                    log_fn(f"  進度：{pct}% ({got / 1048576:.1f} / {total / 1048576:.1f} MB)")


def _download_file(url, dst_path, log_fn, use_hf_mirror=False):
    candidates = []
    if use_hf_mirror and "https://huggingface.co/" in url:
        candidates.append(url.replace("https://huggingface.co/", "https://hf-mirror.com/", 1))
        candidates.append(url)
    else:
        candidates.append(url)
        if "https://huggingface.co/" in url:
            candidates.append(url.replace("https://huggingface.co/", "https://hf-mirror.com/", 1))

    last_err = None
    for idx, cand_url in enumerate(candidates):
        try:
            tag = "HF 鏡像" if "hf-mirror.com" in cand_url else "官方來源"
            log_fn(f"正在下載（{tag}）：{os.path.basename(dst_path)} ...")
            _download_once(cand_url, dst_path, log_fn)
            log_fn(f"下載完成：{dst_path}")
            return
        except Exception as e:
            last_err = e
            if idx + 1 < len(candidates):
                log_fn(f"  [重試] {tag}連線失敗，自動切換備援來源...")
    raise last_err


def deploy_all(opts, log_fn):
    """Run full deployment cleanly into opts['install_dir']."""
    inst_dir = os.path.abspath(opts["install_dir"].strip())
    lm_exe = opts["lm_exe"].strip()
    conv_dir = opts.get("conv_dir", "").strip() or r"%USERPROFILE%\.lmstudio\conversations"
    gsv_root = opts["gsv_root"].strip()
    install_deps = bool(opts.get("install_deps", True))
    install_shortcut = bool(opts.get("install_shortcut", True))
    use_model_pack = bool(opts.get("use_model_pack", False))
    use_hf_mirror = bool(opts.get("use_hf_mirror", False))
    local_gpt = opts.get("local_gpt", "").strip()
    local_sovits = opts.get("local_sovits", "").strip()
    local_ref_wav = opts.get("local_ref_wav", "").strip()
    local_ref_text = opts.get("local_ref_text", "").strip()

    qb_dir = os.path.join(inst_dir, "quickbar")
    tts_dir = os.path.join(inst_dir, "auto-tts")
    st_dir = os.path.join(inst_dir, "strata-console")
    bak_dir = os.path.join(inst_dir, "backups")
    for d in (qb_dir, tts_dir, st_dir, bak_dir):
        os.makedirs(d, exist_ok=True)
    log_fn(f"1. 已建立目錄結構：{inst_dir}")

    # Copy QuickBar files
    for fn in ("lm_quick_bar.py", "launch_lm_with_bar.vbs", "install_shortcut.ps1"):
        src = os.path.join(REPO_DIR, fn)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(qb_dir, fn))

    # Copy Auto-TTS files (including one-click auto optimizer & trainer)
    for fn in ("lm_auto_tts.py", "tts_auto_optimizer.py", "auto_trainer.py", "start_auto_tts.bat", "requirements.txt", "tts_config.example.json"):
        src = os.path.join(REPO_DIR, "auto-tts", fn)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(tts_dir, fn))

    # Copy Strata Console files
    for fn in ("strata_console.bat", "strata_probe.ps1", "strata_slots.example.txt"):
        src = os.path.join(REPO_DIR, "strata-console", fn)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(st_dir, fn))

    slots_dst = os.path.join(st_dir, "strata_slots.txt")
    if not os.path.isfile(slots_dst):
        shutil.copy2(os.path.join(st_dir, "strata_slots.example.txt"), slots_dst)
    log_fn("2. 已複製 QuickBar / Auto-TTS / Strata Console 模組檔案")

    # Write QuickBar config.json pointing to installed scripts & detected pythonw
    pyw_path = _detect_pythonw(gsv_root)
    qb_cfg = {
        "target_process": os.path.basename(lm_exe) if lm_exe else "LM Studio.exe",
        "lm_exe": lm_exe,
        "pythonw_path": pyw_path,
        "dock_mode": "center-left",
        "dock_offset_y": 6,
        "show_vram": True,
        "poll_interval_sec": 2.0,
        "buttons": [
            {
                "label": "語音",
                "launch": os.path.join(tts_dir, "start_auto_tts.bat"),
                "port": 9880,
                "toggle_stop_cmd": (
                    "Get-CimInstance Win32_Process | Where-Object { "
                    "$_.CommandLine -like '*api_v2.py*' -or $_.CommandLine -like '*lm_auto_tts.py*' "
                    "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
                ),
            },
            {
                "label": "Strata",
                "launch": os.path.join(st_dir, "strata_console.bat"),
                "port": 8080,
                "toggle_stop_cmd": f"& powershell -NoProfile -ExecutionPolicy Bypass -File '{os.path.join(st_dir, 'strata_probe.ps1')}' -Mode stop -Port 8080",
            },
        ],
    }
    with open(os.path.join(qb_dir, "config.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(qb_cfg, f, ensure_ascii=False, indent=2)
    log_fn(f"3. 已寫入 quickbar/config.json（pythonw: {pyw_path or 'PATH 自動偵測'}）")

    # Handle optional model pack download or local weight import into GPT-SoVITS
    ref_presets = {}
    gpt_sub, sov_sub = _detect_weight_subdirs(gsv_root)
    init_gpt_rel = ""
    init_sov_rel = ""
    init_ref_key = "default"
    if gsv_root and os.path.isdir(gsv_root):
        gpt_dst_dir = os.path.join(gsv_root, gpt_sub)
        sovits_dst_dir = os.path.join(gsv_root, sov_sub)
        ref_dst_dir = os.path.join(gsv_root, "Reference Audio")

        pack = _load_model_pack() if use_model_pack else None
        if pack:
            log_fn(f"4. 偵測到預裝語音模型包：{pack.get('name', 'Voice Pack')}")
            if pack.get("gpt_url"):
                g_fn = pack.get("gpt_filename", "preset_gpt.ckpt")
                g_dst = os.path.join(gpt_dst_dir, g_fn)
                _download_file(
                    pack["gpt_url"],
                    g_dst,
                    log_fn,
                    use_hf_mirror=use_hf_mirror,
                )
                init_gpt_rel = f"{gpt_sub}/{g_fn}"
            if pack.get("sovits_url"):
                s_fn = pack.get("sovits_filename", "preset_sovits.pth")
                s_dst = os.path.join(sovits_dst_dir, s_fn)
                _download_file(
                    pack["sovits_url"],
                    s_dst,
                    log_fn,
                    use_hf_mirror=use_hf_mirror,
                )
                init_sov_rel = f"{sov_sub}/{s_fn}"
            if pack.get("ref_wav_url"):
                ref_path = os.path.join(ref_dst_dir, pack.get("ref_wav_filename", "preset_ref.wav"))
                _download_file(pack["ref_wav_url"], ref_path, log_fn, use_hf_mirror=use_hf_mirror)
                pname = pack.get("preset_name", "預裝語音")
                ref_presets[pname] = {
                    "key": "preset",
                    "wav": ref_path,
                    "text": pack.get("ref_text", ""),
                    "aux": [],
                }
                init_ref_key = "preset"

        if local_gpt and os.path.isfile(local_gpt):
            os.makedirs(gpt_dst_dir, exist_ok=True)
            dst = os.path.join(gpt_dst_dir, os.path.basename(local_gpt))
            if os.path.abspath(local_gpt) != os.path.abspath(dst):
                shutil.copy2(local_gpt, dst)
            init_gpt_rel = f"{gpt_sub}/{os.path.basename(dst)}"
            log_fn(f"   已匯入 GPT 權重：{os.path.basename(dst)}")

        if local_sovits and os.path.isfile(local_sovits):
            os.makedirs(sovits_dst_dir, exist_ok=True)
            dst = os.path.join(sovits_dst_dir, os.path.basename(local_sovits))
            if os.path.abspath(local_sovits) != os.path.abspath(dst):
                shutil.copy2(local_sovits, dst)
            init_sov_rel = f"{sov_sub}/{os.path.basename(dst)}"
            log_fn(f"   已匯入 SoVITS 權重：{os.path.basename(dst)}")

        if local_ref_wav and os.path.isfile(local_ref_wav):
            os.makedirs(ref_dst_dir, exist_ok=True)
            dst = os.path.join(ref_dst_dir, os.path.basename(local_ref_wav))
            if os.path.abspath(local_ref_wav) != os.path.abspath(dst):
                shutil.copy2(local_ref_wav, dst)
            ref_presets["自訂參考語氣"] = {
                "key": "custom",
                "wav": dst,
                "text": local_ref_text,
                "aux": [],
            }
            init_ref_key = "custom"
            log_fn(f"   已匯入參考音訊：{os.path.basename(dst)}")

    if not ref_presets:
        ref_presets["Default"] = {
            "key": "default",
            "wav": os.path.join(gsv_root or r"C:\path\to\GPT-SoVITS", "Reference Audio", "sample_5s.wav"),
            "text": "Replace with the exact transcript of your reference audio.",
            "aux": [],
        }

    tts_cfg = {
        "gsv_root": gsv_root or r"C:\path\to\GPT-SoVITS",
        "conv_dir": conv_dir,
        "api_host": "127.0.0.1",
        "api_port": 9880,
        "gpt_weight_subdir": gpt_sub,
        "sovits_weight_subdir": sov_sub,
        "ref_presets": ref_presets,
    }
    with open(os.path.join(tts_dir, "tts_config.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(tts_cfg, f, ensure_ascii=False, indent=2)

    # Pre-initialize tts_params.txt if not present so new users don't start with empty paths
    params_path = os.path.join(tts_dir, "tts_params.txt")
    if not os.path.isfile(params_path):
        init_lines = [
            f"gpt_model={init_gpt_rel}",
            f"sovits_model={init_sov_rel}",
            "text_lang=zh",
            "prompt_lang=ja",
            "top_k=12",
            "top_p=0.85",
            "temperature=0.65",
            "repetition_penalty=1.45",
            "speed_factor=1.0",
            "streaming_mode=2",
            "min_chunk_length=16",
            f"ref_preset={init_ref_key}",
        ]
        with open(params_path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(init_lines) + "\n")
    log_fn(f"5. 已寫入 auto-tts/tts_config.json（權重子目錄：{gpt_sub} / {sov_sub}）")

    # Optionally install numpy + sounddevice + faster-whisper into target Python
    if install_deps:
        py_exec = _detect_python(gsv_root)
        check = subprocess.run(
            [py_exec, "-c", "import numpy, sounddevice, faster_whisper"],
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
        )
        if check.returncode == 0:
            log_fn("6. 依賴檢查通過（numpy、sounddevice、faster-whisper 已就緒）")
        else:
            log_fn(f"6. 正在安裝語音與自動優化套件（numpy、sounddevice、faster-whisper）到 {py_exec} ...")
            req_file = os.path.join(tts_dir, "requirements.txt")
            res = subprocess.run(
                [py_exec, "-m", "pip", "install", "-r", req_file],
                creationflags=CREATE_NO_WINDOW,
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                log_fn("   套件安裝完成！")
            else:
                log_fn("   [警告] 自動安裝套件失敗，可稍後手動執行 pip install -r auto-tts/requirements.txt")

    # Optionally wire Desktop LM Studio shortcut
    if install_shortcut:
        ps1 = os.path.join(qb_dir, "install_shortcut.ps1")
        if os.path.isfile(ps1):
            log_fn("7. 正在綁定桌面 LM Studio 捷徑（自動備份原捷徑）...")
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1],
                creationflags=CREATE_NO_WINDOW,
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                log_fn("   桌面捷徑綁定完成！")
            else:
                log_fn(f"   [警告] 捷徑綁定回傳非零：{res.stderr.strip()[:120]}")

    log_fn("=== 部署完成！ ===")
    return inst_dir


class SetupWizard:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("LM Studio QuickBar 一鍵部署精靈")
        self.root.geometry("680x735")
        self.root.resizable(False, False)

        self.pack = _load_model_pack()

        self.install_dir_var = tk.StringVar(value=DEFAULT_INSTALL_DIR)
        self.lm_exe_var = tk.StringVar(value=DEFAULT_LM_EXE if os.path.isfile(DEFAULT_LM_EXE) else "")
        self.conv_dir_var = tk.StringVar(value=DEFAULT_CONV_DIR if os.path.isdir(DEFAULT_CONV_DIR) else r"%USERPROFILE%\.lmstudio\conversations")
        self.gsv_root_var = tk.StringVar(value=_auto_detect_gsv_root())
        self.local_gpt_var = tk.StringVar(value="")
        self.local_sovits_var = tk.StringVar(value="")
        self.local_ref_wav_var = tk.StringVar(value="")
        self.local_ref_text_var = tk.StringVar(value="")
        self.install_deps_var = tk.BooleanVar(value=True)
        self.install_shortcut_var = tk.BooleanVar(value=True)
        self.use_model_pack_var = tk.BooleanVar(value=bool(self.pack))
        self.use_hf_mirror_var = tk.BooleanVar(value=False)

        self._build_ui()

    def _row_path(self, parent, label, var, browse_cmd, hint=""):
        ttk.Label(parent, text=label).pack(anchor="w")
        if hint:
            ttk.Label(parent, text=hint, foreground="#666666").pack(anchor="w")
        r = ttk.Frame(parent)
        r.pack(fill="x", pady=(2, 8))
        ttk.Entry(r, textvariable=var).pack(side="left", fill="x", expand=True)
        ttk.Button(r, text="瀏覽…", command=browse_cmd, width=9).pack(side="left", padx=(6, 0))

    def _build_ui(self):
        pad = ttk.Frame(self.root, padding=14)
        pad.pack(fill="both", expand=True)

        ttk.Label(
            pad,
            text="LM Studio QuickBar ＋ 語音控制台 ＋ Strata 一鍵部署精靈",
            font=("Microsoft JhengHei UI", 12, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            pad,
            text="選定安裝資料夾後按「開始一鍵部署」，程式會自動建好目錄、設定檔與桌面 LM Studio 聯動捷徑。",
            foreground="#555555",
        ).pack(anchor="w", pady=(2, 10))

        self._row_path(
            pad,
            "① 工具安裝總目錄（可自由更改，不會動到 LM Studio 安裝目錄）：",
            self.install_dir_var,
            self._pick_install_dir,
        )
        self._row_path(
            pad,
            "② LM Studio.exe 路徑（自動偵測）：",
            self.lm_exe_var,
            self._pick_lm_exe,
        )
        self._row_path(
            pad,
            "③ LM Studio 對話紀錄目錄（自動偵測；若你搬過 LM Studio 資料夾請手動定位）：",
            self.conv_dir_var,
            self._pick_conv_dir,
        )
        self._row_path(
            pad,
            "④ GPT-SoVITS 專案目錄（自動搜尋 api_v2.py 所在目錄；沒裝可先留空）：",
            self.gsv_root_var,
            self._pick_gsv_root,
        )

        # Optional voice weights box
        box = ttk.LabelFrame(pad, text="⑤ 語音模型預裝（選填；之後也可在快速條控制面板點「匯入權重」）", padding=8)
        box.pack(fill="x", pady=(2, 8))
        if self.pack:
            ttk.Checkbutton(
                box,
                text=f"自動從 model_pack.json 下載預裝模型包（{self.pack.get('name', 'Voice Pack')}）",
                variable=self.use_model_pack_var,
            ).pack(anchor="w", pady=(0, 2))
            ttk.Checkbutton(
                box,
                text="優先使用 HF 鏡像加速（hf-mirror.com，國內網路推薦；直連失敗也會自動切換）",
                variable=self.use_hf_mirror_var,
            ).pack(anchor="w", pady=(0, 6))
        else:
            ttk.Label(
                box,
                text="（未偵測到 model_pack.json；可直接選本機 .ckpt / .pth，或略過等啟動後再匯入）",
                foreground="#666666",
            ).pack(anchor="w", pady=(0, 4))

        r_g = ttk.Frame(box)
        r_g.pack(fill="x", pady=2)
        ttk.Label(r_g, text="GPT (.ckpt)：", width=13).pack(side="left")
        ttk.Entry(r_g, textvariable=self.local_gpt_var).pack(side="left", fill="x", expand=True)
        ttk.Button(r_g, text="選擇…", command=self._pick_gpt, width=8).pack(side="left", padx=(6, 0))

        r_s = ttk.Frame(box)
        r_s.pack(fill="x", pady=2)
        ttk.Label(r_s, text="SoVITS (.pth)：", width=13).pack(side="left")
        ttk.Entry(r_s, textvariable=self.local_sovits_var).pack(side="left", fill="x", expand=True)
        ttk.Button(r_s, text="選擇…", command=self._pick_sovits, width=8).pack(side="left", padx=(6, 0))

        r_w = ttk.Frame(box)
        r_w.pack(fill="x", pady=2)
        ttk.Label(r_w, text="參考音訊(.wav)：", width=13).pack(side="left")
        ttk.Entry(r_w, textvariable=self.local_ref_wav_var).pack(side="left", fill="x", expand=True)
        ttk.Button(r_w, text="選擇…", command=self._pick_ref_wav, width=8).pack(side="left", padx=(6, 0))

        r_t = ttk.Frame(box)
        r_t.pack(fill="x", pady=2)
        ttk.Label(r_t, text="參考台詞：", width=13).pack(side="left")
        ttk.Entry(r_t, textvariable=self.local_ref_text_var).pack(side="left", fill="x", expand=True)

        opts_row = ttk.Frame(pad)
        opts_row.pack(fill="x", pady=(4, 8))
        ttk.Checkbutton(
            opts_row, text="自動檢查並補裝語音與一鍵優化套件（numpy、sounddevice、faster-whisper）", variable=self.install_deps_var
        ).pack(anchor="w")
        ttk.Checkbutton(
            opts_row, text="自動綁定桌面 LM Studio 捷徑聯動（會先備份原捷徑）", variable=self.install_shortcut_var
        ).pack(anchor="w")

        btn_row = ttk.Frame(pad)
        btn_row.pack(fill="x", pady=(2, 8))
        self.go_btn = ttk.Button(btn_row, text="開始一鍵部署", command=self._start_deploy)
        self.go_btn.pack(side="left")
        ttk.Button(btn_row, text="關閉", command=self.root.destroy).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(pad, height=9, state="disabled", font=("Consolas", 9))
        self.log_box.pack(fill="both", expand=True)

    def _pick_install_dir(self):
        d = filedialog.askdirectory(title="選擇工具安裝總目錄", initialdir=self.install_dir_var.get() or os.path.expanduser("~"))
        if d:
            self.install_dir_var.set(d)

    def _pick_lm_exe(self):
        p = filedialog.askopenfilename(title="選擇 LM Studio.exe", filetypes=[("LM Studio", "*.exe")])
        if p:
            self.lm_exe_var.set(p)

    def _pick_conv_dir(self):
        d = filedialog.askdirectory(
            title="選擇 LM Studio conversations 對話紀錄資料夾",
            initialdir=os.path.expandvars(self.conv_dir_var.get()) or os.path.expanduser("~"),
        )
        if d:
            self.conv_dir_var.set(d)

    def _pick_gsv_root(self):
        d = filedialog.askdirectory(title="選擇 GPT-SoVITS 專案目錄（含 api_v2.py）")
        if d:
            if not os.path.isfile(os.path.join(d, "api_v2.py")):
                messagebox.showwarning("路徑提醒", "所選資料夾內沒找到 api_v2.py，請確認是否選到了 GPT-SoVITS 根目錄。")
            self.gsv_root_var.set(d)

    def _pick_gpt(self):
        p = filedialog.askopenfilename(title="選擇 GPT 權重 (.ckpt)", filetypes=[("GPT (*.ckpt)", "*.ckpt")])
        if p:
            self.local_gpt_var.set(p)

    def _pick_sovits(self):
        p = filedialog.askopenfilename(title="選擇 SoVITS 權重 (.pth)", filetypes=[("SoVITS (*.pth)", "*.pth")])
        if p:
            self.local_sovits_var.set(p)

    def _pick_ref_wav(self):
        p = filedialog.askopenfilename(title="選擇 4-7 秒參考音訊 (.wav)", filetypes=[("WAV (*.wav)", "*.wav")])
        if p:
            self.local_ref_wav_var.set(p)

    def _log(self, msg):
        def append():
            self.log_box.configure(state="normal")
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        self.root.after(0, append)

    def _start_deploy(self):
        inst = self.install_dir_var.get().strip()
        if not inst:
            messagebox.showwarning("提醒", "請先選擇安裝資料夾。")
            return
        self.go_btn.configure(state="disabled")
        opts = {
            "install_dir": inst,
            "lm_exe": self.lm_exe_var.get(),
            "conv_dir": self.conv_dir_var.get(),
            "gsv_root": self.gsv_root_var.get(),
            "install_deps": self.install_deps_var.get(),
            "install_shortcut": self.install_shortcut_var.get(),
            "use_model_pack": self.use_model_pack_var.get(),
            "use_hf_mirror": self.use_hf_mirror_var.get(),
            "local_gpt": self.local_gpt_var.get(),
            "local_sovits": self.local_sovits_var.get(),
            "local_ref_wav": self.local_ref_wav_var.get(),
            "local_ref_text": self.local_ref_text_var.get(),
        }

        def worker():
            try:
                final_dir = deploy_all(opts, self._log)
                guide = (
                    f"部署已完成！所有檔案已整理至：\n{final_dir}\n\n"
                    "【首次使用指引】\n"
                    "1. 雙擊桌面「LM Studio」圖示，標題列就會自動出現迷你快捷條。\n"
                    "   （若平時點工作列圖示，請取消舊釘選再把桌面這顆重釘回去）\n"
                    "2. 點快捷條「語音」→ 打開控制台後，可按「匯入權重」分別選入 .ckpt 與 .pth。\n"
                    "3. 點快捷條「Strata」→ 若尚未安裝模型，畫面會引導你按 [M] 開啟模型資料夾放入模型；\n"
                    "   若要在 LM Studio 內連接 Strata，請於 LM Studio 插件商店搜尋安裝 yuanjumay/strata-endpoint。"
                )
                self.root.after(0, lambda: messagebox.showinfo("部署完成", guide))
            except Exception as e:
                self._log(f"[錯誤] {e}")
                self.root.after(0, lambda err=str(e): messagebox.showerror("部署失敗", err))
            finally:
                self.root.after(0, lambda: self.go_btn.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    SetupWizard().run()
