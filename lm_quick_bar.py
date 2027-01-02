import ctypes
from ctypes import wintypes
import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
import urllib.parse
import urllib.request

# Enable DPI awareness so Win32 GetWindowRect matches Tkinter geometry 1:1 on 2K/4K scaling.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
EXAMPLE_CONFIG_FILE = os.path.join(APP_DIR, "config.example.json")
POS_FILE = os.path.join(APP_DIR, "quick_bar_pos.json")
CREATE_NO_WINDOW = 0x08000000

TTS_STREAM_OPTIONS = [
    (2, "模式 2：平衡串流（推薦）"),
    (3, "模式 3：極速串流（最快出聲）"),
    (0, "關閉串流（原版整句）"),
]

TTS_LANG_OPTIONS = [
    ("zh", "中文 (zh)"),
    ("ja", "日文 (ja)"),
    ("en", "英文 (en)"),
    ("yue", "粵語 (yue)"),
    ("ko", "韓文 (ko)"),
    ("auto", "自動偵測 (auto)"),
]

DEFAULT_CONFIG = {
    "target_process": "LM Studio.exe",
    "dock_mode": "center-left",  # "center-left" | "top-right"
    "dock_offset_y": 6,
    "show_vram": True,
    "poll_interval_sec": 2.0,
    "buttons": [
        {
            "label": "Voice",
            "launch": "",
            "port": 9880,
            "toggle_stop_cmd": "",
        },
        {
            "label": "Server",
            "launch": "",
            "port": 8080,
            "toggle_stop_cmd": "",
        },
    ],
}

_user32 = ctypes.windll.user32
_EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_GWLP_HWNDPARENT = -8
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010

try:
    _SetWindowLongPtrW = _user32.SetWindowLongPtrW
except AttributeError:
    _SetWindowLongPtrW = _user32.SetWindowLongW
_SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_SetWindowLongPtrW.restype = ctypes.c_void_p


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


def _load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    path = CONFIG_FILE if os.path.isfile(CONFIG_FILE) else EXAMPLE_CONFIG_FILE
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception:
            pass
    return cfg


def _bind_owner_hwnd(child_hwnd, owner_hwnd):
    if not child_hwnd or not owner_hwnd:
        return False
    try:
        _SetWindowLongPtrW(child_hwnd, _GWLP_HWNDPARENT, owner_hwnd)
        _user32.SetWindowPos(child_hwnd, 0, 0, 0, 0, 0, _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
        return True
    except Exception:
        return False


def _virtual_screen_bounds():
    vx = int(_user32.GetSystemMetrics(76))
    vy = int(_user32.GetSystemMetrics(77))
    vw = int(_user32.GetSystemMetrics(78))
    vh = int(_user32.GetSystemMetrics(79))
    if vw <= 0 or vh <= 0:
        return 0, 0, 1920, 1080
    return vx, vy, vx + vw, vy + vh


def _get_process_pids(image_name):
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
            creationflags=CREATE_NO_WINDOW,
            timeout=2,
            text=True,
        )
        pids = set()
        target = image_name.lower()
        for line in out.splitlines():
            line = line.strip()
            if not line or target not in line.lower():
                continue
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[1].isdigit():
                pids.add(int(parts[1]))
        return pids
    except Exception:
        return set()


def _find_main_hwnd(pids):
    if not pids:
        return None
    best = None
    best_area = 0

    def cb(hwnd, _lparam):
        nonlocal best, best_area
        if not _user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pids:
            return True
        if _user32.IsIconic(hwnd):
            if best is None:
                best = hwnd
            return True
        r = _RECT()
        if _user32.GetWindowRect(hwnd, ctypes.byref(r)):
            w = r.right - r.left
            h = r.bottom - r.top
            area = w * h
            if w >= 300 and h >= 200 and area > best_area:
                best = hwnd
                best_area = area
        return True

    _user32.EnumWindows(_EnumWindowsProc(cb), 0)
    return best


def _get_hwnd_state(hwnd):
    if not hwnd or not _user32.IsWindow(hwnd) or not _user32.IsWindowVisible(hwnd):
        return False, False, None
    if _user32.IsIconic(hwnd):
        return True, True, None
    r = _RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False, False, None
    if (r.right - r.left) < 200 or (r.bottom - r.top) < 150:
        return False, False, None
    return True, False, (int(r.left), int(r.top), int(r.right), int(r.bottom))


def _port_open(port, timeout=0.08):
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _query_vram():
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            creationflags=CREATE_NO_WINDOW,
            timeout=2,
            text=True,
        ).strip()
        line = out.splitlines()[0]
        used_s, total_s = [x.strip() for x in line.split(",")[:2]]
        return float(used_s) / 1024.0, float(total_s) / 1024.0
    except Exception:
        return None, None


def _run_launch(cmd_or_path):
    if not cmd_or_path:
        return
    expanded = os.path.expandvars(os.path.expanduser(str(cmd_or_path)))
    if os.path.isfile(expanded):
        subprocess.Popen(["cmd.exe", "/c", "start", "", expanded], creationflags=CREATE_NO_WINDOW)
    else:
        subprocess.Popen(["cmd.exe", "/c", expanded], creationflags=CREATE_NO_WINDOW)


def _run_stop(stop_cmd, wait=False):
    if not stop_cmd:
        return
    if wait:
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", str(stop_cmd)],
                creationflags=CREATE_NO_WINDOW,
                timeout=8,
            )
        except Exception:
            pass
    else:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", str(stop_cmd)],
            creationflags=CREATE_NO_WINDOW,
        )


