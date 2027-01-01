import glob
import http.client
import io
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import urllib.parse
import urllib.request
import wave
import winsound

import numpy as np

try:
    import sounddevice as sd
except Exception:
    sd = None

APP_DIR = os.path.dirname(os.path.abspath(__file__))
TTS_CONFIG_FILE = os.path.join(APP_DIR, "tts_config.json")
TTS_CONFIG_EXAMPLE = os.path.join(APP_DIR, "tts_config.example.json")


def _load_app_config():
    cfg_path = TTS_CONFIG_FILE if os.path.isfile(TTS_CONFIG_FILE) else TTS_CONFIG_EXAMPLE
    data = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    return data


_APP_CFG = _load_app_config()

GSV_ROOT = os.path.expandvars(str(_APP_CFG.get("gsv_root", r"C:\path\to\GPT-SoVITS")))
CONV_DIR = os.path.expandvars(str(_APP_CFG.get("conv_dir", r"%USERPROFILE%\.lmstudio\conversations")))
API_HOST = str(_APP_CFG.get("api_host", "127.0.0.1"))
API_PORT = int(_APP_CFG.get("api_port", 9880))
BASE_URL = f"http://{API_HOST}:{API_PORT}"
TTS_PATH = "/tts"
SAMPLE_RATE = 32000

GPT_WEIGHT_SUBDIR = str(_APP_CFG.get("gpt_weight_subdir", "GPT_weights_v2ProPlus"))
SOVITS_WEIGHT_SUBDIR = str(_APP_CFG.get("sovits_weight_subdir", "SoVITS_weights_v2ProPlus"))

REF_DIR = os.path.join(GSV_ROOT, "Reference Audio")
_raw_presets = _APP_CFG.get("ref_presets") or {}
REF_PRESETS = {}
for _lbl, _pcfg in _raw_presets.items():
    if isinstance(_pcfg, dict):
        REF_PRESETS[_lbl] = {
            "key": str(_pcfg.get("key", _lbl)),
            "wav": os.path.expandvars(str(_pcfg.get("wav", ""))),
            "text": str(_pcfg.get("text", "")),
            "aux": [os.path.expandvars(str(a)) for a in (_pcfg.get("aux") or [])],
        }
if not REF_PRESETS:
    REF_PRESETS = {
        "Default": {
            "key": "default",
            "wav": os.path.join(REF_DIR, "sample_5s.wav"),
            "text": "",
            "aux": [],
        }
    }
REF_KEY_TO_LABEL = {v["key"]: k for k, v in REF_PRESETS.items()}


def _save_ref_preset_to_config(label, cfg):
    data = _load_app_config()
    presets = data.get("ref_presets")
    if not isinstance(presets, dict):
        presets = {}
    presets[label] = cfg
    data["ref_presets"] = presets
    with open(TTS_CONFIG_FILE, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
_FIRST_REF_CFG = next(iter(REF_PRESETS.values()))
REF_WAV = _FIRST_REF_CFG["wav"]
REF_TEXT = _FIRST_REF_CFG["text"]

MIN_SEG_LEN = 8
INTER_SENT_PAUSE_MS = 180
INTER_SENT_SILENCE_BYTES = bytes(int(SAMPLE_RATE * INTER_SENT_PAUSE_MS / 1000) * 2)

DEFAULT_GPT = ""
DEFAULT_SOVITS = ""

PARAMS_FILE = os.path.join(APP_DIR, "tts_params.txt")
REPLAY_TRIGGER_FILE = os.path.join(APP_DIR, ".replay_trigger")
STOP_TRIGGER_FILE = os.path.join(APP_DIR, ".stop_trigger")
_trigger_replay_fn = None
_stop_event = threading.Event()

REC_ROOT = os.path.join(APP_DIR, "voice_history")
REC_HISTORY_DIR = os.path.join(REC_ROOT, "auto")
REC_SAVED_DIR = os.path.join(REC_ROOT, "saved")
REC_INDEX_FILE = os.path.join(REC_HISTORY_DIR, "index.json")
MAX_HISTORY = 30
MAX_REC_BYTES = SAMPLE_RATE * 2 * 120  # 120s mono int16 PCM cap
REC_FLUSH_IDLE = 2.0

LANG_OPTIONS = {
    "中文 (zh)": "zh",
    "日文 (ja)": "ja",
    "英文 (en)": "en",
    "粵語 (yue)": "yue",
    "韓文 (ko)": "ko",
    "自動偵測 (auto)": "auto",
}

STREAM_OPTIONS = {
    "模式 2：平衡串流（推薦）": 2,
    "模式 3：極速串流（最快出聲）": 3,
    "關閉串流（原版整句）": 0,
}

state = {
    "gpt_model": DEFAULT_GPT,
    "sovits_model": DEFAULT_SOVITS,
    "text_lang": "zh",
    "prompt_lang": "ja",
    "top_k": 15,
    "top_p": 1.0,
    "temperature": 0.85,
    "repetition_penalty": 1.35,
    "speed_factor": 1.0,
    "streaming_mode": 2,
    "min_chunk_length": 12,
    "ref_preset": _FIRST_REF_CFG["key"],
}

READY = False

# Synthesis queue holds sentences (str).
synth_q = queue.Queue(maxsize=32)
# Playback queue holds events: ("start", sr) | ("pcm", bytes) | ("wav", bytes) | ("end", None)
play_q = queue.Queue(maxsize=128)

_http_lock = threading.Lock()
_http_conn = None

_rec_lock = threading.Lock()
_rec_sessions = {}
_rec_order = []
_rec_seq = 0
_rec_wake = threading.Event()
_history_lock = threading.Lock()
_history_entries = []
_history_open = False
_preview_stop_flag = False

_CN_DIG_F = "零一二三四五六七八九"
_CN_UNIT_F = ("", "十", "百", "千")
_F2H = str.maketrans("０１２３４５６７８９．％－／℃", "0123456789.%-/C")

_RE_RANGE = re.compile(r"(?<=\d)\s*[～~]+\s*(?=\d)")
_RE_TILDE = re.compile(r"[～~]+")
_RE_BULLET = re.compile(r"^\s*[•·*\-]\s*", flags=re.M)
_RE_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_RE_NEG = re.compile(r"(?<![A-Za-z0-9])-(?=\d)")
_RE_YEAR = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?=\s*年)")
_RE_GB = re.compile(r"(\d+)\s*[Gg][Bb]")
_RE_G = re.compile(r"(\d+)\s*[Gg](?![A-Za-z])")
_RE_TB = re.compile(r"(\d+)\s*[Tt][Bb]?")
_RE_ALPHA_NUM = re.compile(r"(?<=[A-Za-z])(\d+)")
_RE_FLOAT = re.compile(r"(\d+)\.(\d+)")
_RE_INT = re.compile(r"\d+")
_RE_WS = re.compile(r"\s+")
_RE_THINK = re.compile(r"<think>.*?</think>", flags=re.S)
_RE_CODE_BLOCK = re.compile(r"```.*?```", flags=re.S)
_RE_TOOL_LINE = re.compile(r"(?m)^\s*(?:>\s*)?[*_`~\s]*/[a-zA-Z0-9_\-]+[^\n]*$")
_RE_HR_LINE = re.compile(r"(?m)^\s*[-*_]{3,}\s*$")
_RE_MD_HEADING = re.compile(r"(?m)^\s*#{1,6}\s*")
_RE_MD_QUOTE = re.compile(r"(?m)^\s*>\s*")
_RE_MD_INLINE = re.compile(r"[`*_]+")
_RE_BOX_DRAW = re.compile(r"[├└│─┌┐┘┤┬┴┼]+")
_RE_SENT_END = re.compile(r"[。！？!?]")
_RE_SENT_SPLIT = re.compile(r"(?<=[。！？!?])")
_RE_CLAUSE_END = re.compile(r"[，、；：,;:]")

FIRST_CLAUSE_MIN_LEN = 10
POLL_INTERVAL = 0.06
IDLE_FLUSH_TICKS = 18  # ~1.08s idle -> flush trailing clause


