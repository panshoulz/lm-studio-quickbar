import difflib
import glob
import http.client
import io
import json
import os
import queue
import re
import shutil
import socket
import threading
import time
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
def _reload_ref_presets():
    global REF_PRESETS, REF_KEY_TO_LABEL, _FIRST_REF_CFG, REF_WAV, REF_TEXT
    cfg_data = _load_app_config()
    raw = cfg_data.get("ref_presets") or {}
    loaded = {}
    for lbl, pcfg in raw.items():
        if isinstance(pcfg, dict):
            loaded[lbl] = {
                "key": str(pcfg.get("key", lbl)),
                "wav": os.path.expandvars(str(pcfg.get("wav", ""))),
                "text": str(pcfg.get("text", "")),
                "aux": [os.path.expandvars(str(a)) for a in (pcfg.get("aux") or [])],
            }
    if not loaded:
        loaded = {
            "Default": {
                "key": "default",
                "wav": os.path.join(REF_DIR, "sample_5s.wav"),
                "text": "",
                "aux": [],
            }
        }
    REF_PRESETS = loaded
    REF_KEY_TO_LABEL = {v["key"]: k for k, v in REF_PRESETS.items()}
    _FIRST_REF_CFG = next(iter(REF_PRESETS.values()))
    REF_WAV = _FIRST_REF_CFG["wav"]
    REF_TEXT = _FIRST_REF_CFG["text"]


REF_PRESETS = {}
REF_KEY_TO_LABEL = {}
_FIRST_REF_CFG = {"key": "default", "wav": "", "text": "", "aux": []}
REF_WAV = ""
REF_TEXT = ""
_reload_ref_presets()

MIN_SEG_LEN = 8
INTER_SENT_PAUSE_MS = 180
INTER_SENT_SILENCE_BYTES = bytes(int(SAMPLE_RATE * INTER_SENT_PAUSE_MS / 1000) * 2)

DEFAULT_GPT = ""
DEFAULT_SOVITS = ""

PARAMS_FILE = os.path.join(APP_DIR, "tts_params.txt")
_params_mtime_ns = 0
_tts_cfg_mtime_ns = 0
REPLAY_TRIGGER_FILE = os.path.join(APP_DIR, ".replay_trigger")
STOP_TRIGGER_FILE = os.path.join(APP_DIR, ".stop_trigger")
_stop_event = threading.Event()

