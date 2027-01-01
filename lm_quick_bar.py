import ctypes
from ctypes import wintypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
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


def _run_stop(stop_cmd):
    if not stop_cmd:
        return
    subprocess.Popen(
        ["powershell", "-NoProfile", "-Command", str(stop_cmd)],
        creationflags=CREATE_NO_WINDOW,
    )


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
        self._prev_server_state = "init"
        self._toast_win = None
        self._toast_after_id = None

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
                self.reset_btn.pack(side="left", padx=(0, 4))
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
        if item["active"] and item["stop_cmd"]:
            item["widget"].configure(text=f"… {item['label']}", fg=self.AMBER)
            threading.Thread(target=_run_stop, args=(item["stop_cmd"],), daemon=True).start()
            self.root.after(1200, self.refresh_now)
        elif item["launch"]:
            if item["port"]:
                item["widget"].configure(text=f"… {item['label']}", fg=self.AMBER)
            threading.Thread(target=_run_launch, args=(item["launch"],), daemon=True).start()
            self.root.after(2000, self.refresh_now)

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
        if self._voice_btn_idx is None or self._voice_resetting:
            return
        item = self._btn_items[self._voice_btn_idx]
        self._voice_resetting = True
        if self.reset_btn:
            self.reset_btn.configure(fg=self.AMBER)
        item["widget"].configure(text="… 重啟中", fg=self.AMBER)

        def _do():
            try:
                if item.get("stop_cmd"):
                    _run_stop(item["stop_cmd"])
                time.sleep(0.6)
                if item.get("launch"):
                    _run_launch(item["launch"])
            finally:
                self._voice_resetting = False
                if self._alive:
                    try:
                        self.root.after(3000, self.refresh_now)
                    except Exception:
                        pass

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
            if idx == self._voice_btn_idx and self._voice_resetting:
                continue
            if item["port"]:
                item["widget"].configure(
                    text=("● " if is_on else "○ ") + item["label"],
                    fg=self.GREEN if is_on else self.FG,
                )
        if self.reset_btn and not self._voice_resetting:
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

    def close(self):
        self._alive = False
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