def _read_log_tail(path, max_lines=14):
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip() for ln in f.readlines() if ln.strip()]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def _load_pos():
    try:
        with open(POS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_pos(data):
    try:
        with open(POS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


class QuickBar:
    BG = "#1b1d24"
    BORDER = "#363a47"
    BTN_BG = "#262936"
    BTN_HOVER = "#323648"
    FG = "#e5e7eb"
    MUTED = "#9ca3af"
    GREEN = "#4ade80"
    AMBER = "#fbbf24"
    RED = "#f87171"
    CYAN = "#38bdf8"

    def __init__(self, follow=False, config=None):
        self.cfg = config if config is not None else _load_config()
        self.follow = follow
        self.target_process = str(self.cfg.get("target_process", "LM Studio.exe"))
        self.dock_mode = str(self.cfg.get("dock_mode", "center-left"))
        self.dock_offset_y = int(self.cfg.get("dock_offset_y", 6))
        self.show_vram = bool(self.cfg.get("show_vram", True))
        self.poll_sec = max(0.5, float(self.cfg.get("poll_interval_sec", 1.5)))
        self._voice_btn_idx = None
        self._server_btn_idx = None
        self._voice_resetting = False
        self._voice_starting = False
        self._prev_server_state = "init"
        self._toast_win = None
        self._toast_after_id = None
        self._tts_panel = None
        self._tts_save_after = None
        self._opt_win = None
        self._opt_cancel = None
        self._opt_running = False
        self._active_profile = ""
        self._tts_opt_mod = None

        self.collapsed = False
        self._dragging = False
        self._drag_dx = 0
        self._drag_dy = 0
        self._alive = True
        self._target_seen = False
        self._target_miss = 0
        self._target_hwnd = None
        self._bound_owner = None
        self._target_rect = None
        self._hidden = False
        self._start_ts = time.monotonic()

        saved = _load_pos()
        self._rel_x = saved.get("rel_x")
        self._rel_y = saved.get("rel_y")
        self._abs_x = int(saved.get("x", 120))
        self._abs_y = int(saved.get("y", 18))

        self.root = tk.Tk()
        self.root.title("LM Studio QuickBar")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", False)
        self.root.configure(bg=self.BORDER)

        self.inner = tk.Frame(self.root, bg=self.BG, padx=5, pady=3)
        self.inner.pack(padx=1, pady=1)

        self.grip = tk.Label(
            self.inner,
            text="⠿",
            bg=self.BG,
            fg=self.MUTED,
            font=("Segoe UI Symbol", 10),
            cursor="fleur",
            padx=3,
        )
        self.grip.pack(side="left")
        self._bind_drag(self.grip)
        self._bind_drag(self.inner)
        self.grip.bind("<Double-Button-1>", self._reset_dock_pos)

        self.body = tk.Frame(self.inner, bg=self.BG)
        self.body.pack(side="left")

        self._btn_items = []
        self.stop_btn = None
        self.replay_btn = None
        self.reset_btn = None
        self.tts_menu_btn = None
        self.server_led = None
        for idx, bcfg in enumerate(self.cfg.get("buttons", [])):
            label = str(bcfg.get("label", f"Btn{idx+1}"))
            port = bcfg.get("port")
            init_txt = f"○ {label}" if port else label
            btn = self._make_btn(self.body, init_txt, lambda i=idx: self._on_btn_click(i))
            btn.pack(side="left", padx=(2 if idx == 0 else 0, 2 if port == 9880 else 4))
            self._btn_items.append(
                {
                    "widget": btn,
                    "label": label,
                    "launch": bcfg.get("launch", ""),
                    "port": port,
                    "stop_cmd": bcfg.get("toggle_stop_cmd", ""),
                    "active": False,
                }
            )
            if port == 9880 and self._voice_btn_idx is None:
                self._voice_btn_idx = idx
                self.stop_btn = self._make_btn(self.body, "停止", self._on_voice_stop, padx=5)
                self.stop_btn.pack(side="left", padx=(0, 2))
                self.replay_btn = self._make_btn(self.body, "重讀", self._on_voice_replay, padx=5)
                self.replay_btn.pack(side="left", padx=(0, 2))
                self.reset_btn = self._make_btn(self.body, "Reset", self._on_voice_reset, padx=5)
                self.reset_btn.pack(side="left", padx=(0, 2))
                self.tts_menu_btn = tk.Label(
                    self.body,
                    text="TTS ▾",
                    bg=self.BTN_BG,
                    fg=self.CYAN,
                    font=("Segoe UI", 9, "bold"),
                    cursor="hand2",
                    padx=6,
                    pady=2,
                )
                self.tts_menu_btn.pack(side="left", padx=(0, 4))
                self.tts_menu_btn.bind("<Button-1>", self._open_tts_menu)
                self.tts_menu_btn.bind("<Enter>", lambda _e: self.tts_menu_btn.configure(bg=self.BTN_HOVER))
                self.tts_menu_btn.bind("<Leave>", lambda _e: self.tts_menu_btn.configure(bg=self.BTN_BG))
            elif port == 8080 and self._server_btn_idx is None:
                self._server_btn_idx = idx
                self.server_led = tk.Label(
                    self.body,
                    text="● 已卸載 ▾",
                    bg=self.BTN_BG,
                    fg=self.RED,
                    font=("Segoe UI", 9, "bold"),
                    cursor="hand2",
                    padx=6,
                    pady=2,
                )
                self.server_led.pack(side="left", padx=(0, 4))
                self.server_led.bind("<Button-1>", self._open_server_menu)
                self.server_led.bind("<Enter>", lambda _e: self.server_led.configure(bg=self.BTN_HOVER))
                self.server_led.bind("<Leave>", lambda _e: self.server_led.configure(bg=self.BTN_BG))

        self.vram_lbl = None
        if self.show_vram:
            self.vram_lbl = tk.Label(
                self.body,
                text="VRAM --G",
                bg=self.BG,
                fg=self.MUTED,
                font=("Consolas", 9, "bold"),
                cursor="hand2",
                padx=4,
            )
            self.vram_lbl.pack(side="left", padx=(2, 4))
            self.vram_lbl.bind("<Button-1>", lambda _e: self.refresh_now())

        self.fold_btn = self._make_btn(self.inner, "▾", self.toggle_fold, padx=5)
        self.fold_btn.pack(side="left", padx=(2, 2))

        self.close_btn = self._make_btn(self.inner, "×", self.close, padx=5)
        self.close_btn.pack(side="left")

        self.root.update_idletasks()
        vx0, vy0, vx1, vy1 = _virtual_screen_bounds()
        x = max(vx0, min(vx1 - 120, self._abs_x))
        y = max(vy0, min(vy1 - 40, self._abs_y))
        self.root.geometry(f"+{x}+{y}")

    def _make_btn(self, parent, text, cmd, padx=7):
        btn = tk.Label(
            parent,
            text=text,
            bg=self.BTN_BG,
            fg=self.FG,
            font=("Segoe UI", 9),
            padx=padx,
            pady=2,
            cursor="hand2",
        )
        btn.bind("<Button-1>", lambda _e: cmd())
        btn.bind("<Enter>", lambda _e, b=btn: b.configure(bg=self.BTN_HOVER))
        btn.bind("<Leave>", lambda _e, b=btn: b.configure(bg=self.BTN_BG))
        return btn

    def _bind_drag(self, widget):
        widget.bind("<Button-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_move)
        widget.bind("<ButtonRelease-1>", self._on_drag_end)

    def _on_drag_start(self, event):
        self._dragging = True
        self._drag_dx = event.x_root - self.root.winfo_x()
        self._drag_dy = event.y_root - self.root.winfo_y()

    def _on_drag_move(self, event):
        self.root.geometry(f"+{event.x_root - self._drag_dx}+{event.y_root - self._drag_dy}")

    def _on_drag_end(self, _event):
        self._dragging = False
        cur_x = self.root.winfo_x()
        cur_y = self.root.winfo_y()
        self._abs_x, self._abs_y = cur_x, cur_y
        data = {"x": cur_x, "y": cur_y}
        if self._target_rect is not None:
            left, top, _, _ = self._target_rect
            self._rel_x = cur_x - left
            self._rel_y = cur_y - top
            data["rel_x"] = self._rel_x
            data["rel_y"] = self._rel_y
        _save_pos(data)

    def _reset_dock_pos(self, _event=None):
        self._rel_x = None
        self._rel_y = None
        try:
            if os.path.isfile(POS_FILE):
                os.remove(POS_FILE)
        except Exception:
            pass
        if self._target_rect is not None:
            self._dock_to_rect(self._target_rect)

    def _get_self_hwnd(self):
        try:
            wf = self.root.wm_frame()
            if wf and wf != "0x0":
                return int(wf, 16)
        except Exception:
            pass
        try:
            return int(self.root.winfo_id())
        except Exception:
            return None

    def _ensure_owner_bound(self, target_hwnd):
        if not target_hwnd or target_hwnd == self._bound_owner:
            return
        self_hwnd = self._get_self_hwnd()
        if self_hwnd and _bind_owner_hwnd(self_hwnd, target_hwnd):
            self._bound_owner = target_hwnd

    def _dock_to_rect(self, rect):
        if self._dragging or rect is None:
            return
        left, top, right, _bottom = rect
        bar_w = max(80, self.root.winfo_width())
        if self._rel_x is not None and self._rel_y is not None:
            x = left + int(self._rel_x)
            y = top + int(self._rel_y)
        elif self.dock_mode == "top-right":
            x = max(left + 12, right - bar_w - 170)
            y = max(0, top + self.dock_offset_y)
        else:
            center_x = (left + right) // 2
            x = max(left + 12, center_x - 115 - bar_w)
            y = max(0, top + self.dock_offset_y)
        vx0, vy0, vx1, vy1 = _virtual_screen_bounds()
        x = max(vx0, min(vx1 - 60, x))
        y = max(vy0, min(vy1 - 32, y))
        if abs(self.root.winfo_x() - x) > 1 or abs(self.root.winfo_y() - y) > 1:
            self.root.geometry(f"+{x}+{y}")

    def _track_window_tick(self):
        if not self._alive:
            return
        hwnd = self._target_hwnd
        if hwnd is not None:
            valid, minimized, rect = _get_hwnd_state(hwnd)
            if not valid:
                self._target_hwnd = None
                self._bound_owner = None
                self._target_rect = None
            elif minimized:
                if not self._hidden:
                    self.root.withdraw()
                    self._hidden = True
            else:
                if self._hidden:
                    self.root.deiconify()
                    self._hidden = False
                self._ensure_owner_bound(hwnd)
                self._target_rect = rect
                self._dock_to_rect(rect)
        self.root.after(40, self._track_window_tick)

    def _on_btn_click(self, idx):
        item = self._btn_items[idx]
        if idx == self._voice_btn_idx:
            self._toggle_voice_silent(item)
            return
        if item["active"] and item["stop_cmd"]:
            item["widget"].configure(text=f"… {item['label']}", fg=self.AMBER)
            threading.Thread(target=_run_stop, args=(item["stop_cmd"],), daemon=True).start()
            self.root.after(1200, self.refresh_now)
        elif item["launch"]:
            if item["port"]:
                item["widget"].configure(text=f"… {item['label']}", fg=self.AMBER)
            threading.Thread(target=_run_launch, args=(item["launch"],), daemon=True).start()
            self.root.after(2000, self.refresh_now)

    def _get_tts_opt(self):
        if self._tts_opt_mod is not None:
            return self._tts_opt_mod
        tdir = self._voice_trigger_dir()
        if tdir and os.path.isdir(tdir) and tdir not in sys.path:
            sys.path.insert(0, tdir)
        try:
            import tts_auto_optimizer as mod
            self._tts_opt_mod = mod
        except Exception:
            self._tts_opt_mod = None
        return self._tts_opt_mod

    def _warmup_tts_api(self):
        try:
            tdir = self._voice_trigger_dir()
            tcfg = self._load_tts_config()
            host = str(tcfg.get("api_host", "127.0.0.1"))
            port = int(tcfg.get("api_port", 9880))
            cfg = self._load_tts_params()
            if cfg.get("gpt_model") and cfg.get("sovits_model"):
                self._apply_tts_models_api(cfg["gpt_model"], cfg["sovits_model"])
            opt = self._get_tts_opt()
            ref_wav, ref_txt = ("", "")
            if opt is not None:
                ref_wav, ref_txt = opt.resolve_ref_info(cfg.get("ref_preset", ""), base_dir=tdir)
            if not ref_wav or not os.path.isfile(ref_wav):
                return
            payload = {
                "text": "你好。",
                "text_lang": cfg.get("text_lang", "zh"),
                "ref_audio_path": ref_wav,
                "prompt_text": ref_txt,
                "prompt_lang": cfg.get("prompt_lang", "ja"),
                "top_k": int(cfg.get("top_k", 12)),
                "top_p": float(cfg.get("top_p", 0.85)),
                "temperature": float(cfg.get("temperature", 0.65)),
                "repetition_penalty": float(cfg.get("repetition_penalty", 1.45)),
                "speed_factor": float(cfg.get("speed_factor", 1.0)),
                "text_split_method": "cut5",
                "batch_size": 1,
                "media_type": "wav",
                "streaming_mode": False,
            }
            req = urllib.request.Request(
                f"http://{host}:{port}/tts",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                resp.read()
        except Exception:
            pass

    def _start_voice_tts_silent(self, stop_cmd="", timeout_s=90.0):
        tdir = self._voice_trigger_dir()
        tcfg = self._load_tts_config()
        gsv_root = os.path.expandvars(str(tcfg.get("gsv_root", "")))
        host = str(tcfg.get("api_host", "127.0.0.1"))
        port = int(tcfg.get("api_port", 9880))

        if stop_cmd:
            _run_stop(stop_cmd, wait=True)
            time.sleep(0.3)

        gsv_py = os.path.join(gsv_root, "runtime", "python.exe")
        gsv_pyw = os.path.join(gsv_root, "runtime", "pythonw.exe")
        if not os.path.isfile(gsv_py):
            gsv_py = sys.executable
        api_py = os.path.join(gsv_root, "api_v2.py")
        auto_script = os.path.join(tdir, "lm_auto_tts.py")
        params_file = os.path.join(tdir, "tts_params.txt")
        api_log = os.path.join(tdir, "tts_api.log")
        daemon_log = os.path.join(tdir, "tts_daemon.log")

        if not gsv_root or not os.path.isfile(api_py):
            return False, f"找不到 GPT-SoVITS api_v2.py：\n{api_py}\n請重新執行 Setup.bat 定位 GPT-SoVITS 目錄。"
        if not os.path.isfile(auto_script):
            return False, f"找不到自動朗讀腳本：\n{auto_script}"

        os.makedirs(tdir, exist_ok=True)
        utf8_env = os.environ.copy()
        utf8_env["PYTHONUTF8"] = "1"
        utf8_env["PYTHONIOENCODING"] = "utf-8"
        utf8_env["PYTHONUNBUFFERED"] = "1"

        try:
            log_f = open(api_log, "w", encoding="utf-8", errors="replace")
        except Exception as e:
            return False, f"無法建立日誌檔 {api_log}：\n{e}"

        try:
            api_proc = subprocess.Popen(
                [gsv_py, "api_v2.py", "-a", host, "-p", str(port), "-c", "GPT_SoVITS/configs/tts_infer.yaml"],
                cwd=gsv_root,
                env=utf8_env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as e:
            log_f.close()
            return False, f"啟動 GPT-SoVITS 失敗：\n{e}"
        finally:
            try:
                log_f.close()
            except Exception:
                pass

        deadline = time.monotonic() + timeout_s
        docs_url = f"http://{host}:{port}/docs"
        ready = False
        while time.monotonic() < deadline:
            if api_proc.poll() is not None:
                tail = _read_log_tail(api_log)
                msg = f"GPT-SoVITS 進程異常結束（退出碼 {api_proc.returncode}）。"
                if tail:
                    msg += f"\n\n日誌尾端：\n{tail}"
                return False, msg
            try:
                with urllib.request.urlopen(docs_url, timeout=1.0) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                pass
            time.sleep(0.25)

        if not ready:
            tail = _read_log_tail(api_log)
            msg = f"GPT-SoVITS（{host}:{port}）啟動逾時（超過 {int(timeout_s)} 秒）。"
            if tail:
                msg += f"\n\n日誌尾端：\n{tail}"
            return False, msg

        py_daemon = gsv_pyw if os.path.isfile(gsv_pyw) else gsv_py
        try:
            dlog_f = open(daemon_log, "w", encoding="utf-8", errors="replace")
        except Exception:
            dlog_f = None
        try:
            daemon_proc = subprocess.Popen(
                [py_daemon, auto_script, params_file],
                cwd=tdir,
                env=utf8_env,
                stdout=dlog_f if dlog_f is not None else subprocess.DEVNULL,
                stderr=subprocess.STDOUT if dlog_f is not None else subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as e:
            if dlog_f is not None:
                dlog_f.close()
            return False, f"API 已啟動，但啟動 lm_auto_tts.py 失敗：\n{e}"
        finally:
            if dlog_f is not None:
                try:
                    dlog_f.close()
                except Exception:
                    pass

        time.sleep(0.6)
        if daemon_proc.poll() is not None:
            tail = _read_log_tail(daemon_log)
            msg = f"自動朗讀模組 lm_auto_tts.py 異常閃退（退出碼 {daemon_proc.returncode}）。"
            if tail:
                msg += f"\n\n日誌尾端：\n{tail}"
            return False, msg

        self._warmup_tts_api()
        return True, "ok"

    def _toggle_voice_silent(self, item):
        if self._voice_resetting or self._voice_starting:
            return
        if item["active"]:
            item["widget"].configure(text="… 關閉中", fg=self.AMBER)
            if item.get("stop_cmd"):
                threading.Thread(target=_run_stop, args=(item["stop_cmd"],), daemon=True).start()
            self.root.after(1200, self.refresh_now)
        else:
            self._voice_starting = True
            item["widget"].configure(text="… 啟動中", fg=self.AMBER)

            def _do():
                ok, err = self._start_voice_tts_silent(stop_cmd=item.get("stop_cmd", ""))
                self._voice_starting = False
                if not self._alive:
                    return
                if ok:
                    self.root.after(0, self.refresh_now)
                else:
                    def _err():
                        self.refresh_now()
                        messagebox.showerror("TTS 語音啟動失敗", err, parent=self.root)
                    self.root.after(0, _err)

            threading.Thread(target=_do, daemon=True).start()

    def toggle_fold(self):
        self.collapsed = not self.collapsed
        if self.collapsed:
            self.body.pack_forget()
            self.fold_btn.configure(text="▸")
        else:
            self.body.pack(side="left", after=self.grip)
            self.fold_btn.configure(text="▾")

    def _voice_trigger_dir(self):
        if self._voice_btn_idx is not None:
            launch = os.path.expandvars(str(self._btn_items[self._voice_btn_idx].get("launch", "")))
            if launch and os.path.isfile(launch):
                return os.path.dirname(launch)
        return os.path.join(APP_DIR, "auto-tts")

    def _tts_config_path(self):
        tdir = self._voice_trigger_dir()
        p = os.path.join(tdir, "tts_config.json")
        return p if os.path.isfile(p) else os.path.join(tdir, "tts_config.example.json")

    def _load_tts_config(self):
        p = self._tts_config_path()
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_tts_ref_preset(self, label, ref_cfg):
        tdir = self._voice_trigger_dir()
        dst = os.path.join(tdir, "tts_config.json")
        data = self._load_tts_config()
        presets = data.get("ref_presets")
        if not isinstance(presets, dict):
            presets = {}
        presets[label] = ref_cfg
        data["ref_presets"] = presets
        os.makedirs(tdir, exist_ok=True)
        tmp = dst + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        for _ in range(3):
            try:
                os.replace(tmp, dst)
                break
            except PermissionError:
                time.sleep(0.02)

    def _load_tts_ref_options(self):
        data = self._load_tts_config()
        raw = data.get("ref_presets") or {}
        opts = []
        seen = set()
        for lbl, pcfg in raw.items():
            if isinstance(pcfg, dict):
                k = str(pcfg.get("key", lbl))
                if k not in seen:
                    opts.append((k, str(lbl)))
                    seen.add(k)
        if not opts:
            opts.append(("default", "Default"))
        return opts

    def _load_tts_params(self):
        tdir = self._voice_trigger_dir()
        pfile = os.path.join(tdir, "tts_params.txt")
        opts = self._load_tts_ref_options()
        cfg = {
            "gpt_model": "",
            "sovits_model": "",
            "text_lang": "zh",
            "prompt_lang": "ja",
            "top_k": 12,
            "top_p": 0.85,
            "temperature": 0.65,
            "repetition_penalty": 1.45,
            "speed_factor": 1.0,
            "streaming_mode": 2,
            "min_chunk_length": 16,
            "ref_preset": opts[0][0],
        }
        if os.path.isfile(pfile):
            try:
                with open(pfile, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if k in ("top_k", "streaming_mode", "min_chunk_length"):
                            cfg[k] = int(round(float(v)))
                        elif k in ("top_p", "temperature", "repetition_penalty", "speed_factor"):
                            cfg[k] = round(float(v), 2)
                        elif k in cfg:
                            cfg[k] = v
            except Exception:
                pass
        return cfg

    def _save_tts_params(self, cfg):
        tdir = self._voice_trigger_dir()
        pfile = os.path.join(tdir, "tts_params.txt")
        os.makedirs(tdir, exist_ok=True)
        keys = (
            "gpt_model", "sovits_model", "text_lang", "prompt_lang",
            "top_k", "top_p", "temperature", "repetition_penalty",
            "speed_factor", "streaming_mode", "min_chunk_length", "ref_preset",
        )
        tmp = pfile + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for k in keys:
                f.write(f"{k}={cfg[k]}\n")
        for _ in range(3):
            try:
                os.replace(tmp, pfile)
                break
            except PermissionError:
                time.sleep(0.02)

    def _tts_gsv_root(self):
        return os.path.expandvars(str(self._load_tts_config().get("gsv_root", "")))

    def _scan_tts_models(self, exts):
        gsv_root = self._tts_gsv_root()
        found = []
        if not gsv_root or not os.path.isdir(gsv_root):
            return found
        for sub in os.listdir(gsv_root):
            if "weights" not in sub.lower():
                continue
            full = os.path.join(gsv_root, sub)
            if not os.path.isdir(full):
                continue
            for ext in exts:
                for fp in glob.glob(os.path.join(full, "**", "*" + ext), recursive=True):
                    found.append(os.path.relpath(fp, gsv_root).replace("\\", "/"))
        return sorted(set(found))

    def _apply_tts_models_api(self, gpt_rel, sovits_rel):
        tcfg = self._load_tts_config()
        gsv_root = os.path.expandvars(str(tcfg.get("gsv_root", "")))
        host = str(tcfg.get("api_host", "127.0.0.1"))
        port = int(tcfg.get("api_port", 9880))
        g_full = gpt_rel if os.path.isabs(gpt_rel) else os.path.join(gsv_root, gpt_rel)
        s_full = sovits_rel if os.path.isabs(sovits_rel) else os.path.join(gsv_root, sovits_rel)
        if not gpt_rel or not sovits_rel or not os.path.isfile(g_full) or not os.path.isfile(s_full):
            return False, "找不到選取的權重檔"
        try:
            urllib.request.urlopen(
                f"http://{host}:{port}/set_gpt_weights?weights_path={urllib.parse.quote(g_full.replace(chr(92), '/'))}",
                timeout=60,
            ).read()
            urllib.request.urlopen(
                f"http://{host}:{port}/set_sovits_weights?weights_path={urllib.parse.quote(s_full.replace(chr(92), '/'))}",
                timeout=60,
            ).read()
            return True, os.path.basename(g_full)
        except Exception as e:
            return False, str(e)[:40]

    def _voice_is_active(self):
        return self._voice_btn_idx is not None and bool(self._btn_items[self._voice_btn_idx]["active"])

    def _quick_set_tts(self, key, val, toast_msg):
        cfg = self._load_tts_params()
        cfg[key] = val
        try:
            self._save_tts_params(cfg)
            self._show_toast(toast_msg, accent=self.CYAN, duration_ms=2200)
        except Exception as e:
            self._show_toast(f"寫入失敗：{str(e)[:28]}", accent=self.RED, duration_ms=2600)

    def _apply_current_tts_models(self, gpt_rel=None, sovits_rel=None):
        cfg = self._load_tts_params()
        g = gpt_rel if gpt_rel is not None else cfg["gpt_model"]
        s = sovits_rel if sovits_rel is not None else cfg["sovits_model"]
        cfg["gpt_model"] = g
        cfg["sovits_model"] = s
        try:
            self._save_tts_params(cfg)
        except Exception:
            pass
        if not self._voice_is_active():
            self._show_toast("已儲存權重設定（語音未啟動，開啟後自動套用）", accent=self.AMBER, duration_ms=2600)
            return
        self._show_toast("正在套用 TTS 模型權重…", accent=self.AMBER, duration_ms=2400)

        def task():
            ok, info = self._apply_tts_models_api(g, s)
            if self._alive:
                if ok:
                    self.root.after(0, lambda: self._show_toast(f"TTS 模型已套用：{info}", accent=self.GREEN, duration_ms=2600))
                else:
                    self.root.after(0, lambda: self._show_toast(f"套用失敗：{info}", accent=self.RED, duration_ms=3200))

        threading.Thread(target=task, daemon=True).start()

    def _open_tts_menu(self, _event=None):
        cfg = self._load_tts_params()
        rec_root = os.path.join(self._voice_trigger_dir(), "voice_history")
        menu_kw = dict(
            tearoff=0,
            bg=self.BG,
            fg=self.FG,
            activebackground=self.BTN_HOVER,
            activeforeground=self.CYAN,
            bd=1,
            relief="solid",
            font=("Segoe UI", 9),
        )
        menu = tk.Menu(self.root, **menu_kw)
        panel_open = self._tts_panel is not None and self._tts_panel.winfo_exists()
        menu.add_command(
            label="收起 TTS 控制面板" if panel_open else "展開 TTS 控制面板…",
            command=self._toggle_tts_panel,
        )
        menu.add_command(
            label="一鍵自動優化目前模型…",
            command=lambda: self._open_auto_opt_dialog(self._load_tts_params()),
        )
        menu.add_command(
            label="存檔 / 讀檔 (S/L)…",
            command=lambda: self._open_save_load_dialog(self._load_tts_params()),
        )
        menu.add_command(
            label="一鍵訓練新角色 (V1 雛形)…",
            command=self._launch_auto_trainer,
        )
        menu.add_separator()

        opt = self._get_tts_opt()
        if opt is not None:
            prof_menu = tk.Menu(menu, **menu_kw)
            profiles = opt.load_profiles(cfg, base_dir=self._voice_trigger_dir())
            for pname, pcfg in profiles.items():
                mark = "✓ " if pname == self._active_profile else "   "
                prof_menu.add_command(
                    label=mark + pname,
                    command=lambda n=pname, pc=pcfg: self._apply_character_profile(n, pc),
                )
            menu.add_cascade(label="切換角色模型（多模型）", menu=prof_menu)

        ref_menu = tk.Menu(menu, **menu_kw)
        cur_ref = cfg.get("ref_preset", "")
        for rkey, rlbl in self._load_tts_ref_options():
            mark = "✓ " if rkey == cur_ref else "   "
            ref_menu.add_command(
                label=mark + rlbl,
                command=lambda k=rkey, l=rlbl: self._quick_set_tts("ref_preset", k, f"已切換語氣：{l}"),
            )
        menu.add_cascade(label="參考語氣（聲音表情）", menu=ref_menu)

        mode_menu = tk.Menu(menu, **menu_kw)
        cur_mode = int(cfg.get("streaming_mode", 2))
        for mval, mlbl in TTS_STREAM_OPTIONS:
            mark = "✓ " if mval == cur_mode else "   "
            mode_menu.add_command(
                label=mark + mlbl,
                command=lambda m=mval, l=mlbl: self._quick_set_tts("streaming_mode", m, f"已切換模式：{l}"),
            )
        menu.add_cascade(label="輸出模式（串流）", menu=mode_menu)

        lang_menu = tk.Menu(menu, **menu_kw)
        cur_lang = cfg.get("text_lang", "zh")
        for lval, llbl in TTS_LANG_OPTIONS:
            mark = "✓ " if lval == cur_lang else "   "
            lang_menu.add_command(
                label=mark + llbl,
                command=lambda lv=lval, ll=llbl: self._quick_set_tts("text_lang", lv, f"已切換語言：{ll}"),
            )
        menu.add_cascade(label="朗讀語言", menu=lang_menu)

        menu.add_separator()
        menu.add_command(label="立即套用目前模型權重", command=self._apply_current_tts_models)
        menu.add_command(label="匯入權重 (.ckpt / .pth)…", command=self._open_import_weights_dialog)
        menu.add_command(label="匯入參考語氣 (.wav)…", command=self._open_import_ref_dialog)
        menu.add_command(
            label="開啟語音紀錄資料夾",
            command=lambda: (os.makedirs(rec_root, exist_ok=True), os.startfile(rec_root)),
        )
        api_log_path = os.path.join(self._voice_trigger_dir(), "tts_api.log")
        menu.add_command(
            label="開啟語音日誌 (tts_api.log)",
            command=lambda: os.startfile(api_log_path) if os.path.isfile(api_log_path) else self._show_toast("尚未產生 tts_api.log", accent=self.MUTED),
        )
        try:
            x = self.tts_menu_btn.winfo_rootx()
            y = self.tts_menu_btn.winfo_rooty() + self.tts_menu_btn.winfo_height() + 2
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _open_import_weights_dialog(self, on_done=None):
        tcfg = self._load_tts_config()
        gsv_root = os.path.expandvars(str(tcfg.get("gsv_root", "")))
        gpt_sub = str(tcfg.get("gpt_weight_subdir", "GPT_weights_v2ProPlus"))
        sov_sub = str(tcfg.get("sovits_weight_subdir", "SoVITS_weights_v2ProPlus"))
        parent = self._tts_panel if (self._tts_panel is not None and self._tts_panel.winfo_exists()) else self.root
        if not gsv_root or not os.path.isdir(gsv_root):
            messagebox.showerror("找不到 GPT-SoVITS 目錄", "請先在 auto-tts/tts_config.json 設定正確的 gsv_root 路徑。", parent=parent)
            return

        dlg = tk.Toplevel(parent)
        dlg.title("匯入權重（GPT / SoVITS）")
        dlg.geometry("500x215")
        dlg.resizable(False, False)
        dlg.configure(bg=self.BG)
        dlg.attributes("-topmost", True)
        dlg.transient(parent)
        dlg.grab_set()

        gpt_src = tk.StringVar(value="")
        sov_src = tk.StringVar(value="")

        def pick_gpt():
            p = filedialog.askopenfilename(
                parent=dlg,
                title="選擇 GPT 權重檔 (.ckpt)",
                filetypes=[("GPT 權重 (*.ckpt)", "*.ckpt"), ("所有檔案", "*.*")],
            )
            if p:
                gpt_src.set(p)

        def pick_sov():
            p = filedialog.askopenfilename(
                parent=dlg,
                title="選擇 SoVITS 權重檔 (.pth)",
                filetypes=[("SoVITS 權重 (*.pth)", "*.pth"), ("所有檔案", "*.*")],
            )
            if p:
                sov_src.set(p)

        def do_import():
            gp = gpt_src.get().strip()
            sp = sov_src.get().strip()
            if not gp and not sp:
                messagebox.showinfo("提示", "請至少選擇一個 .ckpt 或 .pth 檔案。", parent=dlg)
                return
            sel_g = None
            sel_s = None
            imported = []
            try:
                if gp:
                    if not gp.lower().endswith(".ckpt") or not os.path.isfile(gp):
                        messagebox.showerror("格式錯誤", "GPT 權重必須是有效的 .ckpt 檔案。", parent=dlg)
                        return
                    dst_dir = os.path.join(gsv_root, gpt_sub)
                    os.makedirs(dst_dir, exist_ok=True)
                    dst = os.path.join(dst_dir, os.path.basename(gp))
                    if os.path.abspath(gp) != os.path.abspath(dst):
                        shutil.copy2(gp, dst)
                    sel_g = os.path.relpath(dst, gsv_root).replace("\\", "/")
                    imported.append(f"GPT: {os.path.basename(dst)}")
                if sp:
                    if not sp.lower().endswith(".pth") or not os.path.isfile(sp):
                        messagebox.showerror("格式錯誤", "SoVITS 權重必須是有效的 .pth 檔案。", parent=dlg)
                        return
                    dst_dir = os.path.join(gsv_root, sov_sub)
                    os.makedirs(dst_dir, exist_ok=True)
                    dst = os.path.join(dst_dir, os.path.basename(sp))
                    if os.path.abspath(sp) != os.path.abspath(dst):
                        shutil.copy2(sp, dst)
                    sel_s = os.path.relpath(dst, gsv_root).replace("\\", "/")
                    imported.append(f"SoVITS: {os.path.basename(dst)}")
                cfg = self._load_tts_params()
                if sel_g:
                    cfg["gpt_model"] = sel_g
                if sel_s:
                    cfg["sovits_model"] = sel_s
                self._save_tts_params(cfg)
                if callable(on_done):
                    on_done(sel_g, sel_s)
                self._show_toast("已匯入 " + " / ".join(imported) + "（按套用模型生效）", accent=self.GREEN, duration_ms=3000)
                dlg.destroy()
            except Exception as e:
                messagebox.showerror("匯入失敗", str(e), parent=dlg)

        pad = tk.Frame(dlg, bg=self.BG, padx=12, pady=10)
        pad.pack(fill="both", expand=True)
        tk.Label(pad, text="GPT 權重檔 (.ckpt)", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        r1 = tk.Frame(pad, bg=self.BG)
        r1.pack(fill="x", pady=(2, 8))
        tk.Entry(r1, textvariable=gpt_src, state="readonly", readonlybackground=self.BTN_BG, fg=self.FG, bd=1, relief="solid").pack(side="left", fill="x", expand=True, ipady=2)
        self._make_btn(r1, "選擇 .ckpt…", pick_gpt, padx=8).pack(side="left", padx=(6, 0))

        tk.Label(pad, text="SoVITS 權重檔 (.pth)", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        r2 = tk.Frame(pad, bg=self.BG)
        r2.pack(fill="x", pady=(2, 12))
        tk.Entry(r2, textvariable=sov_src, state="readonly", readonlybackground=self.BTN_BG, fg=self.FG, bd=1, relief="solid").pack(side="left", fill="x", expand=True, ipady=2)
        self._make_btn(r2, "選擇 .pth…", pick_sov, padx=8).pack(side="left", padx=(6, 0))

        r3 = tk.Frame(pad, bg=self.BG)
        r3.pack(fill="x", pady=(6, 0))
        b_ok = self._make_btn(r3, "匯入並選取", do_import, padx=10)
        b_ok.configure(fg=self.GREEN)
        b_ok.pack(side="left")
        self._make_btn(r3, "開啟權重目錄", lambda: os.startfile(gsv_root), padx=8).pack(side="left", padx=8)
        self._make_btn(r3, "取消", dlg.destroy, padx=8).pack(side="right")

    def _open_import_ref_dialog(self, on_done=None):
        gsv_root = self._tts_gsv_root()
        ref_dir = os.path.join(gsv_root, "Reference Audio") if gsv_root else os.path.join(self._voice_trigger_dir(), "refs")
        parent = self._tts_panel if (self._tts_panel is not None and self._tts_panel.winfo_exists()) else self.root

        dlg = tk.Toplevel(parent)
        dlg.title("匯入參考語氣 (.wav)")
        dlg.geometry("500x240")
        dlg.resizable(False, False)
        dlg.configure(bg=self.BG)
        dlg.attributes("-topmost", True)
        dlg.transient(parent)
        dlg.grab_set()

        wav_var = tk.StringVar(value="")
        name_var = tk.StringVar(value="")
        txt_var = tk.StringVar(value="")

        def pick_wav():
            p = filedialog.askopenfilename(
                parent=dlg,
                title="選擇 3-8 秒乾淨參考音訊 (.wav)",
                filetypes=[("WAV 音訊 (*.wav)", "*.wav"), ("所有檔案", "*.*")],
            )
            if p:
                wav_var.set(p)
                if not name_var.get().strip():
                    name_var.set(os.path.splitext(os.path.basename(p))[0][:22])

        def do_import_ref():
            src = wav_var.get().strip()
            lbl = name_var.get().strip()
            rtxt = txt_var.get().strip()
            if not src or not os.path.isfile(src):
                messagebox.showerror("錯誤", "請先選擇有效的 .wav 參考音訊檔。", parent=dlg)
                return
            if not lbl:
                lbl = os.path.splitext(os.path.basename(src))[0][:22]
            try:
                os.makedirs(ref_dir, exist_ok=True)
                dst = os.path.join(ref_dir, os.path.basename(src))
                if os.path.abspath(src) != os.path.abspath(dst):
                    shutil.copy2(src, dst)
                key = f"custom_{int(time.time())}"
                ref_cfg = {"key": key, "wav": dst, "text": rtxt, "aux": []}
                self._save_tts_ref_preset(lbl, ref_cfg)
                cfg = self._load_tts_params()
                cfg["ref_preset"] = key
                self._save_tts_params(cfg)
                if callable(on_done):
                    on_done(key, lbl)
                self._show_toast(f"已匯入並套用語氣：{lbl}", accent=self.CYAN, duration_ms=2800)
                dlg.destroy()
            except Exception as e:
                messagebox.showerror("匯入失敗", str(e), parent=dlg)

        pad = tk.Frame(dlg, bg=self.BG, padx=12, pady=10)
        pad.pack(fill="both", expand=True)
        tk.Label(pad, text="參考音訊檔 (.wav，建議 4-7 秒乾淨人聲)", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        r1 = tk.Frame(pad, bg=self.BG)
        r1.pack(fill="x", pady=(2, 8))
        tk.Entry(r1, textvariable=wav_var, state="readonly", readonlybackground=self.BTN_BG, fg=self.FG, bd=1, relief="solid").pack(side="left", fill="x", expand=True, ipady=2)
        self._make_btn(r1, "選擇 .wav…", pick_wav, padx=8).pack(side="left", padx=(6, 0))

        tk.Label(pad, text="語氣名稱（顯示在選單）", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        tk.Entry(pad, textvariable=name_var, bg=self.BTN_BG, fg=self.FG, insertbackground=self.FG, bd=1, relief="solid").pack(fill="x", pady=(2, 8), ipady=2)

        tk.Label(pad, text="參考音訊對應台詞（準確台詞可大幅減少誤讀）", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        tk.Entry(pad, textvariable=txt_var, bg=self.BTN_BG, fg=self.FG, insertbackground=self.FG, bd=1, relief="solid").pack(fill="x", pady=(2, 10), ipady=2)

        r_btn = tk.Frame(pad, bg=self.BG)
        r_btn.pack(fill="x")
        b_ok = self._make_btn(r_btn, "匯入並套用", do_import_ref, padx=10)
        b_ok.configure(fg=self.GREEN)
        b_ok.pack(side="left")
        self._make_btn(r_btn, "開啟參考目錄", lambda: (os.makedirs(ref_dir, exist_ok=True), os.startfile(ref_dir)), padx=8).pack(side="left", padx=8)
        self._make_btn(r_btn, "取消", dlg.destroy, padx=8).pack(side="right")

    def _launch_auto_trainer(self):
        tdir = self._voice_trigger_dir()
        script = os.path.join(tdir, "auto_trainer.py")
        if not os.path.isfile(script):
            messagebox.showerror("錯誤", f"找不到訓練工具：\n{script}", parent=self.root)
            return
        gsv_root = self._tts_gsv_root()
        pyw = os.path.join(gsv_root, "runtime", "pythonw.exe") if gsv_root else ""
        py = pyw if (pyw and os.path.isfile(pyw)) else sys.executable
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        subprocess.Popen([py, script], cwd=tdir, env=env, creationflags=CREATE_NO_WINDOW)

    def _apply_character_profile(self, name, pcfg, on_ui_sync=None):
        cfg = self._load_tts_params()
        for k in (
            "gpt_model", "sovits_model", "text_lang", "prompt_lang",
            "top_k", "top_p", "temperature", "repetition_penalty",
            "speed_factor", "streaming_mode", "min_chunk_length", "ref_preset",
        ):
            if k in pcfg:
                cfg[k] = pcfg[k]
        self._active_profile = name
        try:
            self._save_tts_params(cfg)
        except Exception:
            pass
        if callable(on_ui_sync):
            try:
                on_ui_sync(cfg)
            except Exception:
                pass
        self._apply_current_tts_models(cfg["gpt_model"], cfg["sovits_model"])
        self._show_toast(f"已切換角色：{name}", accent=self.CYAN, duration_ms=2400)

    def _apply_snapshot_cfg(self, snap_cfg, toast_label, on_loaded=None):
        cfg = self._load_tts_params()
        prev_g = cfg.get("gpt_model")
        prev_s = cfg.get("sovits_model")
        for k, v in (snap_cfg or {}).items():
            cfg[k] = v
        try:
            self._save_tts_params(cfg)
        except Exception:
            pass
        if callable(on_loaded):
            try:
                on_loaded(cfg)
            except Exception:
                pass
        if cfg.get("gpt_model") != prev_g or cfg.get("sovits_model") != prev_s:
            self._apply_current_tts_models(cfg["gpt_model"], cfg["sovits_model"])
        self._show_toast(toast_label, accent=self.GREEN, duration_ms=2600)

    def _open_save_load_dialog(self, cfg, on_loaded=None):
        opt = self._get_tts_opt()
        if opt is None:
            messagebox.showerror("錯誤", "找不到 tts_auto_optimizer.py 模組。", parent=self.root)
            return
        tdir = self._voice_trigger_dir()
        parent = self._tts_panel if (self._tts_panel is not None and self._tts_panel.winfo_exists()) else self.root
        dlg = tk.Toplevel(parent)
        dlg.title("語音參數 存檔 / 讀檔（S/L）")
        dlg.geometry("520x360")
        dlg.resizable(False, False)
        dlg.configure(bg=self.BG)
        dlg.attributes("-topmost", True)
        dlg.transient(parent)
        dlg.grab_set()

        pad = tk.Frame(dlg, bg=self.BG, padx=12, pady=10)
        pad.pack(fill="both", expand=True)

        tk.Label(pad, text="手動存檔（保存目前模型、語氣與全部微調參數）", bg=self.BG, fg=self.CYAN, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        save_row = tk.Frame(pad, bg=self.BG)
        save_row.pack(fill="x", pady=(4, 10))
        name_var = tk.StringVar(value="")
        tk.Entry(save_row, textvariable=name_var, bg=self.BTN_BG, fg=self.FG, insertbackground=self.FG, bd=1, relief="solid").pack(side="left", fill="x", expand=True, ipady=3)

        tk.Label(pad, text="存檔列表（點選任一筆後按「讀檔」，可隨時回到過去狀態）", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        lb = tk.Listbox(pad, bg=self.BTN_BG, fg=self.FG, selectbackground=self.BTN_HOVER, selectforeground=self.CYAN, font=("Consolas", 9), bd=1, relief="solid", activestyle="none", height=11)
        lb.pack(fill="both", expand=True, pady=(3, 8))

        slots_cache = []

        def _refresh_list():
            nonlocal slots_cache
            lb.delete(0, "end")
            data = opt.load_saves(base_dir=tdir)
            slots_cache = list(data.get("slots", []))
            if not slots_cache:
                lb.insert("end", "（目前尚無存檔，可先在上方建立一個存檔）")
                return
            for s in slots_cache:
                scfg = s.get("cfg", {})
                gname = os.path.basename(str(scfg.get("gpt_model", "")))[:18]
                lb.insert(
                    "end",
                    f"[{s.get('ts', '')}] {s.get('name', '未命名')} | t={scfg.get('temperature', '-')} r={scfg.get('repetition_penalty', '-')} s={scfg.get('speed_factor', '-')} | {gname}",
                )

        def _do_save():
            cur = self._load_tts_params()
            cur.update(cfg)
            nm = name_var.get().strip() or f"手動存檔 {time.strftime('%H:%M')}"
            opt.create_manual_save(nm, cur, base_dir=tdir)
            name_var.set("")
            _refresh_list()
            self._show_toast(f"已存檔：{nm}", accent=self.GREEN, duration_ms=2200)

        def _do_load():
            sel = lb.curselection()
            if not sel or not slots_cache or sel[0] >= len(slots_cache):
                self._show_toast("請先點選一筆存檔", accent=self.AMBER, duration_ms=2000)
                return
            slot = slots_cache[sel[0]]
            self._apply_snapshot_cfg(slot.get("cfg", {}), f"已讀檔：{slot.get('name', '')}", on_loaded=on_loaded)
            dlg.destroy()

        def _do_del():
            sel = lb.curselection()
            if not sel or not slots_cache or sel[0] >= len(slots_cache):
                return
            opt.delete_save_slot(slots_cache[sel[0]].get("id"), base_dir=tdir)
            _refresh_list()

        b_save = self._make_btn(save_row, "建立存檔", _do_save, padx=10)
        b_save.configure(fg=self.GREEN)
        b_save.pack(side="left", padx=(6, 0))

        btn_row = tk.Frame(pad, bg=self.BG)
        btn_row.pack(fill="x")
        b_load = self._make_btn(btn_row, "讀取選中存檔", _do_load, padx=10)
        b_load.configure(fg=self.CYAN)
        b_load.pack(side="left", padx=(0, 6))
        self._make_btn(btn_row, "刪除存檔", _do_del, padx=8).pack(side="left")
        self._make_btn(btn_row, "關閉", dlg.destroy, padx=10).pack(side="right")

        lb.bind("<Double-Button-1>", lambda _e: _do_load())
        _refresh_list()

    def _open_auto_opt_dialog(self, cfg, on_applied=None):
        opt = self._get_tts_opt()
        if opt is None:
            messagebox.showerror("錯誤", "找不到 tts_auto_optimizer.py 模組。", parent=self.root)
            return
        tdir = self._voice_trigger_dir()
        tcfg = self._load_tts_config()
        port = int(tcfg.get("api_port", 9880))
        if not self._voice_is_active() and not _port_open(port):
            self._show_toast("請先點快速條『語音』啟動 TTS 服務再自動優化", accent=self.AMBER, duration_ms=3200)
            return
        if self._opt_win is not None and self._opt_win.winfo_exists():
            try:
                self._opt_win.lift()
                return
            except Exception:
                pass

        parent = self._tts_panel if (self._tts_panel is not None and self._tts_panel.winfo_exists()) else self.root
        dlg = tk.Toplevel(parent)
        dlg.title("一鍵自動優化（V1）")
        dlg.geometry("500x360")
        dlg.resizable(False, False)
        dlg.configure(bg=self.BG)
        dlg.attributes("-topmost", True)
        dlg.transient(parent)
        self._opt_win = dlg
        self._opt_cancel = threading.Event()
        self._opt_running = True

        pad = tk.Frame(dlg, bg=self.BG, padx=12, pady=10)
        pad.pack(fill="both", expand=True)

        tk.Label(pad, text="自動評測 5 組參數（解決錯字 / 爆音 / 拖音 / 悶聲）", bg=self.BG, fg=self.CYAN, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        status_var = tk.StringVar(value="準備開始…")
        tk.Label(pad, textvariable=status_var, bg=self.BG, fg=self.FG, font=("Segoe UI", 9)).pack(anchor="w", pady=(6, 4))

        style = ttk.Style(dlg)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("QB.Horizontal.TProgressbar", troughcolor=self.BTN_BG, background=self.CYAN, bordercolor=self.BORDER, lightcolor=self.CYAN, darkcolor=self.CYAN)
        pbar = ttk.Progressbar(pad, orient="horizontal", length=470, mode="determinate", maximum=100, style="QB.Horizontal.TProgressbar")
        pbar.pack(fill="x", pady=(0, 8))

        log_box = tk.Text(pad, height=12, bg=self.BTN_BG, fg=self.FG, font=("Consolas", 9), bd=1, relief="solid", state="disabled", wrap="word")
        log_box.pack(fill="both", expand=True)

        btn_row = tk.Frame(pad, bg=self.BG)
        btn_row.pack(fill="x", pady=(8, 0))

        pre_opt_snap = opt.save_auto_backup(dict(cfg), reason="自動優化前", base_dir=tdir)

        def _append_log(line):
            if not dlg.winfo_exists():
                return
            log_box.configure(state="normal")
            log_box.insert("end", line + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")

        def _do_rollback():
            if not pre_opt_snap or not pre_opt_snap.get("cfg"):
                return
            self._apply_snapshot_cfg(pre_opt_snap["cfg"], "已讀檔還原到優化前狀態", on_loaded=on_applied)
            _append_log("[還原] 已讀檔還原為優化前參數。")

        rollback_btn = self._make_btn(btn_row, "不滿意：讀檔還原", _do_rollback, padx=10)
        rollback_btn.configure(fg=self.AMBER)

        def _on_cancel():
            if self._opt_cancel is not None:
                self._opt_cancel.set()
            if not self._opt_running:
                try:
                    dlg.destroy()
                except Exception:
                    pass
            else:
                status_var.set("正在取消…")

        close_btn = self._make_btn(btn_row, "取消", _on_cancel, padx=10)
        close_btn.pack(side="right")
        dlg.protocol("WM_DELETE_WINDOW", _on_cancel)

        def _progress(pct, msg):
            if not dlg.winfo_exists():
                return
            self.root.after(0, lambda: dlg.winfo_exists() and (pbar.configure(value=pct), status_var.set(f"[{pct}%] {msg}")))

        def _worker():
            res = opt.run_auto_optimize(dict(cfg), progress_cb=_progress, cancel_event=self._opt_cancel, base_dir=tdir)
            self._opt_running = False

            def _finish():
                if not dlg.winfo_exists():
                    return
                close_btn.configure(text="關閉")
                if not res.get("ok"):
                    status_var.set("優化未完成：" + res.get("error", "未知錯誤"))
                    _append_log("[失敗] " + res.get("error", "未知錯誤"))
                    return
                best_cfg = res["best_cfg"]
                self._save_tts_params(best_cfg)
                if self._active_profile:
                    profs = opt.load_profiles(best_cfg, base_dir=tdir)
                    if self._active_profile in profs:
                        profs[self._active_profile].update(best_cfg)
                        profs[self._active_profile]["last_opt_score"] = res["best_score"]
                        profs[self._active_profile]["last_opt_summary"] = f"{res['best_label']} ({res['best_score']}分)"
                        opt.save_profiles(profs, base_dir=tdir)
                if callable(on_applied):
                    try:
                        on_applied(best_cfg)
                    except Exception:
                        pass
                rollback_btn.pack(side="left")

                ra = res.get("ref_audit", {})
                m = res.get("metrics", {})
                _append_log(f"=== 參考音體檢：{ra.get('score', 0)} 分 ===")
                _append_log("  " + "；".join(ra.get("issues", [])))
                _append_log("")
                _append_log(f"=== 最佳方案：{res['best_label']}（總分 {res['best_score']} / 100）===")
                _append_log(f"  錯字率 CER={m.get('cer_pct')}% | 爆音={m.get('clips')} | 語速={m.get('s_per_char')}s/字 | 清晰度={m.get('clarity_pct')}%")
                _append_log(f"  已套用：top_k={best_cfg['top_k']}, top_p={best_cfg['top_p']}, temp={best_cfg['temperature']}, rep={best_cfg['repetition_penalty']}, speed={best_cfg['speed_factor']}")
                _append_log("")
                _append_log("=== 候選排行 ===")
                for r in res.get("all_results", []):
                    rm = r["metrics"]
                    _append_log(f"  {r['score']:5.1f}分 | {r['label']:<6} | CER={rm['cer_pct']}% clips={rm['clips']} spc={rm['s_per_char']}")
                if res.get("notes"):
                    _append_log("")
                    _append_log("備註：" + " / ".join(res["notes"]))
                self._show_toast(f"自動優化完成：{res['best_label']}（{res['best_score']}分）", accent=self.GREEN if res["best_score"] >= 75 else self.AMBER, duration_ms=3600)

            self.root.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _close_tts_panel(self):
        if self._tts_save_after is not None:
            try:
                self.root.after_cancel(self._tts_save_after)
            except Exception:
                pass
            self._tts_save_after = None
        if self._tts_panel is not None:
            try:
                self._tts_panel.destroy()
            except Exception:
                pass
            self._tts_panel = None

    def _toggle_tts_panel(self):
        if self._tts_panel is not None and self._tts_panel.winfo_exists():
            self._close_tts_panel()
            return

        cfg = self._load_tts_params()
        ref_opts = self._load_tts_ref_options()
        ref_key2lbl = {k: l for k, l in ref_opts}
        ref_lbl2key = {l: k for k, l in ref_opts}
        stream_val2lbl = {v: l for v, l in TTS_STREAM_OPTIONS}
        stream_lbl2val = {l: v for v, l in TTS_STREAM_OPTIONS}
        lang_val2lbl = {v: l for v, l in TTS_LANG_OPTIONS}
        lang_lbl2val = {l: v for v, l in TTS_LANG_OPTIONS}
        gpt_list = self._scan_tts_models([".ckpt"])
        sovits_list = self._scan_tts_models([".pth"])
        rec_root = os.path.join(self._voice_trigger_dir(), "voice_history")

        pw = tk.Toplevel(self.root)
        pw.overrideredirect(True)
        pw.attributes("-topmost", True)
        pw.configure(bg=self.BORDER)
        self._tts_panel = pw

        style = ttk.Style(pw)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "QB.TCombobox",
            fieldbackground=self.BTN_BG,
            background=self.BTN_BG,
            foreground=self.FG,
            selectbackground=self.BTN_BG,
            selectforeground=self.FG,
            arrowcolor=self.FG,
            bordercolor=self.BORDER,
            darkcolor=self.BORDER,
            lightcolor=self.BORDER,
        )
        style.map(
            "QB.TCombobox",
            fieldbackground=[("readonly", self.BTN_BG), ("active", self.BTN_HOVER), ("disabled", self.BG)],
            foreground=[("readonly", self.FG), ("active", self.CYAN), ("disabled", self.MUTED)],
            selectbackground=[("readonly", self.BTN_BG), ("focus", self.BTN_BG)],
            selectforeground=[("readonly", self.FG), ("focus", self.FG)],
            background=[("readonly", self.BTN_BG), ("active", self.BTN_HOVER)],
        )
        pw.option_add("*TCombobox*Listbox.background", self.BTN_BG)
        pw.option_add("*TCombobox*Listbox.foreground", self.FG)
        pw.option_add("*TCombobox*Listbox.selectBackground", self.BTN_HOVER)
        pw.option_add("*TCombobox*Listbox.selectForeground", self.CYAN)

        box = tk.Frame(pw, bg=self.BG, padx=10, pady=8)
        box.pack(padx=1, pady=1, fill="both", expand=True)

        hdr = tk.Frame(box, bg=self.BG)
        hdr.pack(fill="x", pady=(0, 6))
        tk.Label(hdr, text="TTS 控制面板（多模型 / 自動優化 / 手動微調）", bg=self.BG, fg=self.CYAN, font=("Segoe UI", 10, "bold")).pack(side="left")
        self._make_btn(hdr, "收起 ×", self._close_tts_panel, padx=6).pack(side="right")

        def _schedule_save():
            if self._tts_save_after is not None:
                try:
                    self.root.after_cancel(self._tts_save_after)
                except Exception:
                    pass
            self._tts_save_after = self.root.after(120, lambda: self._save_tts_params(cfg))

        opt = self._get_tts_opt()
        tdir = self._voice_trigger_dir()
        profiles_map = opt.load_profiles(cfg, base_dir=tdir) if opt is not None else {}
        prof_names = list(profiles_map.keys())
        cur_prof = self._active_profile if self._active_profile in prof_names else (prof_names[0] if prof_names else "")
        self._active_profile = cur_prof
        prof_var = tk.StringVar(value=cur_prof)

        if opt is not None:
            tk.Label(box, text="角色設定檔（一鍵切換其他 GPT-SoVITS 模型）", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
            row_prof = tk.Frame(box, bg=self.BG)
            row_prof.pack(fill="x", pady=(1, 6))
            cb_prof = ttk.Combobox(row_prof, textvariable=prof_var, values=prof_names, state="readonly", width=34, style="QB.TCombobox")
            cb_prof.pack(side="left", fill="x", expand=True)

            def _save_cur_as_profile():
                name = simpledialog.askstring("存成角色設定檔", "輸入角色名稱（例如：角色A / 角色B）：", initialvalue=prof_var.get(), parent=pw)
                if not name or not name.strip():
                    return
                name = name.strip()
                profs = opt.load_profiles(cfg, base_dir=tdir)
                snap = dict(cfg)
                snap["gpt_model"] = gpt_var.get()
                snap["sovits_model"] = sov_var.get()
                profs[name] = snap
                opt.save_profiles(profs, base_dir=tdir)
                self._active_profile = name
                names = list(profs.keys())
                cb_prof.configure(values=names)
                prof_var.set(name)
                self._show_toast(f"已儲存角色：{name}", accent=self.GREEN, duration_ms=2200)

            def _del_cur_profile():
                name = prof_var.get().strip()
                profs = opt.load_profiles(cfg, base_dir=tdir)
                if len(profs) <= 1:
                    self._show_toast("至少保留一個角色設定檔", accent=self.AMBER, duration_ms=2000)
                    return
                if name in profs and messagebox.askyesno("刪除角色", f"確定刪除角色設定檔「{name}」？（不會刪除權重檔）", parent=pw):
                    del profs[name]
                    opt.save_profiles(profs, base_dir=tdir)
                    names = list(profs.keys())
                    cb_prof.configure(values=names)
                    prof_var.set(names[0])
                    self._active_profile = names[0]
                    self._show_toast(f"已刪除角色：{name}", accent=self.AMBER, duration_ms=2000)

            self._make_btn(row_prof, "存成角色", _save_cur_as_profile, padx=6).pack(side="left", padx=(4, 2))
            self._make_btn(row_prof, "刪", _del_cur_profile, padx=5).pack(side="left")

        tk.Label(box, text="GPT 權重 (.ckpt)", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        gpt_var = tk.StringVar(value=cfg["gpt_model"] if cfg["gpt_model"] in gpt_list else (gpt_list[0] if gpt_list else cfg["gpt_model"]))
        cb_gpt = ttk.Combobox(box, textvariable=gpt_var, values=gpt_list, state="readonly", width=52, style="QB.TCombobox")
        cb_gpt.pack(fill="x", pady=(1, 4))

        tk.Label(box, text="SoVITS 權重 (.pth)", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        sov_var = tk.StringVar(value=cfg["sovits_model"] if cfg["sovits_model"] in sovits_list else (sovits_list[0] if sovits_list else cfg["sovits_model"]))
        cb_sov = ttk.Combobox(box, textvariable=sov_var, values=sovits_list, state="readonly", width=52, style="QB.TCombobox")
        cb_sov.pack(fill="x", pady=(1, 6))

        tk.Label(box, text="參考語氣（聲音表情）", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        ref_var = tk.StringVar(value=ref_key2lbl.get(cfg.get("ref_preset"), ref_opts[0][1] if ref_opts else ""))
        cb_ref = ttk.Combobox(box, textvariable=ref_var, values=[l for _, l in ref_opts], state="readonly", width=52, style="QB.TCombobox")
        cb_ref.pack(fill="x", pady=(1, 5))

        def _on_ref_sel(_e=None):
            cfg["ref_preset"] = ref_lbl2key.get(ref_var.get(), cfg["ref_preset"])
            self._save_tts_params(cfg)
            self._show_toast(f"已切換語氣：{ref_var.get()[:18]}", accent=self.CYAN, duration_ms=1800)

        cb_ref.bind("<<ComboboxSelected>>", _on_ref_sel)

        row_ml = tk.Frame(box, bg=self.BG)
        row_ml.pack(fill="x", pady=(0, 6))
        c1 = tk.Frame(row_ml, bg=self.BG)
        c1.pack(side="left", fill="x", expand=True, padx=(0, 6))
        tk.Label(c1, text="輸出模式", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        str_var = tk.StringVar(value=stream_val2lbl.get(int(cfg.get("streaming_mode", 2)), TTS_STREAM_OPTIONS[0][1]))
        cb_str = ttk.Combobox(c1, textvariable=str_var, values=[l for _, l in TTS_STREAM_OPTIONS], state="readonly", width=22, style="QB.TCombobox")
        cb_str.pack(fill="x", pady=1)

        def _on_str_sel(_e=None):
            cfg["streaming_mode"] = stream_lbl2val.get(str_var.get(), 2)
            self._save_tts_params(cfg)

        cb_str.bind("<<ComboboxSelected>>", _on_str_sel)

        c2 = tk.Frame(row_ml, bg=self.BG)
        c2.pack(side="left", fill="x", expand=True, padx=(0, 6))
        tk.Label(c2, text="朗讀語言", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        lng_var = tk.StringVar(value=lang_val2lbl.get(cfg.get("text_lang", "zh"), TTS_LANG_OPTIONS[0][1]))
        cb_lng = ttk.Combobox(c2, textvariable=lng_var, values=[l for _, l in TTS_LANG_OPTIONS], state="readonly", width=13, style="QB.TCombobox")
        cb_lng.pack(fill="x", pady=1)

        def _on_lng_sel(_e=None):
            cfg["text_lang"] = lang_lbl2val.get(lng_var.get(), "zh")
            self._save_tts_params(cfg)

        cb_lng.bind("<<ComboboxSelected>>", _on_lng_sel)

        c3 = tk.Frame(row_ml, bg=self.BG)
        c3.pack(side="left", fill="x", expand=True)
        tk.Label(c3, text="參考語種", bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        plng_var = tk.StringVar(value=lang_val2lbl.get(cfg.get("prompt_lang", "ja"), TTS_LANG_OPTIONS[1][1]))
        cb_plng = ttk.Combobox(c3, textvariable=plng_var, values=[l for _, l in TTS_LANG_OPTIONS], state="readonly", width=13, style="QB.TCombobox")
        cb_plng.pack(fill="x", pady=1)

        def _on_plng_sel(_e=None):
            cfg["prompt_lang"] = lang_lbl2val.get(plng_var.get(), "ja")
            self._save_tts_params(cfg)

        cb_plng.bind("<<ComboboxSelected>>", _on_plng_sel)

        slider_widgets = {}

        def _add_slider(title, key, lo, hi, step, is_int=False):
            fr = tk.Frame(box, bg=self.BG)
            fr.pack(fill="x", pady=2)
            val_lbl = tk.Label(
                fr,
                text=f"{int(cfg[key])}" if is_int else f"{float(cfg[key]):.2f}",
                bg=self.BG,
                fg=self.CYAN,
                font=("Consolas", 9, "bold"),
                width=5,
                anchor="e",
            )
            tk.Label(fr, text=title, bg=self.BG, fg=self.FG, font=("Consolas", 9), width=19, anchor="w").pack(side="left")

            def _on_move(v):
                nv = int(round(float(v))) if is_int else round(float(v), 2)
                cfg[key] = nv
                val_lbl.configure(text=f"{nv}" if is_int else f"{nv:.2f}")
                _schedule_save()

            sc = tk.Scale(
                fr,
                from_=lo,
                to=hi,
                resolution=step,
                orient="horizontal",
                showvalue=False,
                length=190,
                bg=self.BG,
                fg=self.FG,
                troughcolor=self.BTN_BG,
                activebackground=self.CYAN,
                highlightthickness=0,
                bd=0,
                command=_on_move,
            )
            sc.set(cfg[key])
            sc.pack(side="left", fill="x", expand=True, padx=4)
            val_lbl.pack(side="right")
            slider_widgets[key] = (sc, val_lbl, is_int)

        _add_slider("top_k", "top_k", 1, 50, 1, is_int=True)
        _add_slider("top_p", "top_p", 0.1, 1.0, 0.01)
        _add_slider("temperature", "temperature", 0.1, 1.5, 0.01)
        _add_slider("repetition_penalty", "repetition_penalty", 1.0, 2.0, 0.01)
        _add_slider("speed_factor", "speed_factor", 0.6, 1.5, 0.01)

        def _sync_panel_from_cfg(new_cfg):
            nonlocal ref_opts, ref_key2lbl, ref_lbl2key
            cfg.update(new_cfg)
            if new_cfg.get("gpt_model"):
                if new_cfg["gpt_model"] not in cb_gpt["values"]:
                    cb_gpt.configure(values=self._scan_tts_models([".ckpt"]))
                gpt_var.set(new_cfg["gpt_model"])
            if new_cfg.get("sovits_model"):
                if new_cfg["sovits_model"] not in cb_sov["values"]:
                    cb_sov.configure(values=self._scan_tts_models([".pth"]))
                sov_var.set(new_cfg["sovits_model"])
            rk = new_cfg.get("ref_preset")
            if rk and rk not in ref_key2lbl:
                ref_opts = self._load_tts_ref_options()
                ref_key2lbl = {k: l for k, l in ref_opts}
                ref_lbl2key = {l: k for k, l in ref_opts}
                cb_ref.configure(values=[l for _, l in ref_opts])
            if rk in ref_key2lbl:
                ref_var.set(ref_key2lbl[rk])
            str_var.set(stream_val2lbl.get(int(new_cfg.get("streaming_mode", 2)), TTS_STREAM_OPTIONS[0][1]))
            lng_var.set(lang_val2lbl.get(new_cfg.get("text_lang", "zh"), TTS_LANG_OPTIONS[0][1]))
            plng_var.set(lang_val2lbl.get(new_cfg.get("prompt_lang", "ja"), TTS_LANG_OPTIONS[1][1]))
            for k, (sc, vlbl, is_i) in slider_widgets.items():
                if k in new_cfg:
                    val = int(round(float(new_cfg[k]))) if is_i else round(float(new_cfg[k]), 2)
                    sc.set(val)
                    vlbl.configure(text=f"{val}" if is_i else f"{val:.2f}")

        if opt is not None:
            def _on_prof_sel(_e=None):
                pname = prof_var.get()
                profs = opt.load_profiles(cfg, base_dir=tdir)
                if pname in profs:
                    self._apply_character_profile(pname, profs[pname], on_ui_sync=_sync_panel_from_cfg)

            cb_prof.bind("<<ComboboxSelected>>", _on_prof_sel)

        def _after_import_weights(sel_g, sel_s):
            new_gpts = self._scan_tts_models([".ckpt"])
            new_sovs = self._scan_tts_models([".pth"])
            cb_gpt.configure(values=new_gpts)
            cb_sov.configure(values=new_sovs)
            if sel_g and sel_g in new_gpts:
                gpt_var.set(sel_g)
                cfg["gpt_model"] = sel_g
            if sel_s and sel_s in new_sovs:
                sov_var.set(sel_s)
                cfg["sovits_model"] = sel_s

        def _after_import_ref(new_key, new_lbl):
            nonlocal ref_opts, ref_key2lbl, ref_lbl2key
            ref_opts = self._load_tts_ref_options()
            ref_key2lbl = {k: l for k, l in ref_opts}
            ref_lbl2key = {l: k for k, l in ref_opts}
            cb_ref.configure(values=[l for _, l in ref_opts])
            ref_var.set(new_lbl)
            cfg["ref_preset"] = new_key

        act = tk.Frame(box, bg=self.BG)
        act.pack(fill="x", pady=(8, 0))
        b_opt = self._make_btn(
            act,
            "一鍵自動優化",
            lambda: self._open_auto_opt_dialog(
                dict(cfg, gpt_model=gpt_var.get(), sovits_model=sov_var.get()),
                on_applied=_sync_panel_from_cfg,
            ),
            padx=9,
        )
        b_opt.configure(fg=self.CYAN)
        b_opt.pack(side="left", padx=(0, 4))
        b_apply = self._make_btn(act, "套用模型", lambda: self._apply_current_tts_models(gpt_var.get(), sov_var.get()), padx=7)
        b_apply.configure(fg=self.GREEN)
        b_apply.pack(side="left", padx=(0, 4))
        b_sl = self._make_btn(
            act,
            "存/讀檔",
            lambda: self._open_save_load_dialog(
                dict(cfg, gpt_model=gpt_var.get(), sovits_model=sov_var.get()),
                on_loaded=_sync_panel_from_cfg,
            ),
            padx=6,
        )
        b_sl.configure(fg=self.AMBER)
        b_sl.pack(side="left", padx=(0, 4))
        self._make_btn(act, "匯入權重", lambda: self._open_import_weights_dialog(on_done=_after_import_weights), padx=6).pack(side="left", padx=(0, 4))
        self._make_btn(act, "匯入語氣", lambda: self._open_import_ref_dialog(on_done=_after_import_ref), padx=6).pack(side="left", padx=(0, 4))
        self._make_btn(act, "重讀", self._on_voice_replay, padx=6).pack(side="left", padx=(0, 4))
        self._make_btn(act, "停止", self._on_voice_stop, padx=6).pack(side="left", padx=(0, 4))
        self._make_btn(act, "紀錄", lambda: (os.makedirs(rec_root, exist_ok=True), os.startfile(rec_root)), padx=6).pack(side="right")

        pw.update_idletasks()
        x = self.tts_menu_btn.winfo_rootx() - 60
        y = self.tts_menu_btn.winfo_rooty() + self.tts_menu_btn.winfo_height() + 4
        vx0, vy0, vx1, vy1 = _virtual_screen_bounds()
        x = max(vx0 + 6, min(vx1 - pw.winfo_width() - 6, x))
        y = max(vy0 + 6, min(vy1 - pw.winfo_height() - 6, y))
        pw.geometry(f"+{x}+{y}")

    def _on_voice_stop(self):
        if self._voice_btn_idx is None or not self._btn_items[self._voice_btn_idx]["active"]:
            if self.stop_btn:
                self.stop_btn.configure(text="未開啟", fg=self.RED)
                self.root.after(800, lambda: self._alive and self.stop_btn.configure(text="停止", fg=self.FG))
            return
        try:
            trig = os.path.join(self._voice_trigger_dir(), ".stop_trigger")
            os.makedirs(os.path.dirname(trig), exist_ok=True)
            with open(trig, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            self.stop_btn.configure(text="已停止", fg=self.AMBER)
            self.root.after(800, lambda: self._alive and self.stop_btn.configure(text="停止", fg=self.FG))
        except Exception:
            pass

    def _on_voice_replay(self):
        if self._voice_btn_idx is None or not self._btn_items[self._voice_btn_idx]["active"]:
            if self.replay_btn:
                self.replay_btn.configure(text="未開啟", fg=self.RED)
                self.root.after(800, lambda: self._alive and self.replay_btn.configure(text="重讀", fg=self.FG))
            return
        try:
            trig = os.path.join(self._voice_trigger_dir(), ".replay_trigger")
            os.makedirs(os.path.dirname(trig), exist_ok=True)
            with open(trig, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            self.replay_btn.configure(text="重讀中", fg=self.GREEN)
            self.root.after(800, lambda: self._alive and self.replay_btn.configure(text="重讀", fg=self.FG))
        except Exception:
            pass

    def _on_voice_reset(self):
        if self._voice_btn_idx is None or self._voice_resetting or self._voice_starting:
            return
        item = self._btn_items[self._voice_btn_idx]
        self._voice_resetting = True
        if self.reset_btn:
            self.reset_btn.configure(fg=self.AMBER)
        item["widget"].configure(text="… 重啟中", fg=self.AMBER)

        def _do():
            ok, err = False, ""
            try:
                ok, err = self._start_voice_tts_silent(stop_cmd=item.get("stop_cmd", ""))
            finally:
                self._voice_resetting = False
                if self._alive:
                    if ok:
                        self.root.after(0, self.refresh_now)
                    else:
                        def _err():
                            self.refresh_now()
                            messagebox.showerror("TTS 語音重啟失敗", err, parent=self.root)
                        self.root.after(0, _err)

        threading.Thread(target=_do, daemon=True).start()

    def _show_toast(self, msg, accent=None, duration_ms=3200):
        if not self._alive:
            return
        accent = accent or self.GREEN
        try:
            if self._toast_after_id is not None:
                self.root.after_cancel(self._toast_after_id)
                self._toast_after_id = None
            if self._toast_win is not None:
                try:
                    self._toast_win.destroy()
                except Exception:
                    pass
                self._toast_win = None
            tw = tk.Toplevel(self.root)
            tw.overrideredirect(True)
            tw.attributes("-topmost", True)
            tw.configure(bg=accent)
            tk.Label(tw, text=msg, bg=self.BG, fg=accent, font=("Segoe UI", 9, "bold"), padx=10, pady=4).pack(padx=1, pady=1)
            tw.update_idletasks()
            x = self.root.winfo_x()
            y = self.root.winfo_y() + self.root.winfo_height() + 4
            vx0, vy0, vx1, vy1 = _virtual_screen_bounds()
            x = max(vx0 + 4, min(vx1 - tw.winfo_width() - 4, x))
            y = max(vy0 + 4, min(vy1 - tw.winfo_height() - 4, y))
            tw.geometry(f"+{x}+{y}")
            self._toast_win = tw

            def _hide():
                self._toast_after_id = None
                if self._toast_win is not None:
                    try:
                        self._toast_win.destroy()
                    except Exception:
                        pass
                    self._toast_win = None

            self._toast_after_id = self.root.after(duration_ms, _hide)
        except Exception:
            pass

    def _open_server_menu(self, _event=None):
        if self._server_btn_idx is None:
            return
        item = self._btn_items[self._server_btn_idx]
        menu = tk.Menu(
            self.root, tearoff=0, bg=self.BG, fg=self.FG,
            activebackground=self.BTN_HOVER, activeforeground=self.GREEN,
            bd=1, relief="solid", font=("Segoe UI", 9),
        )
        if item.get("launch"):
            menu.add_command(label=f"開啟 {item['label']} 控制台", command=lambda: self._on_btn_click(self._server_btn_idx))
        if item.get("stop_cmd"):
            menu.add_command(label=f"卸載 {item['label']} 模型（清顯存）", command=lambda: (threading.Thread(target=_run_stop, args=(item["stop_cmd"],), daemon=True).start(), self.root.after(1500, self.refresh_now)))
        menu.add_separator()
        menu.add_command(label="立即刷新狀態", command=self.refresh_now)
        try:
            x = self.server_led.winfo_rootx()
            y = self.server_led.winfo_rooty() + self.server_led.winfo_height() + 2
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _probe_server_state(self):
        if self._server_btn_idx is None:
            return "unloaded", ""
        port = self._btn_items[self._server_btn_idx].get("port") or 8080
        if not _port_open(port):
            return "unloaded", ""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=0.6) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    items = data.get("data") if isinstance(data, dict) else None
                    if isinstance(items, list) and items and items[0].get("id"):
                        return "loaded", str(items[0]["id"])
            return "loading", ""
        except Exception:
            return "loading", ""

    def _apply_status(self, states, used_gb, total_gb, srv_state="unloaded", srv_model=""):
        if not self._alive:
            return
        for idx, (item, is_on) in enumerate(zip(self._btn_items, states)):
            item["active"] = is_on
            if idx == self._voice_btn_idx and (self._voice_resetting or self._voice_starting):
                continue
            if item["port"]:
                item["widget"].configure(
                    text=("● " if is_on else "○ ") + item["label"],
                    fg=self.GREEN if is_on else self.FG,
                )
        if self.reset_btn and not self._voice_resetting and not self._voice_starting:
            self.reset_btn.configure(fg=self.FG)
        if self.vram_lbl is not None:
            if used_gb is not None and total_gb is not None:
                ratio = used_gb / max(0.1, total_gb)
                color = self.GREEN if ratio < 0.75 else (self.AMBER if ratio <= 0.90 else self.RED)
                self.vram_lbl.configure(text=f"VRAM {used_gb:.1f}/{total_gb:.0f}G", fg=color)
            else:
                self.vram_lbl.configure(text="VRAM N/A", fg=self.MUTED)
        if self.server_led is not None:
            prev = self._prev_server_state
            vram_str = f"VRAM {used_gb:.1f}/{total_gb:.0f}G" if (used_gb is not None and total_gb is not None) else ""
            if srv_state == "unloaded":
                self.server_led.configure(text="● 已卸載 ▾", fg=self.RED)
                if prev in ("loaded", "loading"):
                    self._show_toast(f"模型已卸載（{vram_str}）" if vram_str else "模型已卸載", accent=self.RED, duration_ms=3400)
            elif srv_state == "loading":
                self.server_led.configure(text="● 載入中 ▾", fg=self.AMBER)
            else:
                self.server_led.configure(text="● 已載入 ▾", fg=self.GREEN)
                if prev in ("unloaded", "loading"):
                    m_tag = f"{srv_model}｜" if srv_model else ""
                    self._show_toast(f"載入完成（{m_tag}{vram_str}）", accent=self.GREEN, duration_ms=2800)
            self._prev_server_state = srv_state

    def refresh_now(self):
        def task():
            states = [_port_open(it["port"]) for it in self._btn_items]
            u, t = _query_vram() if self.show_vram else (None, None)
            ss, sm = self._probe_server_state()
            try:
                self.root.after(0, lambda: self._apply_status(states, u, t, ss, sm))
            except Exception:
                pass

        threading.Thread(target=task, daemon=True).start()

    def _poll_loop(self):
        while self._alive:
            states = [_port_open(it["port"]) for it in self._btn_items]
            u, t = _query_vram() if self.show_vram else (None, None)
            ss, sm = self._probe_server_state()
            pids = _get_process_pids(self.target_process)
            if pids:
                self._target_seen = True
                self._target_miss = 0
                if self._target_hwnd is None or not _user32.IsWindow(self._target_hwnd):
                    self._target_hwnd = _find_main_hwnd(pids)
            else:
                self._target_hwnd = None
                self._bound_owner = None
                self._target_rect = None
                if self.follow:
                    if self._target_seen or (time.monotonic() - self._start_ts) > 25.0:
                        self._target_miss += 1
                        if self._target_miss >= 2:
                            try:
                                self.root.after(0, self.close)
                            except Exception:
                                pass
                            break
            try:
                self.root.after(0, lambda st=states, ug=u, tg=t, s_st=ss, s_m=sm: self._apply_status(st, ug, tg, s_st, s_m))
            except Exception:
                break
            time.sleep(self.poll_sec)

    def _shutdown_linked_services(self):
        cmds = []
        for it in self._btn_items:
            sc = str(it.get("stop_cmd", "") or "").strip()
            if sc:
                cmds.append(sc)
        if not cmds:
            return
        full_cmd = "; ".join(cmds)
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", full_cmd],
                creationflags=CREATE_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0x00000008),
            )
        except Exception:
            pass

    def close(self, stop_services=True):
        if not self._alive:
            return
        self._alive = False
        if stop_services:
            self._shutdown_linked_services()
        self._close_tts_panel()
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        threading.Thread(target=self._poll_loop, daemon=True).start()
        self.root.after(150, self._track_window_tick)
        self.root.mainloop()


def main():
    follow = "--follow" in sys.argv or "--follow-lm" in sys.argv
    QuickBar(follow=follow).run()


if __name__ == "__main__":
    main()