REC_ROOT = os.path.join(APP_DIR, "voice_history")
REC_HISTORY_DIR = os.path.join(REC_ROOT, "auto")
REC_SAVED_DIR = os.path.join(REC_ROOT, "saved")
REC_INDEX_FILE = os.path.join(REC_HISTORY_DIR, "index.json")
MAX_HISTORY = 30
MAX_REC_BYTES = SAMPLE_RATE * 2 * 120  # 120s mono int16 PCM cap
REC_FLUSH_IDLE = 5.0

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
    "top_k": 12,
    "top_p": 0.85,
    "temperature": 0.65,
    "repetition_penalty": 1.45,
    "speed_factor": 1.0,
    "streaming_mode": 2,
    "min_chunk_length": 16,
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
_RE_ELLIPSIS = re.compile(r"[…⋯]+|\.{2,}")
_RE_MULTI_COMMA = re.compile(r"[，,]{2,}")
_RE_PUNCT_COMBO = re.compile(r"[，,]([。！？!?])")
_RE_PUNCT_TRAIL = re.compile(r"([。！？!?])[，,]+")
_RE_LEAD_HESITATE = re.compile(r"^([嗯唔呃額])[，,、]+")
_RE_MODEL_NUM = re.compile(r"(?<=[A-Za-z])(\s*)(\d{4})(?=\s|$|[A-Za-z])")
_RE_ZH_WS = re.compile(r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+|\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])")
_RE_MULTI_SPACE = re.compile(r" {2,}")
_RE_WS = re.compile(r"\s+")
_RE_THINK = re.compile(r"<think>.*?</think>", flags=re.S)
_RE_THINK_UNCLOSED = re.compile(r"<think>.*$", flags=re.S)
_RE_CODE_BLOCK = re.compile(r"```.*?```", flags=re.S)
_RE_CODE_UNCLOSED = re.compile(r"```.*$", flags=re.S)
_RE_DEDUP_STRIP = re.compile(r"[\s，。！？、；：,.!?;:~～…「」『』（）()【】\[\]\"'‘’“”—\-]+")
_RE_TOOL_LINE = re.compile(r"(?m)^\s*(?:>\s*)?[*_`~\s]*/[a-zA-Z0-9_\-]+[^\n]*$")
_RE_HR_LINE = re.compile(r"(?m)^\s*[-*_]{3,}\s*$")
_RE_MD_HEADING = re.compile(r"(?m)^\s*#{1,6}\s*")
_RE_MD_QUOTE = re.compile(r"(?m)^\s*>\s*")
_RE_MD_INLINE = re.compile(r"[`*_]+")
_RE_BOX_DRAW = re.compile(r"[├└│─┌┐┘┤┬┴┼]+")
_RE_SENT_END = re.compile(r"[。！？!?\n]")
_RE_SENT_SPLIT = re.compile(r"(?<=[。！？!?])|\n+")
_RE_CLAUSE_END = re.compile(r"[，、；：,;:]")
MAX_SEG_LEN = 65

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
    """Remove code/terminal blocks (including unclosed streaming tails), /tool command lines, and Markdown noise."""
    t = _RE_THINK.sub("", str(text or ""))
    t = _RE_THINK_UNCLOSED.sub("", t)
    t = _RE_CODE_BLOCK.sub("\n", t)
    t = _RE_CODE_UNCLOSED.sub("\n", t)
    t = _RE_TOOL_LINE.sub("", t)
    t = _RE_HR_LINE.sub("", t)
    t = _RE_MD_HEADING.sub("", t)
    t = _RE_MD_QUOTE.sub("", t)
    t = _RE_BOX_DRAW.sub("", t)
    t = _RE_MD_INLINE.sub("", t)
    return t.strip()


def _norm_for_dedup(text):
    return _RE_DEDUP_STRIP.sub("", _strip_non_speech(text)).lower()


def _dedup_segments(segs, seen_norm, max_seen=40, sim_thresh=0.75, min_sim_len=7):
    """Drop exact or near-duplicate rewritten segments within the same reply."""
    kept = []
    for seg in segs:
        s = (seg or "").strip()
        if not s:
            continue
        norm = _norm_for_dedup(s)
        if not norm:
            continue
        is_dup = False
        for prev in seen_norm:
            if norm == prev:
                is_dup = True
                break
            if len(norm) >= min_sim_len and len(prev) >= min_sim_len:
                if difflib.SequenceMatcher(None, norm, prev).ratio() >= sim_thresh:
                    is_dup = True
                    break
        if not is_dup:
            kept.append(s)
            seen_norm.append(norm)
            if len(seen_norm) > max_seen:
                del seen_norm[:-max_seen]
    return kept


def _clean_zh_tts(text):
    text = _strip_non_speech(text).translate(_F2H)
    text = _RE_RANGE.sub("到", text)
    text = _RE_ELLIPSIS.sub("，", text)
    text = _RE_TILDE.sub("，", text)
    text = _RE_BULLET.sub("", text)
    text = text.replace("——", "，").replace("—", "，").replace("/", "或")
    text = _RE_PCT.sub(lambda m: "百分之" + m.group(1), text)
    text = _RE_NEG.sub("負", text)
    text = _RE_YEAR.sub(lambda m: "".join(_CN_DIG_F[int(c)] for c in m.group(1)), text)
    text = _RE_MODEL_NUM.sub(
        lambda m: m.group(1) + "".join(_CN_DIG_F[int(c)] for c in m.group(2)),
        text,
    )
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
    text = _RE_MULTI_COMMA.sub("，", text)
    text = _RE_PUNCT_COMBO.sub(r"\1", text)
    text = _RE_PUNCT_TRAIL.sub(r"\1", text)
    text = _RE_ZH_WS.sub("", text)
    text = _RE_MULTI_SPACE.sub(" ", text).strip(" \t\r\n，,")
    text = _RE_LEAD_HESITATE.sub("", text).strip(" \t\r\n，,")
    return text