def _num_cn(n):
    if n == 0:
        return "零"

    def sec(x):
        out = []
        z = False
        for i in range(3, -1, -1):
            d = (x // (10 ** i)) % 10
            if d == 0:
                if out:
                    z = True
            else:
                if z:
                    out.append("零")
                    z = False
                out.append(_CN_DIG_F[d] + _CN_UNIT_F[i])
        return "".join(out)

    if n < 10000:
        s = sec(n)
        return s[1:] if s.startswith("一十") else s
    if n < 100000000:
        hi, lo = divmod(n, 10000)
        sh = _num_cn(hi)
        if lo == 0:
            return sh + "萬"
        return sh + "萬" + ("零" if lo < 1000 else "") + sec(lo)
    return "".join(_CN_DIG_F[int(c)] for c in str(n))


def _strip_non_speech(text):
    """Remove code/terminal blocks, /tool command lines, and Markdown noise while keeping natural speech."""
    t = _RE_THINK.sub("", str(text or ""))
    t = _RE_CODE_BLOCK.sub("\n", t)
    t = _RE_TOOL_LINE.sub("", t)
    t = _RE_HR_LINE.sub("", t)
    t = _RE_MD_HEADING.sub("", t)
    t = _RE_MD_QUOTE.sub("", t)
    t = _RE_BOX_DRAW.sub("", t)
    t = _RE_MD_INLINE.sub("", t)
    return t.strip()


def _clean_zh_tts(text):
    text = _strip_non_speech(text).translate(_F2H)
    text = _RE_RANGE.sub("到", text)
    text = _RE_TILDE.sub("，", text)
    text = _RE_BULLET.sub("", text)
    text = text.replace("——", "，").replace("—", "，").replace("/", "或")
    text = _RE_PCT.sub(lambda m: "百分之" + m.group(1), text)
    text = _RE_NEG.sub("負", text)
    text = _RE_YEAR.sub(lambda m: "".join(_CN_DIG_F[int(c)] for c in m.group(1)), text)
    text = _RE_GB.sub(lambda m: m.group(1) + "擊逼", text)
    text = _RE_G.sub(lambda m: m.group(1) + "擊逼", text)
    text = _RE_TB.sub(lambda m: m.group(1) + "梯", text)
    text = _RE_ALPHA_NUM.sub(lambda m: "".join(_CN_DIG_F[int(c)] for c in m.group(1)), text)
    text = _RE_FLOAT.sub(
        lambda m: _num_cn(int(m.group(1))) + "點" + "".join(_CN_DIG_F[int(c)] for c in m.group(2)),
        text,
    )
    text = _RE_INT.sub(
        lambda m: (
            "".join(_CN_DIG_F[int(c)] for c in m.group(0))
            if len(m.group(0)) > 1 and m.group(0).startswith("0")
            else _num_cn(int(m.group(0)))
        ),
        text,
    )
    return _RE_WS.sub("", text).strip()


def load_config():
    if not os.path.isfile(PARAMS_FILE):
        return
    with open(PARAMS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            try:
                if k in ("top_k", "streaming_mode", "min_chunk_length"):
                    val = int(round(float(v)))
                    if k == "streaming_mode" and val not in (0, 2, 3):
                        val = 2
                    if k == "min_chunk_length":
                        val = max(4, min(64, val))
                    state[k] = val
                elif k in ("top_p", "temperature", "repetition_penalty", "speed_factor"):
                    state[k] = round(float(v), 2)
                elif k in ("text_lang", "prompt_lang", "gpt_model", "sovits_model", "ref_preset"):
                    if k == "ref_preset" and v not in REF_KEY_TO_LABEL:
                        continue
                    state[k] = v
            except ValueError:
                pass


def save_config():
    os.makedirs(os.path.dirname(os.path.abspath(PARAMS_FILE)), exist_ok=True)
    keys = (
        "gpt_model",
        "sovits_model",
        "text_lang",
        "prompt_lang",
        "top_k",
        "top_p",
        "temperature",
        "repetition_penalty",
        "speed_factor",
        "streaming_mode",
        "min_chunk_length",
        "ref_preset",
    )
    with open(PARAMS_FILE, "w", encoding="utf-8", newline="\n") as f:
        for k in keys:
            f.write(f"{k}={state[k]}\n")


def scan_models(exts):
    found = []
    if not os.path.isdir(GSV_ROOT):
        return found
    for sub in os.listdir(GSV_ROOT):
        if "weights" not in sub.lower():
            continue
        full = os.path.join(GSV_ROOT, sub)
        if not os.path.isdir(full):
            continue
        for ext in exts:
            for fp in glob.glob(os.path.join(full, "**", "*" + ext), recursive=True):
                found.append(fp.replace("\\", "/"))
    return sorted(set(found))


def _trim_wav_silence(wav_bytes, thresh=380, pad_ms=5):
    """Fast numpy-vectorized head/tail/long-silence trimming for int16 WAV."""
    if not wav_bytes:
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            ch = w.getnchannels()
            sw = w.getsampwidth()
            fr = w.getframerate()
            raw = w.readframes(w.getnframes())
        if sw != 2 or not raw:
            return wav_bytes
        samples = np.frombuffer(raw, dtype=np.int16)
        total = samples.size // ch
        if total == 0:
            return wav_bytes
        frames = samples[: total * ch].reshape(total, ch)
        loud = np.any(np.abs(frames) > thresh, axis=1)
        idx = np.flatnonzero(loud)
        if idx.size == 0:
            return wav_bytes
        pad = int(fr * pad_ms / 1000)
        s0 = max(0, int(idx[0]) - pad)
        e0 = min(total, int(idx[-1]) + 1 + pad)
        sub = frames[s0:e0]
        sub_loud = loud[s0:e0]

        # Collapse internal silent spans longer than 120ms down to 120ms.
        min_sil = int(fr * 0.12)
        if min_sil > 0 and sub.shape[0] > min_sil:
            keep_mask = np.ones(sub.shape[0], dtype=bool)
            # Find runs of False in sub_loud using padded diff.
            padded = np.concatenate(([True], sub_loud, [True]))
            starts = np.flatnonzero(padded[:-1] & ~padded[1:])
            ends = np.flatnonzero(~padded[:-1] & padded[1:])
            for a, b in zip(starts, ends):
                if b - a > min_sil:
                    keep_mask[a + min_sil : b] = False
            sub = sub[keep_mask]

        out = io.BytesIO()
        with wave.open(out, "wb") as wo:
            wo.setnchannels(ch)
            wo.setsampwidth(sw)
            wo.setframerate(fr)
            wo.writeframes(sub.tobytes())
        return out.getvalue()
    except Exception:
        return wav_bytes


def _apply_fade_in_pcm16(pcm_bytes, sr=SAMPLE_RATE, ms=4):
    """Apply a tiny fade-in to the start of an utterance to prevent click artifacts."""
    n = min(len(pcm_bytes) // 2, int(sr * ms / 1000))
    if n <= 1:
        return pcm_bytes
    arr = np.frombuffer(pcm_bytes, dtype=np.int16).copy()
    ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)
    arr[:n] = np.round(arr[:n].astype(np.float32) * ramp).astype(np.int16)
    return arr.tobytes()


def _apply_fade_out_pcm16(pcm_bytes, sr=SAMPLE_RATE, ms=4):
    """Apply a tiny fade-out to the end of an utterance to prevent click artifacts."""
    n = min(len(pcm_bytes) // 2, int(sr * ms / 1000))
    if n <= 1:
        return pcm_bytes
    arr = np.frombuffer(pcm_bytes, dtype=np.int16).copy()
    ramp = np.linspace(1.0, 0.0, n, dtype=np.float32)
    arr[-n:] = np.round(arr[-n:].astype(np.float32) * ramp).astype(np.int16)
    return arr.tobytes()


def _close_http_conn_unlocked():
    global _http_conn
    if _http_conn is not None:
        try:
            _http_conn.close()
        except Exception:
            pass
        _http_conn = None


def reset_http_conn():
    with _http_lock:
        _close_http_conn_unlocked()


def _get_active_ref():
    key = state.get("ref_preset", _FIRST_REF_CFG["key"])
    label = REF_KEY_TO_LABEL.get(key, next(iter(REF_PRESETS)))
    cfg = REF_PRESETS[label]
    wav = cfg["wav"] if os.path.isfile(cfg["wav"]) else REF_WAV
    aux = [p for p in cfg.get("aux", []) if os.path.isfile(p)]
    return wav, cfg["text"], aux, label


def _build_payload(text, streaming_mode):
    is_stream = streaming_mode in (2, 3)
    ref_wav, ref_text, aux_refs, _ = _get_active_ref()
    payload = {
        "text": text,
        "text_lang": state["text_lang"],
        "ref_audio_path": ref_wav,
        "aux_ref_audio_paths": aux_refs,
        "prompt_text": ref_text,
        "prompt_lang": state["prompt_lang"],
        "top_k": int(state["top_k"]),
        "top_p": round(float(state["top_p"]), 2),
        "temperature": round(float(state["temperature"]), 2),
        "repetition_penalty": round(float(state["repetition_penalty"]), 2),
        "speed_factor": round(float(state["speed_factor"]), 2),
        "media_type": "raw" if is_stream else "wav",
        "streaming_mode": int(streaming_mode) if is_stream else False,
        "parallel_infer": False if is_stream else True,
        "batch_size": 1,
        "split_bucket": False,
        "fragment_interval": 0.01,
        "text_split_method": "cut0",
    }
    if is_stream:
        payload["min_chunk_length"] = int(state.get("min_chunk_length", 16))
        payload["overlap_length"] = 4
    return json.dumps(payload).encode("utf-8")


def _enable_nodelay(sock):
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass


class _StreamSilenceTrimmer:
    """Real-time frame-level silence trimmer for PCM16 mono streams."""

    def __init__(self, sr=SAMPLE_RATE, thresh=300, max_sil_ms=280, frame_ms=10):
        self.sr = sr
        self.thresh = thresh
        self.frame_samples = max(1, int(sr * frame_ms / 1000))
        self.frame_bytes = self.frame_samples * 2
        self.max_sil_frames = max(1, int(round(max_sil_ms / frame_ms)))
        self.rem = b""
        self.started = False
        self.preroll = b""
        self.sil_run = 0
        self.cut_active = False

    def feed(self, pcm_bytes):
        if not pcm_bytes:
            return b""
        buf = self.rem + pcm_bytes
        n_frames = len(buf) // self.frame_bytes
        if n_frames == 0:
            self.rem = buf
            return b""
        used = n_frames * self.frame_bytes
        self.rem = buf[used:]
        arr = np.frombuffer(buf[:used], dtype=np.int16).reshape(n_frames, self.frame_samples)
        peaks = np.max(np.abs(arr.astype(np.int32)), axis=1)
        out = []
        for i in range(n_frames):
            fb = arr[i].tobytes()
            is_loud = int(peaks[i]) >= self.thresh
            if not self.started:
                if is_loud:
                    self.started = True
                    if self.preroll:
                        out.append(self.preroll)
                        self.preroll = b""
                    out.append(fb)
                    self.sil_run = 0
                else:
                    self.preroll = fb
            else:
                if is_loud:
                    if self.cut_active:
                        fb = _apply_fade_in_pcm16(fb, self.sr, ms=3)
                        self.cut_active = False
                    out.append(fb)
                    self.sil_run = 0
                else:
                    self.sil_run += 1
                    if self.sil_run <= self.max_sil_frames:
                        out.append(fb)
                    else:
                        self.cut_active = True
        return b"".join(out)

    def flush(self):
        rem = self.rem
        self.rem = b""
        if not self.started or not rem or self.sil_run >= self.max_sil_frames:
            return b""
        even = (len(rem) // 2) * 2
        return rem[:even]


def _prepare_tts_text(text):
    t = str(text or "").strip()
    if not t:
        return ""
    if state.get("text_lang", "zh") in ("zh", "yue", "auto"):
        return _clean_zh_tts(t)
    return _RE_WS.sub(" ", t).strip()


def synth_non_stream(text):
    """Non-streaming WAV request with keep-alive and single retry."""
    global _http_conn
    ref_wav, _, _, _ = _get_active_ref()
    if not ref_wav or not os.path.isfile(ref_wav):
        raise RuntimeError("請先在 tts_config.json 設定正確的參考音訊 .wav 路徑")
    cleaned = _prepare_tts_text(text)
    if not cleaned:
        return b""
    body = _build_payload(cleaned, streaming_mode=0)
    with _http_lock:
        for _ in range(2):
            try:
                if _http_conn is None:
                    _http_conn = http.client.HTTPConnection(API_HOST, API_PORT, timeout=30)
                    _http_conn.connect()
                    _enable_nodelay(_http_conn.sock)
                _http_conn.request(
                    "POST",
                    TTS_PATH,
                    body=body,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                resp = _http_conn.getresponse()
                data = resp.read()
                if resp.status == 200 and data:
                    return data
                raise RuntimeError(f"HTTP {resp.status}")
            except Exception:
                _close_http_conn_unlocked()
    raise RuntimeError("TTS connection failed")


def synth_stream_to_player(text, mode, play=True, pcm_sink=None, sid=None):
    """Stream raw PCM16 chunks directly from /tts into play_q as they arrive."""
    global _http_conn
    ref_wav, _, _, _ = _get_active_ref()
    if not ref_wav or not os.path.isfile(ref_wav):
        raise RuntimeError("請先在 tts_config.json 設定正確的參考音訊 .wav 路徑")
    cleaned = _prepare_tts_text(text)
    if not cleaned:
        return False
    body = _build_payload(cleaned, streaming_mode=mode)
    started = False
    tail = b""
    fade_buf = b""
    fade_bytes = int(SAMPLE_RATE * 0.004) * 2  # 4 ms int16 mono (256 bytes)
    first_chunk = True
    trimmer = _StreamSilenceTrimmer(sr=SAMPLE_RATE, thresh=300, max_sil_ms=280, frame_ms=10)

    with _http_lock:
        for attempt in range(2):
            try:
                if _http_conn is None:
                    _http_conn = http.client.HTTPConnection(API_HOST, API_PORT, timeout=30)
                    _http_conn.connect()
                    _enable_nodelay(_http_conn.sock)
                _http_conn.request(
                    "POST",
                    TTS_PATH,
                    body=body,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                resp = _http_conn.getresponse()
                if resp.status != 200:
                    err_body = resp.read()
                    raise RuntimeError(f"HTTP {resp.status}: {err_body[:80]!r}")

                while True:
                    if _stop_event.is_set():
                        _close_http_conn_unlocked()
                        return False
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    if _stop_event.is_set():
                        _close_http_conn_unlocked()
                        return False
                    if not play and pcm_sink is None:
                        continue
                    buf = tail + chunk
                    even = (len(buf) // 2) * 2
                    tail = buf[even:]
                    pcm = buf[:even]
                    if not pcm:
                        continue
                    pcm = trimmer.feed(pcm)
                    if not pcm:
                        continue
                    if pcm_sink is not None:
                        pcm_sink(pcm)
                    if not play:
                        continue
                    if not started:
                        play_q.put(("start", (SAMPLE_RATE, sid)))
                        started = True
                    if first_chunk:
                        pcm = _apply_fade_in_pcm16(pcm, SAMPLE_RATE, ms=4)
                        first_chunk = False
                    combined = fade_buf + pcm
                    if len(combined) > fade_bytes:
                        emit_len = ((len(combined) - fade_bytes) // 2) * 2
                        if emit_len > 0:
                            play_q.put(("pcm", combined[:emit_len]))
                        fade_buf = combined[emit_len:]
                    else:
                        fade_buf = combined

                rem_pcm = trimmer.flush()
                if rem_pcm:
                    if pcm_sink is not None:
                        pcm_sink(rem_pcm)
                    if play and started:
                        fade_buf += rem_pcm

                if play and started:
                    if fade_buf:
                        play_q.put(("pcm", _apply_fade_out_pcm16(fade_buf, SAMPLE_RATE, ms=4)))
                    play_q.put(("end", sid))
                return True
            except Exception:
                _close_http_conn_unlocked()
                if started:
                    # Already started playing partial audio; do not retry from start.
                    if play:
                        if fade_buf:
                            play_q.put(("pcm", _apply_fade_out_pcm16(fade_buf, SAMPLE_RATE, ms=4)))
                        play_q.put(("end", sid))
                    raise
                if attempt == 1:
                    raise
    return False


def _play_wav_bytes(wav_bytes):
    """Play WAV bytes using sounddevice first, falling back to temp file + winsound."""
    if sd is not None:
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as w:
                ch = w.getnchannels()
                sw = w.getsampwidth()
                fr = w.getframerate()
                raw = w.readframes(w.getnframes())
            if sw == 2 and raw:
                arr = np.frombuffer(raw, dtype=np.int16)
                if ch > 1:
                    arr = arr.reshape(-1, ch)
                sd.play(arr, samplerate=fr, blocking=True)
                return
        except Exception:
            pass

    tmp_path = os.path.join(APP_DIR, f"lm_tts_{os.getpid()}.wav")
    try:
        with open(tmp_path, "wb") as f:
            f.write(wav_bytes)
        winsound.PlaySound(tmp_path, winsound.SND_FILENAME)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def player():
    """Dedicated audio output thread handling both raw PCM streams and WAV."""
    stream = None
    stream_sr = None

    def close_stream():
        nonlocal stream, stream_sr
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            stream = None
            stream_sr = None

    stream_sid = None

    while True:
        try:
            kind, data = play_q.get(timeout=0.35 if stream is not None else None)
        except queue.Empty:
            # Close idle audio stream cleanly once utterance playback drains.
            close_stream()
            stream_sid = None
            continue
        try:
            if kind == "start":
                if isinstance(data, tuple):
                    sr, sid = int(data[0] or SAMPLE_RATE), data[1]
                else:
                    sr, sid = int(data or SAMPLE_RATE), None
                # Keep stream open seamlessly across sentences of the same reply,
                # inserting a short natural breath pause instead of reopening device.
                if stream is not None and stream_sr == sr and sid is not None and sid == stream_sid:
                    if INTER_SENT_SILENCE_BYTES:
                        stream.write(INTER_SENT_SILENCE_BYTES)
                else:
                    close_stream()
                    if sd is not None:
                        stream = sd.RawOutputStream(
                            samplerate=sr,
                            channels=1,
                            dtype="int16",
                            blocksize=2048,
                        )
                        stream.start()
                        stream_sr = sr
                        stream_sid = sid
            elif kind == "pcm":
                if stream is not None and data:
                    stream.write(data)
            elif kind == "end":
                if play_q.empty() and synth_q.empty():
                    close_stream()
                    stream_sid = None
            elif kind == "close":
                close_stream()
                stream_sid = None
            elif kind == "wav":
                close_stream()
                stream_sid = None
                if data:
                    _play_wav_bytes(data)
        except Exception:
            close_stream()
            stream_sid = None


_latest_reply_cache = {"sig": None, "result": (None, "")}


def latest_reply():
    if not os.path.isdir(CONV_DIR):
        return None, ""
    files = glob.glob(os.path.join(CONV_DIR, "**", "*.json"), recursive=True)
    if not files:
        return None, ""
    try:
        f = max(files, key=os.path.getmtime)
        st = os.stat(f)
        sig = (f, st.st_mtime_ns, st.st_size)
        if _latest_reply_cache["sig"] == sig:
            return _latest_reply_cache["result"]
        with open(f, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:
        return None, ""
    msgs = data.get("messages", [])
    if not msgs:
        res = (None, "")
        _latest_reply_cache["sig"] = sig
        _latest_reply_cache["result"] = res
        return res
    vers = msgs[-1].get("versions", [])
    if not vers:
        res = (None, "")
        _latest_reply_cache["sig"] = sig
        _latest_reply_cache["result"] = res
        return res
    v = vers[-1]
    if v.get("role") != "assistant":
        res = (None, "")
        _latest_reply_cache["sig"] = sig
        _latest_reply_cache["result"] = res
        return res
    parts = []
    for s in v.get("steps", []):
        if s.get("type") == "contentBlock" and s.get("style", {}).get("type") != "thinking":
            for c in s.get("content", []):
                if c.get("type") == "text" and not c.get("isStructural"):
                    parts.append(c.get("text", ""))
    txt = _strip_non_speech("".join(parts))
    res = ((f, len(msgs)), txt)
    _latest_reply_cache["sig"] = sig
    _latest_reply_cache["result"] = res
    return res


def _merge_short_segments(segs, min_len=MIN_SEG_LEN):
    """Merge short exclamations/clauses (< min_len) into neighboring sentences to avoid cross-lingual start gibberish."""
    out = []
    carry = ""
    for s in segs:
        s = (s or "").strip()
        if not s:
            continue
        cur = (carry + s) if carry else s
        carry = ""
        if len(cur) < min_len:
            carry = cur
        else:
            out.append(cur)
    if carry:
        if out:
            out[-1] = out[-1] + carry
        else:
            out.append(carry)
    return out


def _split_ready_segments(rest, first_clause):
    """Split newly arrived text into ready-to-speak segments and consumed length.

    Short finished sentences (< MIN_SEG_LEN, e.g. '好呀，哥哥！') are held back to merge
    with the following sentence so cross-lingual ja->zh starts stay stable.
    """
    matches = list(_RE_SENT_END.finditer(rest))
    if matches:
        end = matches[-1].end()
        chunk = rest[:end]
        raw_segs = [s.strip() for s in _RE_SENT_SPLIT.split(chunk) if s.strip()]
        # If the whole finished chunk is still too short, wait for the next sentence
        # (idle_ticks flush in watcher will still emit standalone short replies).
        if len("".join(raw_segs)) < MIN_SEG_LEN:
            return [], 0, False
        merged = _merge_short_segments(raw_segs, min_len=MIN_SEG_LEN)
        return merged, end, True

    # For the very first clause of a reply, cut earlier at a comma/semicolon/colon
    # once it is long enough so speech begins sooner.
    if first_clause and len(rest) >= FIRST_CLAUSE_MIN_LEN:
        cm = list(_RE_CLAUSE_END.finditer(rest))
        if cm:
            chosen = None
            for m in cm:
                if m.end() >= FIRST_CLAUSE_MIN_LEN:
                    chosen = m
                    break
            if chosen is not None:
                seg = rest[: chosen.end()].strip()
                if len(seg) >= MIN_SEG_LEN:
                    return [seg], chosen.end(), True
    return [], 0, False


def _new_rec_session(source="自動回覆"):
    global _rec_seq
    with _rec_lock:
        _rec_seq += 1
        sid = f"{int(time.time() * 1000)}_{_rec_seq}"
        _rec_sessions[sid] = {
            "sid": sid,
            "source": source,
            "created_at": time.time(),
            "last_ts": time.monotonic(),
            "texts": [],
            "pcm": bytearray(),
            "params": {
                "streaming_mode": int(state.get("streaming_mode", 2)),
                "ref_preset": state.get("ref_preset", _FIRST_REF_CFG["key"]),
                "text_lang": state.get("text_lang", "zh"),
                "prompt_lang": state.get("prompt_lang", "ja"),
                "top_k": int(state.get("top_k", 15)),
                "top_p": round(float(state.get("top_p", 1.0)), 2),
                "temperature": round(float(state.get("temperature", 0.85)), 2),
                "repetition_penalty": round(float(state.get("repetition_penalty", 1.35)), 2),
                "speed_factor": round(float(state.get("speed_factor", 1.0)), 2),
                "gpt_model": state.get("gpt_model", ""),
                "sovits_model": state.get("sovits_model", ""),
            },
        }
        _rec_order.append(sid)
        _rec_wake.set()
        return sid


def _rec_append_pcm(sid, pcm_bytes, mode_used=None):
    if not sid or not pcm_bytes:
        return
    with _rec_lock:
        sess = _rec_sessions.get(sid)
        if sess is None:
            return
        if mode_used is not None:
            sess["params"]["streaming_mode"] = int(mode_used)
        rem = MAX_REC_BYTES - len(sess["pcm"])
        if rem > 0:
            chunk = pcm_bytes[: (rem // 2) * 2]
            if chunk:
                sess["pcm"].extend(chunk)
        sess["last_ts"] = time.monotonic()


def _rec_append_text(sid, text, mode_used=None):
    if not sid or not text:
        return
    with _rec_lock:
        sess = _rec_sessions.get(sid)
        if sess is None:
            return
        if mode_used is not None:
            sess["params"]["streaming_mode"] = int(mode_used)
        sess["texts"].append(text)
        sess["last_ts"] = time.monotonic()
        _rec_wake.set()


def _wav_to_pcm16_mono32k(wav_bytes):
    if not wav_bytes:
        return b""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            ch = w.getnchannels()
            sw = w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if sw != 2 or not raw:
            return b""
        if ch > 1:
            arr = np.frombuffer(raw, dtype=np.int16).reshape(-1, ch)
            return arr[:, 0].tobytes()
        even = (len(raw) // 2) * 2
        return raw[:even]
    except Exception:
        return b""


def _write_pcm_wav(path, pcm_bytes, sr=SAMPLE_RATE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    even = (len(pcm_bytes) // 2) * 2
    with wave.open(path, "wb") as wo:
        wo.setnchannels(1)
        wo.setsampwidth(2)
        wo.setframerate(sr)
        wo.writeframes(pcm_bytes[:even])


def _entry_basename(created_at, params):
    ts = time.strftime("%H%M%S", time.localtime(created_at))
    m = int(params.get("streaming_mode", 2))
    k = int(params.get("top_k", 15))
    t = float(params.get("temperature", 0.85))
    r = float(params.get("repetition_penalty", 1.35))
    s = float(params.get("speed_factor", 1.0))
    return f"{ts}_m{m}_k{k}_t{t:.2f}_r{r:.2f}_s{s:.2f}"


def _unique_path(folder, base, ext):
    candidate = os.path.join(folder, f"{base}{ext}")
    if not os.path.exists(candidate):
        return candidate
    idx = 2
    while True:
        candidate = os.path.join(folder, f"{base}_{idx}{ext}")
        if not os.path.exists(candidate):
            return candidate
        idx += 1


def _remove_empty_dirs(root_dir):
    if not os.path.isdir(root_dir):
        return
    for name in os.listdir(root_dir):
        sub = os.path.join(root_dir, name)
        if os.path.isdir(sub):
            try:
                if not os.listdir(sub):
                    os.rmdir(sub)
            except Exception:
                pass


def _save_history_index():
    os.makedirs(REC_HISTORY_DIR, exist_ok=True)
    with _history_lock:
        payload = list(_history_entries)
    tmp = REC_INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, REC_INDEX_FILE)


def _load_history_index():
    global _history_entries
    if not os.path.isfile(REC_INDEX_FILE):
        return
    try:
        with open(REC_INDEX_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            kept = [e for e in data if isinstance(e, dict) and os.path.isfile(e.get("wav_path", ""))]
            with _history_lock:
                _history_entries = kept[-MAX_HISTORY:]
    except Exception:
        pass


def _commit_rec_session(sess):
    pcm = bytes(sess["pcm"])
    if not pcm:
        return None
    created_at = sess["created_at"]
    day_dir = os.path.join(REC_HISTORY_DIR, time.strftime("%Y-%m-%d", time.localtime(created_at)))
    os.makedirs(day_dir, exist_ok=True)
    base = _entry_basename(created_at, sess["params"])
    wav_path = _unique_path(day_dir, base, ".wav")
    _write_pcm_wav(wav_path, pcm, SAMPLE_RATE)

    dur = round((len(pcm) // 2) / SAMPLE_RATE, 2)
    entry = {
        "id": sess["sid"],
        "created_at": created_at,
        "time_str": time.strftime("%H:%M:%S", time.localtime(created_at)),
        "date_str": time.strftime("%Y-%m-%d", time.localtime(created_at)),
        "source": sess["source"],
        "duration": dur,
        "text": "".join(sess["texts"]).strip(),
        "params": sess["params"],
        "wav_path": wav_path,
    }
    with _history_lock:
        _history_entries.append(entry)
        while len(_history_entries) > MAX_HISTORY:
            old = _history_entries.pop(0)
            old_wav = old.get("wav_path", "")
            if old_wav and os.path.isfile(old_wav):
                try:
                    os.remove(old_wav)
                except Exception:
                    pass
    _remove_empty_dirs(REC_HISTORY_DIR)
    _save_history_index()
    try:
        root.after(0, _refresh_history_ui)
    except Exception:
        pass
    return entry


def _flush_ready_sessions(force_all=False):
    to_commit = []
    now = time.monotonic()
    with _rec_lock:
        if not _rec_order:
            return
        # If multiple sessions exist, earlier ones can be flushed as soon as they have audio.
        q_empty = synth_q.empty()
        remaining_order = []
        for i, sid in enumerate(_rec_order):
            sess = _rec_sessions.get(sid)
            if sess is None:
                continue
            is_older = i < len(_rec_order) - 1
            idle = now - sess["last_ts"]
            if force_all or (is_older and idle >= 0.3) or (q_empty and idle >= REC_FLUSH_IDLE):
                _rec_sessions.pop(sid, None)
                if sess["pcm"]:
                    to_commit.append(sess)
            else:
                remaining_order.append(sid)
        _rec_order[:] = remaining_order
    for sess in to_commit:
        try:
            _commit_rec_session(sess)
        except Exception:
            pass


def history_writer():
    while True:
        _rec_wake.wait(timeout=0.5)
        _rec_wake.clear()
        try:
            _flush_ready_sessions(force_all=False)
        except Exception:
            pass


def save_entry_permanently(entry):
    """Copy a history entry's WAV + metadata TXT into 已另存/YYYY-MM-DD/."""
    src_wav = entry.get("wav_path", "")
    if not src_wav or not os.path.isfile(src_wav):
        raise FileNotFoundError("找不到該則音訊檔")
    day_dir = os.path.join(REC_SAVED_DIR, entry.get("date_str") or time.strftime("%Y-%m-%d"))
    os.makedirs(day_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(src_wav))[0]
    dst_wav = _unique_path(day_dir, base, ".wav")
    dst_txt = os.path.splitext(dst_wav)[0] + ".txt"
    shutil.copy2(src_wav, dst_wav)

    p = entry.get("params", {})
    ref_lbl = REF_KEY_TO_LABEL.get(p.get("ref_preset", _FIRST_REF_CFG["key"]), p.get("ref_preset", _FIRST_REF_CFG["key"]))
    meta_lines = [
        f"時間：{entry.get('date_str', '')} {entry.get('time_str', '')}",
        f"來源：{entry.get('source', '')}",
        f"音訊長度：{entry.get('duration', 0):.2f}s (32000Hz mono int16 PCM)",
        f"輸出模式：m{p.get('streaming_mode', 2)}",
        f"參考語氣：{ref_lbl}",
        f"語言：text_lang={p.get('text_lang', '')} | prompt_lang={p.get('prompt_lang', '')}",
        f"參數：top_k={p.get('top_k')} | top_p={p.get('top_p')} | temperature={p.get('temperature')} | repetition_penalty={p.get('repetition_penalty')} | speed_factor={p.get('speed_factor')}",
        f"GPT 模型：{p.get('gpt_model', '')}",
        f"SoVITS 模型：{p.get('sovits_model', '')}",
        "---",
        "台詞：",
        entry.get("text", ""),
        "",
    ]
    with open(dst_txt, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(meta_lines))
    return dst_wav, dst_txt


def clear_auto_history():
    with _history_lock:
        old_items = list(_history_entries)
        _history_entries.clear()
    for e in old_items:
        wp = e.get("wav_path", "")
        if wp and os.path.isfile(wp):
            try:
                os.remove(wp)
            except Exception:
                pass
    _remove_empty_dirs(REC_HISTORY_DIR)
    _save_history_index()
    _refresh_history_ui()


def _enqueue_segment(seg, sid=None):
    try:
        _stop_event.clear()
        synth_q.put({"text": seg, "sid": sid})
    except Exception as e:
        set_status("TTS 錯誤：" + str(e)[:28])


def _stop_playback_now():
    """Immediately abort active TTS synthesis and stop audio output without shutting down server."""
    _stop_event.set()
    for q in (synth_q, play_q):
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break
    try:
        play_q.put_nowait(("close", None))
    except Exception:
        pass
    if sd is not None:
        try:
            sd.stop()
        except Exception:
            pass
    set_status("已停止朗讀")


def set_status(msg):
    try:
        root.after(0, lambda m=msg: status_var.set(m))
    except Exception:
        pass


def warmup_worker():
    """Send one short silent request on startup to warm CUDA kernels & ref cache."""
    set_status("正在預熱 TTS 引擎...")
    try:
        mode = int(state.get("streaming_mode", 2))
        t0 = time.perf_counter()
        if mode in (2, 3):
            synth_stream_to_player("嗯", mode=mode, play=False)
        else:
            synth_non_stream("嗯")
        dt = time.perf_counter() - t0
        set_status(f"預熱完成（{dt:.2f}s），監聽 LM Studio 回覆中...")
    except Exception as e:
        set_status("監聽中（預熱略過：" + str(e)[:20] + "）")


def synth_worker():
    while True:
        item = synth_q.get()
        if isinstance(item, dict):
            seg = item.get("text", "")
            sid = item.get("sid")
        else:
            seg = str(item)
            sid = None
        if not seg or not seg.strip():
            continue
        set_status("合成中：" + seg[:18])
        mode = int(state.get("streaming_mode", 2))
        use_stream = mode in (2, 3) and sd is not None
        if sid is not None:
            with _rec_lock:
                _s = _rec_sessions.get(sid)
                need_pause = bool(_s and len(_s["pcm"]) > 0)
            if need_pause and INTER_SENT_SILENCE_BYTES:
                _rec_append_pcm(sid, INTER_SENT_SILENCE_BYTES, mode_used=mode)
            _rec_append_text(sid, seg, mode_used=mode)
        try:
            if use_stream:
                try:
                    sink = (lambda b, s=sid, m=mode: _rec_append_pcm(s, b, mode_used=m)) if sid else None
                    synth_stream_to_player(seg, mode=mode, play=True, pcm_sink=sink, sid=sid)
                except Exception:
                    # Graceful fallback to non-streaming WAV if streaming fails.
                    wav = synth_non_stream(seg)
                    if wav:
                        trimmed = _trim_wav_silence(wav)
                        if sid is not None:
                            _rec_append_pcm(sid, _wav_to_pcm16_mono32k(trimmed), mode_used=0)
                        play_q.put(("wav", trimmed))
            else:
                wav = synth_non_stream(seg)
                if wav:
                    trimmed = _trim_wav_silence(wav)
                    if sid is not None:
                        _rec_append_pcm(sid, _wav_to_pcm16_mono32k(trimmed), mode_used=0)
                    play_q.put(("wav", trimmed))
        except Exception as e:
            set_status("TTS 錯誤：" + str(e)[:28])


def watcher():
    cur_key, init_txt = latest_reply()
    spoken_len = len(init_txt)
    last_raw = init_txt
    idle_ticks = 0
    first_clause = True
    cur_sid = None

    while True:
        time.sleep(POLL_INTERVAL)
        if os.path.isfile(STOP_TRIGGER_FILE):
            try:
                os.remove(STOP_TRIGGER_FILE)
            except Exception:
                pass
            _stop_playback_now()
        if os.path.isfile(REPLAY_TRIGGER_FILE):
            try:
                os.remove(REPLAY_TRIGGER_FILE)
            except Exception:
                pass
            if _trigger_replay_fn is not None:
                try:
                    root.after(0, _trigger_replay_fn)
                except Exception:
                    pass
        key, txt = latest_reply()
        if not key:
            continue
        if key != cur_key:
            cur_key = key
            spoken_len = 0
            last_raw = ""
            idle_ticks = 0
            first_clause = True
            cur_sid = None
        if txt != last_raw:
            last_raw = txt
            idle_ticks = 0
        else:
            idle_ticks += 1
        if len(txt) < spoken_len:
            spoken_len = 0
            first_clause = True
            cur_sid = None
        rest = txt[spoken_len:]
        if not rest.strip():
            continue

        segs, consumed, emitted = _split_ready_segments(rest, first_clause=first_clause)
        if consumed > 0:
            if cur_sid is None:
                cur_sid = _new_rec_session(source="自動回覆")
            spoken_len += consumed
            if emitted:
                first_clause = False
            for seg in segs:
                set_status("朗讀中：" + seg[:18])
                _enqueue_segment(seg, sid=cur_sid)
        elif idle_ticks >= IDLE_FLUSH_TICKS:
            if cur_sid is None:
                cur_sid = _new_rec_session(source="自動回覆")
            spoken_len = len(txt)
            seg = rest.strip()
            if seg:
                first_clause = False
                set_status("朗讀中：" + seg[:18])
                _enqueue_segment(seg, sid=cur_sid)


def _format_entry_line(entry):
    p = entry.get("params", {})
    preview = entry.get("text", "").replace("\n", " ").strip()
    if len(preview) > 16:
        preview = preview[:16] + "…"
    return (
        f"[{entry.get('time_str', '')}] {entry.get('duration', 0):.1f}s "
        f"m{p.get('streaming_mode', 2)} k{p.get('top_k', 15)} "
        f"t{float(p.get('temperature', 0.85)):.2f} | {preview}"
    )


def _refresh_history_ui():
    if "hist_listbox" not in globals() or hist_listbox is None:
        return
    with _history_lock:
        entries_rev = list(reversed(_history_entries))
    sel_id = None
    cur = hist_listbox.curselection()
    if cur and cur[0] < len(_hist_view_ids):
        sel_id = _hist_view_ids[cur[0]]

    hist_listbox.delete(0, tk.END)
    _hist_view_ids.clear()
    new_sel = None
    for idx, entry in enumerate(entries_rev):
        _hist_view_ids.append(entry["id"])
        hist_listbox.insert(tk.END, _format_entry_line(entry))
        if sel_id and entry["id"] == sel_id:
            new_sel = idx
    hist_title_var.set(f"語音紀錄（{len(entries_rev)} / {MAX_HISTORY}）")
    if new_sel is not None:
        hist_listbox.selection_set(new_sel)
        _on_history_select()
    elif entries_rev:
        hist_listbox.selection_set(0)
        _on_history_select()
    else:
        hist_detail_var.set("尚未有自動紀錄。對話開始朗讀後會自動出現在這裡。")


def _get_selected_entry():
    cur = hist_listbox.curselection()
    if not cur or cur[0] >= len(_hist_view_ids):
        return None
    eid = _hist_view_ids[cur[0]]
    with _history_lock:
        return next((e for e in _history_entries if e.get("id") == eid), None)


def _on_history_select(_event=None):
    entry = _get_selected_entry()
    if not entry:
        return
    p = entry.get("params", {})
    txt = entry.get("text", "").strip()
    if len(txt) > 120:
        txt = txt[:120] + "…"
    hist_detail_var.set(
        f"{entry.get('date_str', '')} {entry.get('time_str', '')}（{entry.get('source', '')}，{entry.get('duration', 0):.2f}s）\n"
        f"m{p.get('streaming_mode', 2)} | k={p.get('top_k')} p={p.get('top_p')} "
        f"temp={p.get('temperature')} rep={p.get('repetition_penalty')} speed={p.get('speed_factor')}\n"
        f"台詞：{txt}"
    )


def _preview_play_entry(_event=None):
    entry = _get_selected_entry()
    if not entry:
        status_var.set("請先在右側清單選取一則語音")
        return
    wav_path = entry.get("wav_path", "")
    if not wav_path or not os.path.isfile(wav_path):
        status_var.set("找不到該則音訊檔")
        return
    set_status(f"試聽紀錄：{entry.get('time_str', '')} ({entry.get('duration', 0):.1f}s)")

    def task():
        try:
            with open(wav_path, "rb") as f:
                wav_bytes = f.read()
            if sd is not None:
                try:
                    sd.stop()
                except Exception:
                    pass
            _play_wav_bytes(wav_bytes)
        except Exception as e:
            set_status("試聽失敗：" + str(e)[:28])

    threading.Thread(target=task, daemon=True).start()


def _save_selected_entry():
    entry = _get_selected_entry()
    if not entry:
        status_var.set("請先在右側清單選取一則語音")
        return
    try:
        dst_wav, _ = save_entry_permanently(entry)
        name = os.path.basename(dst_wav)
        status_var.set(f"已另存：{name}（含同名 .txt）")
    except Exception as e:
        status_var.set("另存失敗：" + str(e)[:28])


def _reveal_selected_entry():
    entry = _get_selected_entry()
    if not entry:
        status_var.set("請先在右側清單選取一則語音")
        return
    wav_path = os.path.normpath(entry.get("wav_path", ""))
    if os.path.isfile(wav_path):
        subprocess.Popen(["explorer", f"/select,{wav_path}"])
    else:
        os.makedirs(REC_ROOT, exist_ok=True)
        os.startfile(REC_ROOT)


def _open_rec_root():
    os.makedirs(REC_ROOT, exist_ok=True)
    os.startfile(REC_ROOT)


def _confirm_clear_history():
    if not _history_entries:
        status_var.set("自動紀錄已經是空的")
        return
    if messagebox.askyesno("清空自動紀錄", "確定清空「自動紀錄」內的最近語音嗎？\n（「已另存」資料夾不會受影響）"):
        clear_auto_history()
        status_var.set("已清空自動紀錄（已另存保留不變）")


def _toggle_history_panel():
    global _history_open
    _history_open = not _history_open
    if _history_open:
        hist_frame.pack(side="left", fill="both", expand=True, padx=(0, 10), pady=10)
        root.geometry("1030x770")
        hist_toggle_btn.config(text="收起紀錄 ◂")
        _refresh_history_ui()
    else:
        hist_frame.pack_forget()
        root.geometry("620x770")
        hist_toggle_btn.config(text="語音紀錄 ▸")


def _build_ui():
    global root, status_var, gpt_var, sovits_var, gpt_map, sovits_map
    global lang_var, prompt_lang_var, stream_var, ref_var, READY
    global hist_frame, hist_listbox, hist_title_var, hist_detail_var, hist_toggle_btn, _hist_view_ids

    load_config()
    _load_history_index()
    _hist_view_ids = []

    root = tk.Tk()
    root.title("LM 語音控制台")
    root.geometry("620x770")

    main_panel = ttk.Frame(root, width=620)
    main_panel.pack(side="left", fill="both", expand=False)
    main_panel.pack_propagate(False)

    gpt_files = scan_models([".ckpt"])
    sovits_files = scan_models([".pth"])
    gpt_map = {os.path.relpath(p, GSV_ROOT).replace("\\", "/"): p for p in gpt_files}
    sovits_map = {os.path.relpath(p, GSV_ROOT).replace("\\", "/"): p for p in sovits_files}

    saved_g = state.get("gpt_model", "")
    init_g = next((k for k in gpt_map if saved_g and saved_g in k), None)
    if init_g is None:
        init_g = next((k for k in gpt_map if DEFAULT_GPT in k), next(iter(gpt_map), ""))
    saved_s = state.get("sovits_model", "")
    init_s = next((k for k in sovits_map if saved_s and saved_s in k), None)
    if init_s is None:
        init_s = next((k for k in sovits_map if DEFAULT_SOVITS in k), next(iter(sovits_map), ""))

    gpt_var = tk.StringVar(value=init_g)
    sovits_var = tk.StringVar(value=init_s)
    init_lang = next((k for k, v in LANG_OPTIONS.items() if v == state.get("text_lang")), "中文 (zh)")
    lang_var = tk.StringVar(value=init_lang)
    init_plang = next((k for k, v in LANG_OPTIONS.items() if v == state.get("prompt_lang")), "自動偵測 (auto)")
    prompt_lang_var = tk.StringVar(value=init_plang)
    init_stream = next(
        (k for k, v in STREAM_OPTIONS.items() if v == int(state.get("streaming_mode", 2))),
        "模式 2：平衡串流（推薦）",
    )
    stream_var = tk.StringVar(value=init_stream)
    init_ref = REF_KEY_TO_LABEL.get(state.get("ref_preset", _FIRST_REF_CFG["key"]), next(iter(REF_PRESETS)))
    ref_var = tk.StringVar(value=init_ref)
    status_var = tk.StringVar(value="監聽 LM Studio 回覆中...")

    ttk.Label(main_panel, text="GPT 權重 (.ckpt)：").pack(anchor="w", padx=12, pady=(10, 0))
    gpt_cb = ttk.Combobox(main_panel, textvariable=gpt_var, values=list(gpt_map.keys()), state="readonly", width=84)
    gpt_cb.pack(padx=12, pady=2)

    ttk.Label(main_panel, text="SoVITS 權重 (.pth)：").pack(anchor="w", padx=12, pady=(6, 0))
    sovits_cb = ttk.Combobox(main_panel, textvariable=sovits_var, values=list(sovits_map.keys()), state="readonly", width=84)
    sovits_cb.pack(padx=12, pady=2)

    row_lang = ttk.Frame(main_panel)
    row_lang.pack(fill="x", padx=12, pady=(6, 0))

    col1 = ttk.Frame(row_lang)
    col1.pack(side="left", padx=(0, 12))
    ttk.Label(col1, text="朗讀語言 (text_lang)：").pack(anchor="w")
    cb_lang = ttk.Combobox(col1, textvariable=lang_var, values=list(LANG_OPTIONS.keys()), state="readonly", width=26)
    cb_lang.pack(pady=2)

    def on_lang(_event):
        state["text_lang"] = LANG_OPTIONS.get(lang_var.get(), "zh")
        save_config()
        status_var.set(f"已切換朗讀語言：{state['text_lang']}")

    cb_lang.bind("<<ComboboxSelected>>", on_lang)

    col2 = ttk.Frame(row_lang)
    col2.pack(side="left")
    ttk.Label(col2, text="參考音訊語言 (prompt_lang)：").pack(anchor="w")
    cb_plang = ttk.Combobox(
        col2, textvariable=prompt_lang_var, values=list(LANG_OPTIONS.keys()), state="readonly", width=26
    )
    cb_plang.pack(pady=2)

    def on_prompt_lang(_event):
        state["prompt_lang"] = LANG_OPTIONS.get(prompt_lang_var.get(), "ja")
        save_config()
        status_var.set(f"已切換參考語言：{state['prompt_lang']}")

    cb_plang.bind("<<ComboboxSelected>>", on_prompt_lang)

    row_mode = ttk.Frame(main_panel)
    row_mode.pack(fill="x", padx=12, pady=(6, 0))

    mcol1 = ttk.Frame(row_mode)
    mcol1.pack(side="left", padx=(0, 12))
    ttk.Label(mcol1, text="輸出模式（串流 / 原版）：").pack(anchor="w")
    cb_stream = ttk.Combobox(
        mcol1, textvariable=stream_var, values=list(STREAM_OPTIONS.keys()), state="readonly", width=26
    )
    cb_stream.pack(pady=2)

    def on_stream(_event):
        mode = STREAM_OPTIONS.get(stream_var.get(), 2)
        state["streaming_mode"] = mode
        save_config()
        label = stream_var.get()
        status_var.set(f"已切換輸出模式：{label}")

    cb_stream.bind("<<ComboboxSelected>>", on_stream)

    mcol2 = ttk.Frame(row_mode)
    mcol2.pack(side="left")
    ttk.Label(mcol2, text="參考語氣（聲音表情）：").pack(anchor="w")
    ref_row = ttk.Frame(mcol2)
    ref_row.pack(fill="x", pady=2)
    cb_ref = ttk.Combobox(
        ref_row, textvariable=ref_var, values=list(REF_PRESETS.keys()), state="readonly", width=23
    )
    cb_ref.pack(side="left")

    def on_ref(_event):
        lbl = ref_var.get()
        cfg = REF_PRESETS.get(lbl)
        if cfg:
            state["ref_preset"] = cfg["key"]
            save_config()
            status_var.set(f"已切換參考語氣：{lbl}")

    cb_ref.bind("<<ComboboxSelected>>", on_ref)

    def open_import_ref():
        dlg = tk.Toplevel(root)
        dlg.title("匯入參考音訊 (.wav)")
        dlg.geometry("520x235")
        dlg.resizable(False, False)
        dlg.transient(root)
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
                    name_var.set(os.path.splitext(os.path.basename(p))[0][:20])

        def do_import_ref():
            src = wav_var.get().strip()
            lbl = name_var.get().strip()
            rtxt = txt_var.get().strip()
            if not src or not os.path.isfile(src):
                messagebox.showerror("錯誤", "請先選擇有效的 .wav 參考音訊檔。", parent=dlg)
                return
            if not lbl:
                lbl = os.path.splitext(os.path.basename(src))[0][:20]
            try:
                os.makedirs(REF_DIR, exist_ok=True)
                dst = os.path.join(REF_DIR, os.path.basename(src))
                if os.path.abspath(src) != os.path.abspath(dst):
                    shutil.copy2(src, dst)
                key = f"custom_{int(time.time())}"
                cfg = {"key": key, "wav": dst, "text": rtxt, "aux": []}
                REF_PRESETS[lbl] = cfg
                REF_KEY_TO_LABEL[key] = lbl
                _save_ref_preset_to_config(lbl, cfg)
                cb_ref.configure(values=list(REF_PRESETS.keys()))
                ref_var.set(lbl)
                state["ref_preset"] = key
                save_config()
                status_var.set(f"已匯入並套用參考語氣：{lbl}")
                dlg.destroy()
            except Exception as e:
                messagebox.showerror("匯入失敗", str(e), parent=dlg)

        pad = ttk.Frame(dlg, padding=12)
        pad.pack(fill="both", expand=True)
        ttk.Label(pad, text="① 參考音訊檔 (.wav，建議 4-7 秒乾淨人聲)：").pack(anchor="w")
        r1 = ttk.Frame(pad)
        r1.pack(fill="x", pady=(2, 8))
        ttk.Entry(r1, textvariable=wav_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(r1, text="選擇 .wav…", command=pick_wav, width=11).pack(side="left", padx=(6, 0))

        ttk.Label(pad, text="② 語氣名稱（顯示在下拉選單）：").pack(anchor="w")
        ttk.Entry(pad, textvariable=name_var).pack(fill="x", pady=(2, 8))

        ttk.Label(pad, text="③ 參考音訊對應台詞（準確台詞可大幅減少亂碼）：").pack(anchor="w")
        ttk.Entry(pad, textvariable=txt_var).pack(fill="x", pady=(2, 10))

        r_btn = ttk.Frame(pad)
        r_btn.pack(fill="x")
        ttk.Button(r_btn, text="匯入並套用", command=do_import_ref).pack(side="left")
        ttk.Button(r_btn, text="開啟參考目錄", command=lambda: os.startfile(REF_DIR) if os.path.isdir(REF_DIR) else None).pack(side="left", padx=8)
        ttk.Button(r_btn, text="取消", command=dlg.destroy).pack(side="right")

    ttk.Button(ref_row, text="匯入參考音", command=open_import_ref, width=10).pack(side="left", padx=(6, 0))

    def add_slider(label, desc, key, lo, hi, step, init, is_int=False):
        fr = ttk.Frame(main_panel)
        fr.pack(fill="x", padx=12, pady=(6, 0))
        ttk.Label(fr, text=label).pack(anchor="w")
        ttk.Label(fr, text=desc, foreground="#666666").pack(anchor="w")
        row = ttk.Frame(fr)
        row.pack(fill="x")
        val_var = tk.StringVar(value=str(int(init)) if is_int else f"{float(init):.2f}")

        def on_move(val):
            v = int(round(float(val))) if is_int else round(float(val), 2)
            state[key] = v
            val_var.set(str(v) if is_int else f"{v:.2f}")
            if READY:
                save_config()

        def apply_entry(_event=None):
            try:
                v = float(val_var.get().strip())
            except Exception:
                v = state[key]
            v = max(lo, min(hi, v))
            v = int(round(v)) if is_int else round(v, 2)
            state[key] = v
            scale.set(v)
            val_var.set(str(v) if is_int else f"{v:.2f}")
            if READY:
                save_config()

        scale = tk.Scale(
            row,
            from_=lo,
            to=hi,
            resolution=step,
            orient="horizontal",
            showvalue=False,
            length=500,
            command=on_move,
        )
        scale.set(init)
        scale.pack(side="left", fill="x", expand=True)
        ent = ttk.Entry(row, textvariable=val_var, width=8)
        ent.pack(side="left", padx=(8, 0))
        ent.bind("<Return>", apply_entry)
        ent.bind("<FocusOut>", apply_entry)

    add_slider(
        "top_k",
        "只從機率最高的前 K 個語音 token 裡挑；越低越穩、越高變化越多",
        "top_k",
        1,
        200,
        1,
        state["top_k"],
        is_int=True,
    )
    add_slider(
        "top_p",
        "核採樣累積機率門檻；調低可濾掉怪音與雜音，1.00 為不裁切",
        "top_p",
        0.01,
        1.0,
        0.01,
        state["top_p"],
    )
    add_slider(
        "temperature",
        "語氣起伏與隨機度；越低越平穩貼近原聲，越高越活潑但易飄音",
        "temperature",
        0.01,
        2.0,
        0.01,
        state["temperature"],
    )
    add_slider(
        "repetition_penalty",
        "重複懲罰；調高可減少卡字、鬼打牆或拖長音（預設 1.35）",
        "repetition_penalty",
        1.0,
        2.5,
        0.01,
        state["repetition_penalty"],
    )
    add_slider(
        "speed_factor",
        "整體語速倍率；小於 1.00 放慢、大於 1.00 加快",
        "speed_factor",
        0.3,
        2.0,
        0.01,
        state["speed_factor"],
    )

    def apply_models():
        g_key = gpt_var.get()
        s_key = sovits_var.get()
        g_path = gpt_map.get(g_key, "")
        s_path = sovits_map.get(s_key, "")
        if not g_path or not s_path:
            status_var.set("找不到選取的權重檔")
            return
        state["gpt_model"] = g_key
        state["sovits_model"] = s_key
        save_config()
        ts = time.strftime("%H:%M:%S")
        status_var.set(f"[{ts}] 已寫入 tts_params.txt，正在重新套用模型與刷新...")

        def task():
            try:
                reset_http_conn()
                urllib.request.urlopen(
                    f"{BASE_URL}/set_gpt_weights?weights_path={urllib.parse.quote(g_path)}", timeout=60
                ).read()
                urllib.request.urlopen(
                    f"{BASE_URL}/set_sovits_weights?weights_path={urllib.parse.quote(s_path)}", timeout=60
                ).read()
                t2 = time.strftime("%H:%M:%S")
                set_status(f"[{t2}] 模型已套用完成")
            except Exception as e:
                set_status("套用模型失敗：" + str(e)[:28])

        threading.Thread(target=task, daemon=True).start()

    def replay_latest():
        _, txt = latest_reply()
        txt = (txt or "").strip()
        if not txt:
            ts = time.strftime("%H:%M:%S")
            status_var.set(f"[{ts}] 找不到上一則模型回覆可重新朗讀")
            return
        raw_segs = [s.strip() for s in _RE_SENT_SPLIT.split(txt) if s.strip()]
        segs = _merge_short_segments(raw_segs, min_len=MIN_SEG_LEN)
        ts = time.strftime("%H:%M:%S")
        status_var.set(f"[{ts}] 重新朗讀上一則回覆（合併為 {len(segs)} 句，temp={state['temperature']:.2f}）...")
        sid = _new_rec_session(source="重新朗讀")

        def task():
            try:
                for seg in segs:
                    _enqueue_segment(seg, sid=sid)
                t2 = time.strftime("%H:%M:%S")
                set_status(f"[{t2}] 重新朗讀已送出完成（temp={state['temperature']:.2f}）")
            except Exception as e:
                set_status("TTS 錯誤：" + str(e)[:28])

        threading.Thread(target=task, daemon=True).start()

    global _trigger_replay_fn
    _trigger_replay_fn = replay_latest

    def _rescan_weights(select_gpt=None, select_sovits=None):
        global gpt_map, sovits_map
        gpt_files_new = scan_models([".ckpt"])
        sovits_files_new = scan_models([".pth"])
        gpt_map = {os.path.relpath(p, GSV_ROOT).replace("\\", "/"): p for p in gpt_files_new}
        sovits_map = {os.path.relpath(p, GSV_ROOT).replace("\\", "/"): p for p in sovits_files_new}
        gpt_cb.configure(values=list(gpt_map.keys()))
        sovits_cb.configure(values=list(sovits_map.keys()))
        if select_gpt and select_gpt in gpt_map:
            gpt_var.set(select_gpt)
        if select_sovits and select_sovits in sovits_map:
            sovits_var.set(select_sovits)

    def open_import_weights():
        dlg = tk.Toplevel(root)
        dlg.title("匯入權重（GPT / SoVITS 分開選擇）")
        dlg.geometry("540x230")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()

        gpt_src_var = tk.StringVar(value="")
        sovits_src_var = tk.StringVar(value="")

        def pick_gpt():
            p = filedialog.askopenfilename(
                parent=dlg,
                title="選擇 GPT 權重檔 (.ckpt)",
                filetypes=[("GPT 權重 (*.ckpt)", "*.ckpt"), ("所有檔案", "*.*")],
            )
            if p:
                gpt_src_var.set(p)

        def pick_sovits():
            p = filedialog.askopenfilename(
                parent=dlg,
                title="選擇 SoVITS 權重檔 (.pth)",
                filetypes=[("SoVITS 權重 (*.pth)", "*.pth"), ("所有檔案", "*.*")],
            )
            if p:
                sovits_src_var.set(p)

        def do_import():
            gp = gpt_src_var.get().strip()
            sp = sovits_src_var.get().strip()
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
                    dst_dir = os.path.join(GSV_ROOT, GPT_WEIGHT_SUBDIR)
                    os.makedirs(dst_dir, exist_ok=True)
                    dst = os.path.join(dst_dir, os.path.basename(gp))
                    if os.path.abspath(gp) != os.path.abspath(dst):
                        shutil.copy2(gp, dst)
                    sel_g = os.path.relpath(dst, GSV_ROOT).replace("\\", "/")
                    imported.append(f"GPT: {os.path.basename(dst)}")
                if sp:
                    if not sp.lower().endswith(".pth") or not os.path.isfile(sp):
                        messagebox.showerror("格式錯誤", "SoVITS 權重必須是有效的 .pth 檔案。", parent=dlg)
                        return
                    dst_dir = os.path.join(GSV_ROOT, SOVITS_WEIGHT_SUBDIR)
                    os.makedirs(dst_dir, exist_ok=True)
                    dst = os.path.join(dst_dir, os.path.basename(sp))
                    if os.path.abspath(sp) != os.path.abspath(dst):
                        shutil.copy2(sp, dst)
                    sel_s = os.path.relpath(dst, GSV_ROOT).replace("\\", "/")
                    imported.append(f"SoVITS: {os.path.basename(dst)}")
                _rescan_weights(select_gpt=sel_g, select_sovits=sel_s)
                status_var.set("已匯入 " + " / ".join(imported) + "（按「套用模型」生效）")
                dlg.destroy()
            except Exception as e:
                messagebox.showerror("匯入失敗", str(e), parent=dlg)

        def do_rescan():
            _rescan_weights()
            status_var.set(f"已重新掃描權重（GPT: {len(gpt_map)} / SoVITS: {len(sovits_map)}）")

        pad = ttk.Frame(dlg, padding=12)
        pad.pack(fill="both", expand=True)

        ttk.Label(pad, text="① GPT 權重檔 (.ckpt) — 單獨選擇：").pack(anchor="w")
        r1 = ttk.Frame(pad)
        r1.pack(fill="x", pady=(2, 10))
        ttk.Entry(r1, textvariable=gpt_src_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(r1, text="選擇 .ckpt…", command=pick_gpt, width=12).pack(side="left", padx=(6, 0))

        ttk.Label(pad, text="② SoVITS 權重檔 (.pth) — 單獨選擇：").pack(anchor="w")
        r2 = ttk.Frame(pad)
        r2.pack(fill="x", pady=(2, 12))
        ttk.Entry(r2, textvariable=sovits_src_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(r2, text="選擇 .pth…", command=pick_sovits, width=12).pack(side="left", padx=(6, 0))

        r3 = ttk.Frame(pad)
        r3.pack(fill="x", pady=(6, 0))
        ttk.Button(r3, text="匯入並刷新", command=do_import).pack(side="left")
        ttk.Button(r3, text="重新掃描清單", command=do_rescan).pack(side="left", padx=8)
        ttk.Button(r3, text="開啟權重目錄", command=lambda: os.startfile(GSV_ROOT)).pack(side="left")
        ttk.Button(r3, text="取消", command=dlg.destroy).pack(side="right")

    btn_row = ttk.Frame(main_panel)
    btn_row.pack(fill="x", padx=12, pady=(12, 0))
    ttk.Button(btn_row, text="套用模型", command=apply_models).pack(side="left")
    ttk.Button(btn_row, text="匯入權重", command=open_import_weights).pack(side="left", padx=(8, 0))
    ttk.Button(btn_row, text="重新朗讀", command=replay_latest).pack(side="left", padx=8)
    hist_toggle_btn = ttk.Button(btn_row, text="語音紀錄 ▸", command=_toggle_history_panel)
    hist_toggle_btn.pack(side="right")

    ttk.Label(main_panel, textvariable=status_var, foreground="#0066cc").pack(anchor="w", padx=12, pady=(10, 0))

    # Collapsible right sidebar (LM Studio style)
    hist_frame = ttk.LabelFrame(root, text="歷史語音側欄", padding=8)
    hist_title_var = tk.StringVar(value=f"語音紀錄（0 / {MAX_HISTORY}）")
    hist_detail_var = tk.StringVar(value="尚未有自動紀錄。對話開始朗讀後會自動出現在這裡。")

    h_top = ttk.Frame(hist_frame)
    h_top.pack(fill="x", pady=(0, 6))
    ttk.Label(h_top, textvariable=hist_title_var).pack(side="left")
    ttk.Button(h_top, text="清空紀錄", command=_confirm_clear_history, width=8).pack(side="right")
    ttk.Button(h_top, text="開啟資料夾", command=_open_rec_root, width=10).pack(side="right", padx=(0, 6))

    h_list_wrap = ttk.Frame(hist_frame)
    h_list_wrap.pack(fill="both", expand=True)
    h_scroll = ttk.Scrollbar(h_list_wrap, orient="vertical")
    hist_listbox = tk.Listbox(
        h_list_wrap,
        yscrollcommand=h_scroll.set,
        activestyle="none",
        font=("Consolas", 9),
        selectmode="browse",
    )
    h_scroll.config(command=hist_listbox.yview)
    hist_listbox.pack(side="left", fill="both", expand=True)
    h_scroll.pack(side="right", fill="y")
    hist_listbox.bind("<<ListboxSelect>>", _on_history_select)
    hist_listbox.bind("<Double-Button-1>", _preview_play_entry)

    detail_lbl = ttk.Label(
        hist_frame,
        textvariable=hist_detail_var,
        foreground="#444444",
        wraplength=365,
        justify="left",
    )
    detail_lbl.pack(fill="x", pady=(8, 8))

    h_btns = ttk.Frame(hist_frame)
    h_btns.pack(fill="x")
    ttk.Button(h_btns, text="▶ 播放", command=_preview_play_entry).pack(side="left")
    ttk.Button(h_btns, text="另存 (.wav+.txt)", command=_save_selected_entry).pack(side="left", padx=6)
    ttk.Button(h_btns, text="開啟位置", command=_reveal_selected_entry).pack(side="left")

    READY = True


def main():
    _build_ui()
    threading.Thread(target=player, daemon=True).start()
    threading.Thread(target=synth_worker, daemon=True).start()
    threading.Thread(target=history_writer, daemon=True).start()
    threading.Thread(target=warmup_worker, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    root.mainloop()


if __name__ == "__main__":
    main()