def load_config():
    global _params_mtime_ns
    if not os.path.isfile(PARAMS_FILE):
        return
    try:
        _params_mtime_ns = os.stat(PARAMS_FILE).st_mtime_ns
        with open(PARAMS_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return
    for line in lines:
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
    global _params_mtime_ns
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
    try:
        _params_mtime_ns = os.stat(PARAMS_FILE).st_mtime_ns
    except OSError:
        pass


def _reload_config_if_changed():
    """Hot-reload tts_config.json (ref presets) and tts_params.txt whenever QuickBar updates them."""
    global _tts_cfg_mtime_ns
    if os.path.isfile(TTS_CONFIG_FILE):
        try:
            cmt = os.stat(TTS_CONFIG_FILE).st_mtime_ns
            if cmt != _tts_cfg_mtime_ns:
                _tts_cfg_mtime_ns = cmt
                _reload_ref_presets()
        except OSError:
            pass
    if not os.path.isfile(PARAMS_FILE):
        return
    try:
        mt = os.stat(PARAMS_FILE).st_mtime_ns
    except OSError:
        return
    if mt != _params_mtime_ns:
        load_config()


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
        payload["overlap_length"] = 2
    return json.dumps(payload).encode("utf-8")


def _enable_nodelay(sock):
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass


class _StreamSilenceTrimmer:
    """Real-time frame-level silence trimmer for PCM16 mono streams.

    Drops leading silence (keeping 40ms pre-roll so soft initial consonants are never
    swallowed) and caps mid/trailing silent gaps at max_sil_ms.
    """

    def __init__(self, sr=SAMPLE_RATE, thresh=180, max_sil_ms=280, frame_ms=10, preroll_ms=40):
        self.sr = sr
        self.thresh = thresh
        self.frame_samples = max(1, int(sr * frame_ms / 1000))
        self.frame_bytes = self.frame_samples * 2
        self.max_sil_frames = max(1, int(round(max_sil_ms / frame_ms)))
        self.max_preroll_frames = max(1, int(round(preroll_ms / frame_ms)))
        self.rem = b""
        self.started = False
        self.preroll_frames = []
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
                    if self.preroll_frames:
                        out.extend(self.preroll_frames)
                        self.preroll_frames.clear()
                    out.append(fb)
                    self.sil_run = 0
                else:
                    self.preroll_frames.append(fb)
                    if len(self.preroll_frames) > self.max_preroll_frames:
                        self.preroll_frames.pop(0)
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
    return _RE_WS.sub(" ", _strip_non_speech(t)).strip()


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
    trimmer = _StreamSilenceTrimmer(sr=SAMPLE_RATE, thresh=180, max_sil_ms=280, frame_ms=10, preroll_ms=40)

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
    sel_idx = msgs[-1].get("currentlySelected")
    if isinstance(sel_idx, int) and 0 <= sel_idx < len(vers):
        v = vers[sel_idx]
    else:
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
                    t_part = c.get("text", "")
                    if t_part:
                        parts.append(t_part)
    txt = _strip_non_speech("\n".join(parts))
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


def _split_overlong_segment(seg, max_len=MAX_SEG_LEN):
    """Split an overlong punctuation-free segment at commas/spaces so cut0 never swallows text."""
    s = (seg or "").strip()
    if len(s) <= max_len:
        return [s] if s else []
    out = []
    while len(s) > max_len:
        cut = -1
        for m in _RE_CLAUSE_END.finditer(s, 12, max_len + 1):
            cut = m.end()
        if cut < 0:
            sp = s.rfind(" ", 12, max_len + 1)
            if sp > 0:
                cut = sp + 1
        if cut < 0:
            cut = max_len
        head = s[:cut].strip()
        if head:
            out.append(head)
        s = s[cut:].strip()
    if s:
        out.append(s)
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
        raw_segs = []
        for piece in _RE_SENT_SPLIT.split(chunk):
            piece = (piece or "").strip()
            if piece:
                raw_segs.extend(_split_overlong_segment(piece))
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


def _ensure_rec_session(sid, source="自動回覆"):
    """Return sid if still active in _rec_sessions; otherwise open a fresh session (prevents post-MCP drop)."""
    if sid is not None:
        with _rec_lock:
            if sid in _rec_sessions:
                return sid
    return _new_rec_session(source=source)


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
    pass


def _apply_saved_weights_to_api():
    """Ensure api_v2 has the exact GPT/SoVITS weights configured in tts_params.txt."""
    g_rel = str(state.get("gpt_model", "") or "").strip()
    s_rel = str(state.get("sovits_model", "") or "").strip()
    if g_rel:
        g_full = g_rel if os.path.isabs(g_rel) else os.path.join(GSV_ROOT, g_rel)
        if os.path.isfile(g_full):
            urllib.request.urlopen(
                f"{BASE_URL}/set_gpt_weights?weights_path={urllib.parse.quote(g_full.replace(chr(92), '/'))}",
                timeout=60,
            ).read()
    if s_rel:
        s_full = s_rel if os.path.isabs(s_rel) else os.path.join(GSV_ROOT, s_rel)
        if os.path.isfile(s_full):
            urllib.request.urlopen(
                f"{BASE_URL}/set_sovits_weights?weights_path={urllib.parse.quote(s_full.replace(chr(92), '/'))}",
                timeout=60,
            ).read()


def warmup_worker():
    """Sync configured weights and send one short silent request on startup to warm CUDA kernels."""
    try:
        reset_http_conn()
        _apply_saved_weights_to_api()
        mode = int(state.get("streaming_mode", 2))
        if mode in (2, 3):
            synth_stream_to_player("嗯", mode=mode, play=False)
        else:
            synth_non_stream("嗯")
    except Exception:
        pass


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
    seen_norm = []

    while True:
        time.sleep(POLL_INTERVAL)
        _reload_config_if_changed()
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
            replay_latest()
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
            seen_norm = []
        if txt != last_raw:
            last_raw = txt
            idle_ticks = 0
        else:
            idle_ticks += 1
        # Never reset spoken_len to 0 mid-reply when streaming filters shrink text.
        if len(txt) < spoken_len:
            spoken_len = len(txt)
        rest = txt[spoken_len:]
        if not rest.strip():
            continue

        segs, consumed, emitted = _split_ready_segments(rest, first_clause=first_clause)
        if consumed > 0:
            spoken_len += consumed
            if emitted:
                first_clause = False
            segs = _dedup_segments(segs, seen_norm)
            if segs:
                cur_sid = _ensure_rec_session(cur_sid, source="自動回覆")
                for seg in segs:
                    _enqueue_segment(seg, sid=cur_sid)
        elif idle_ticks >= IDLE_FLUSH_TICKS:
            spoken_len = len(txt)
            seg = rest.strip()
            if seg:
                first_clause = False
                segs = _dedup_segments(_split_overlong_segment(seg), seen_norm)
                if segs:
                    cur_sid = _ensure_rec_session(cur_sid, source="自動回覆")
                    for s in segs:
                        _enqueue_segment(s, sid=cur_sid)


def replay_latest():
    """Stop current playback and cleanly replay the latest assistant reply."""
    _, txt = latest_reply()
    txt = (txt or "").strip()
    if not txt:
        return
    _stop_playback_now()
    raw_segs = []
    for piece in _RE_SENT_SPLIT.split(txt):
        piece = (piece or "").strip()
        if piece:
            raw_segs.extend(_split_overlong_segment(piece))
    merged = _merge_short_segments(raw_segs, min_len=MIN_SEG_LEN)
    segs = _dedup_segments(merged, [])
    if not segs:
        return
    sid = _new_rec_session(source="重新朗讀")

    def task():
        try:
            for seg in segs:
                _enqueue_segment(seg, sid=sid)
        except Exception:
            pass

    threading.Thread(target=task, daemon=True).start()


def main():
    global READY, _tts_cfg_mtime_ns
    if os.path.isfile(TTS_CONFIG_FILE):
        try:
            _tts_cfg_mtime_ns = os.stat(TTS_CONFIG_FILE).st_mtime_ns
        except OSError:
            pass
    _reload_ref_presets()
    load_config()
    _load_history_index()
    READY = True
    threading.Thread(target=player, daemon=True).start()
    threading.Thread(target=synth_worker, daemon=True).start()
    threading.Thread(target=history_writer, daemon=True).start()
    threading.Thread(target=warmup_worker, daemon=True).start()
    watcher()


if __name__ == "__main__":
    main()
