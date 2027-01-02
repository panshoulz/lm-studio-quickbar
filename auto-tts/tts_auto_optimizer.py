"""
TTS Auto-Optimizer, Multi-Model Profile Manager & Game-Style Save/Load (Open-Source Dynamic Edition)
- Zero hardcoded user paths: dynamically reads gsv_root, api_host, api_port, and ref_presets from tts_config.json.
- Audits reference WAV quality (duration, clipping, spectral muddiness, silence ratio).
- Auto-transcribes missing reference text via local faster-whisper (CPU int8, zero GPU VRAM).
- Evaluates 5 targeted parameter candidates against 3 stress sentences on local GPT-SoVITS API.
- Provides multi-character profiles (tts_profiles.json) and game-style Save/Load slots (tts_saves.json).
"""

import difflib
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
import wave

import numpy as np

AUTO_TTS_DIR = os.path.dirname(os.path.abspath(__file__))
TTS_CONFIG_FILE = os.path.join(AUTO_TTS_DIR, "tts_config.json")
TTS_CONFIG_EXAMPLE = os.path.join(AUTO_TTS_DIR, "tts_config.example.json")
TTS_PARAMS_FILE = os.path.join(AUTO_TTS_DIR, "tts_params.txt")
TTS_CUSTOM_REFS_FILE = os.path.join(AUTO_TTS_DIR, "custom_refs.json")
TTS_PROFILES_FILE = os.path.join(AUTO_TTS_DIR, "tts_profiles.json")
TTS_SAVES_FILE = os.path.join(AUTO_TTS_DIR, "tts_saves.json")

CANDIDATE_PRESETS = [
    {
        "id": "balanced",
        "label": "日常平衡",
        "top_k": 12,
        "top_p": 0.85,
        "temperature": 0.65,
        "repetition_penalty": 1.45,
        "speed_factor": 1.00,
    },
    {
        "id": "stable",
        "label": "穩健防錯",
        "top_k": 10,
        "top_p": 0.80,
        "temperature": 0.55,
        "repetition_penalty": 1.50,
        "speed_factor": 1.02,
    },
    {
        "id": "vivid",
        "label": "自然生動",
        "top_k": 15,
        "top_p": 0.85,
        "temperature": 0.72,
        "repetition_penalty": 1.35,
        "speed_factor": 1.05,
    },
    {
        "id": "anti_repeat",
        "label": "防重複拖音",
        "top_k": 12,
        "top_p": 0.82,
        "temperature": 0.60,
        "repetition_penalty": 1.55,
        "speed_factor": 1.08,
    },
    {
        "id": "tolerant",
        "label": "高寬容適配",
        "top_k": 15,
        "top_p": 0.90,
        "temperature": 0.70,
        "repetition_penalty": 1.30,
        "speed_factor": 1.00,
    },
]

TEST_SENTENCES = {
    "zh": [
        "今天天氣還不錯，我們先測試一下語音清不清楚。",
        "顯卡溫度六十五度，目前模型已經順利載入完成。",
        "沒問題，如果有哪裡怪怪的，我再幫你微調就好。",
    ],
    "ja": [
        "今日はいい天気ですね、声の調子を確認してみます。",
        "設定は問題なさそうです、このまま進めて大丈夫ですよ。",
        "もし気になる点があれば、いつでも調整しますね。",
    ],
    "en": [
        "Hello, let us quickly check if the voice sounds clear and natural.",
        "The model is loaded and ready to speak with steady pacing.",
        "If anything sounds off, we can fine tune it anytime.",
    ],
}

_WHISPER_MODEL = None


def _load_tts_config(base_dir=None):
    tdir = base_dir or AUTO_TTS_DIR
    p = os.path.join(tdir, "tts_config.json")
    if not os.path.isfile(p):
        p = os.path.join(tdir, "tts_config.example.json")
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _get_whisper_model():
    global _WHISPER_MODEL
    if _WHISPER_MODEL is not None:
        return _WHISPER_MODEL
    from faster_whisper import WhisperModel

    for size in ("small", "base", "tiny"):
        try:
            _WHISPER_MODEL = WhisperModel(size, device="cpu", compute_type="int8", local_files_only=True)
            return _WHISPER_MODEL
        except Exception:
            continue
    _WHISPER_MODEL = WhisperModel("small", device="cpu", compute_type="int8")
    return _WHISPER_MODEL


def _normalize_text(s):
    s = (s or "").lower().strip()
    return re.sub(r"[\s\W_]+", "", s, flags=re.UNICODE)


def _calc_cer(ref_text, hyp_text):
    a = _normalize_text(ref_text)
    b = _normalize_text(hyp_text)
    if not a:
        return 0.0
    return max(0.0, round(1.0 - difflib.SequenceMatcher(None, a, b).ratio(), 4))


def _analyze_wav_bytes(wav_bytes):
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        ch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    if sw != 2 or not raw or sr <= 0:
        return {"dur_s": 0.0, "clips": 999, "low_pct": 0.0, "clarity_pct": 0.0, "silence_ratio": 1.0, "peak": 0, "sr": sr}
    arr = np.frombuffer(raw, dtype=np.int16)
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1).astype(np.int16)
    dur_s = len(arr) / float(sr)
    abs_arr = np.abs(arr.astype(np.int32))
    peak = int(abs_arr.max()) if abs_arr.size else 0
    clips = int(np.sum(abs_arr >= 32700))
    silence_ratio = float(np.mean(abs_arr < 220)) if abs_arr.size else 1.0

    f = arr.astype(np.float32) / 32768.0
    active = f[abs_arr >= 220]
    if active.size < 1024:
        active = f
    if active.size > sr * 4:
        active = active[: sr * 4]
    spec = np.abs(np.fft.rfft(active)) ** 2
    freqs = np.fft.rfftfreq(active.size, d=1.0 / sr)
    total_e = float(np.sum(spec)) + 1e-12
    low_e = float(np.sum(spec[(freqs >= 80) & (freqs <= 400)]))
    hi_e = float(np.sum(spec[(freqs >= 3000) & (freqs <= 8000)]))
    return {
        "dur_s": round(dur_s, 2),
        "clips": clips,
        "low_pct": round(low_e / total_e * 100.0, 1),
        "clarity_pct": round(hi_e / total_e * 100.0, 1),
        "silence_ratio": round(silence_ratio, 2),
        "peak": peak,
        "sr": sr,
    }


def audit_ref_audio(wav_path):
    if not wav_path or not os.path.isfile(wav_path):
        return {"ok": False, "score": 0, "issues": ["找不到參考音檔"], "metrics": {}}
    try:
        with open(wav_path, "rb") as f:
            m = _analyze_wav_bytes(f.read())
    except Exception as e:
        return {"ok": False, "score": 0, "issues": [f"無法讀取 WAV：{str(e)[:40]}"], "metrics": {}}

    score = 100
    issues = []
    if m["dur_s"] < 3.0:
        score -= 25
        issues.append(f"參考音偏短({m['dur_s']}s，建議3-9秒)")
    elif m["dur_s"] > 10.0:
        score -= 20
        issues.append(f"參考音偏長({m['dur_s']}s，建議3-9秒)")
    if m["clips"] > 20:
        score -= 25
        issues.append(f"參考音有爆音(clips={m['clips']})")
    elif m["clips"] > 0:
        score -= 8
        issues.append(f"輕微削波(clips={m['clips']})")
    if m["clarity_pct"] < 1.5:
        score -= 20
        issues.append(f"聲音偏悶(清晰度{m['clarity_pct']}%)")
    if m["low_pct"] > 55.0:
        score -= 10
        issues.append(f"低頻偏重({m['low_pct']}%)")
    if m["silence_ratio"] > 0.45:
        score -= 12
        issues.append(f"靜音佔比高({int(m['silence_ratio']*100)}%)")
    if m["peak"] < 2500:
        score -= 15
        issues.append("音量過小")

    score = max(0, min(100, score))
    if not issues:
        issues.append("參考音健康合格")
    return {"ok": score >= 65, "score": score, "issues": issues, "metrics": m}


def resolve_ref_info(ref_key, base_dir=None):
    tdir = base_dir or AUTO_TTS_DIR
    custom_file = os.path.join(tdir, "custom_refs.json")
    if os.path.isfile(custom_file):
        try:
            with open(custom_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for _lbl, cfg in data.items():
                    if isinstance(cfg, dict) and cfg.get("key") == ref_key:
                        return os.path.expandvars(str(cfg.get("wav", ""))), str(cfg.get("text", ""))
        except Exception:
            pass
    tcfg = _load_tts_config(tdir)
    presets = tcfg.get("ref_presets") or {}
    first = ("", "")
    for idx, (lbl, pcfg) in enumerate(presets.items()):
        if isinstance(pcfg, dict):
            w = os.path.expandvars(str(pcfg.get("wav", "")))
            t = str(pcfg.get("text", ""))
            if idx == 0:
                first = (w, t)
            if str(pcfg.get("key", lbl)) == ref_key:
                return w, t
    return first


def transcribe_wav_bytes(wav_bytes, lang_hint=None):
    model = _get_whisper_model()
    lang = lang_hint if lang_hint in ("zh", "ja", "en", "ko", "yue") else None
    if lang == "yue":
        lang = "zh"
    segs, _ = model.transcribe(io.BytesIO(wav_bytes), language=lang, beam_size=1, vad_filter=True)
    return "".join(s.text for s in segs).strip()


def _synth_sentence(text, cfg, ref_wav, ref_text, host, port, timeout=45):
    payload = {
        "text": text,
        "text_lang": cfg.get("text_lang", "zh"),
        "ref_audio_path": ref_wav,
        "prompt_text": ref_text,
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
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        wav_bytes = resp.read()
    return wav_bytes, round(time.perf_counter() - t0, 2)


def _apply_weights(gpt_rel, sovits_rel, gsv_root, host, port):
    if not gpt_rel or not sovits_rel or not gsv_root:
        return False, "尚未選取 GPT / SoVITS 權重或未設定 gsv_root"
    g_full = gpt_rel if os.path.isabs(gpt_rel) else os.path.join(gsv_root, gpt_rel)
    s_full = sovits_rel if os.path.isabs(sovits_rel) else os.path.join(gsv_root, sovits_rel)
    if not os.path.isfile(g_full) or not os.path.isfile(s_full):
        return False, "找不到選取的權重檔案"
    try:
        urllib.request.urlopen(
            f"http://{host}:{port}/set_gpt_weights?weights_path={urllib.parse.quote(g_full.replace(chr(92), '/'))}",
            timeout=60,
        ).read()
        urllib.request.urlopen(
            f"http://{host}:{port}/set_sovits_weights?weights_path={urllib.parse.quote(s_full.replace(chr(92), '/'))}",
            timeout=60,
        ).read()
        return True, "ok"
    except Exception as e:
        return False, str(e)[:60]


def _score_candidate(sent_results):
    if not sent_results:
        return 0.0, {"cer_pct": 100.0, "clips": 999, "s_per_char": 0.0, "clarity_pct": 0.0, "rtf": 9.9}
    avg_cer = float(np.mean([r["cer"] for r in sent_results]))
    total_clips = int(sum(r["clips"] for r in sent_results))
    avg_spc = float(np.mean([r["s_per_char"] for r in sent_results]))
    avg_clarity = float(np.mean([r["clarity_pct"] for r in sent_results]))
    avg_rtf = float(np.mean([r["rtf"] for r in sent_results]))

    score = 100.0
    score -= min(55.0, avg_cer * 110.0)
    if total_clips > 0:
        score -= min(20.0, 5.0 + total_clips * 0.5)
    if avg_spc < 0.13:
        score -= min(15.0, (0.13 - avg_spc) * 120.0)
    elif avg_spc > 0.34:
        score -= min(20.0, (avg_spc - 0.34) * 80.0)
    if avg_clarity < 1.5:
        score -= 10.0
    elif avg_clarity < 2.5:
        score -= 4.0
    if avg_rtf > 1.2:
        score -= min(10.0, (avg_rtf - 1.2) * 8.0)

    score = round(max(0.0, min(100.0, score)), 1)
    return score, {
        "cer_pct": round(avg_cer * 100.0, 1),
        "clips": total_clips,
        "s_per_char": round(avg_spc, 2),
        "clarity_pct": round(avg_clarity, 1),
        "rtf": round(avg_rtf, 2),
    }


def run_auto_optimize(cfg, progress_cb=None, cancel_event=None, base_dir=None):
    tdir = base_dir or AUTO_TTS_DIR
    tcfg = _load_tts_config(tdir)
    gsv_root = os.path.expandvars(str(tcfg.get("gsv_root", "")))
    host = str(tcfg.get("api_host", "127.0.0.1"))
    port = int(tcfg.get("api_port", 9880))

    def _emit(pct, msg):
        if callable(progress_cb):
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    _emit(5, "檢查 TTS 服務與載入模型權重…")
    ok_w, err_w = _apply_weights(cfg.get("gpt_model", ""), cfg.get("sovits_model", ""), gsv_root, host, port)
    if not ok_w:
        return {"ok": False, "error": f"TTS 服務未啟動或權重載入失敗：{err_w}"}

    ref_wav, ref_text = resolve_ref_info(cfg.get("ref_preset", ""), base_dir=tdir)
    _emit(12, "正在體檢參考音檔…")
    ref_audit = audit_ref_audio(ref_wav)
    if not ref_wav or not os.path.isfile(ref_wav):
        return {"ok": False, "error": f"找不到參考音檔：{ref_wav}", "ref_audit": ref_audit}

    auto_filled_ref = False
    if not (ref_text or "").strip():
        _emit(18, "參考台詞空白，自動辨識補齊中…")
        try:
            with open(ref_wav, "rb") as f:
                ref_text = transcribe_wav_bytes(f.read(), cfg.get("prompt_lang"))
            auto_filled_ref = bool(ref_text)
        except Exception:
            ref_text = ""

    t_lang = cfg.get("text_lang", "zh")
    sentences = TEST_SENTENCES.get(t_lang, TEST_SENTENCES["zh"])

    _emit(22, "載入本機語音評測模型 (CPU)…")
    try:
        _get_whisper_model()
    except Exception as e:
        return {"ok": False, "error": f"語音評測模型載入失敗（請確認已安裝 faster-whisper）：{str(e)[:60]}", "ref_audit": ref_audit}

    results = []
    total_steps = len(CANDIDATE_PRESETS) * len(sentences)
    done_steps = 0

    for idx, cand in enumerate(CANDIDATE_PRESETS):
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "error": "已手動取消優化", "ref_audit": ref_audit}
        trial_cfg = dict(cfg)
        trial_cfg.update({
            "top_k": cand["top_k"],
            "top_p": cand["top_p"],
            "temperature": cand["temperature"],
            "repetition_penalty": cand["repetition_penalty"],
            "speed_factor": cand["speed_factor"],
        })
        sent_results = []
        for s_idx, text in enumerate(sentences):
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "error": "已手動取消優化", "ref_audit": ref_audit}
            pct = 25 + int(70 * done_steps / max(1, total_steps))
            _emit(pct, f"評測 [{idx+1}/{len(CANDIDATE_PRESETS)}] {cand['label']}（第 {s_idx+1}/{len(sentences)} 句）…")
            try:
                wav_b, elapsed = _synth_sentence(text, trial_cfg, ref_wav, ref_text, host, port)
                m = _analyze_wav_bytes(wav_b)
                hyp = transcribe_wav_bytes(wav_b, t_lang)
                cer = _calc_cer(text, hyp)
                n_chars = max(1, len(_normalize_text(text)))
                sent_results.append({
                    "cer": cer,
                    "clips": m["clips"],
                    "s_per_char": m["dur_s"] / float(n_chars),
                    "clarity_pct": m["clarity_pct"],
                    "dur_s": m["dur_s"],
                    "rtf": elapsed / max(0.2, m["dur_s"]),
                })
            except Exception:
                sent_results.append({"cer": 1.0, "clips": 100, "s_per_char": 0.9, "clarity_pct": 0.0, "dur_s": 0.0, "rtf": 5.0})
            done_steps += 1

        sc, summ = _score_candidate(sent_results)
        results.append({
            "id": cand["id"],
            "label": cand["label"],
            "score": sc,
            "metrics": summ,
            "params": {
                "top_k": cand["top_k"],
                "top_p": cand["top_p"],
                "temperature": cand["temperature"],
                "repetition_penalty": cand["repetition_penalty"],
                "speed_factor": cand["speed_factor"],
            },
        })

    results.sort(key=lambda x: x["score"], reverse=True)
    best = results[0]
    best_cfg = dict(cfg)
    best_cfg.update(best["params"])

    notes = []
    if auto_filled_ref:
        notes.append("已自動補齊空白參考台詞")
    if not ref_audit["ok"]:
        notes.append("警告：" + "；".join(ref_audit["issues"]))
    if best["score"] < 70:
        notes.append("分數偏低：可能是訓練素材混響/標註問題，建議更換乾淨參考音或重檢資料集")
    elif best["metrics"]["cer_pct"] > 12:
        notes.append("仍有部分錯字：請確認「參考語種」與「朗讀語言」是否選對")
    else:
        notes.append("已自動套用最高分參數")

    _emit(100, f"優化完成：{best['label']}（{best['score']} 分）")
    return {
        "ok": True,
        "best_cfg": best_cfg,
        "best_score": best["score"],
        "best_label": best["label"],
        "metrics": best["metrics"],
        "ref_audit": ref_audit,
        "notes": notes,
        "all_results": results,
    }


# ---------------- Multi-Model Character Profiles ----------------

DEFAULT_PROFILE_NAME = "預設角色"


def _profiles_path(base_dir=None):
    return os.path.join(base_dir or AUTO_TTS_DIR, "tts_profiles.json")


def load_profiles(fallback_cfg=None, base_dir=None):
    pfile = _profiles_path(base_dir)
    profiles = {}
    if os.path.isfile(pfile):
        try:
            with open(pfile, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                profiles = data
        except Exception:
            profiles = {}
    if not profiles:
        base = dict(fallback_cfg or {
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
            "ref_preset": "default",
        })
        profiles[DEFAULT_PROFILE_NAME] = base
        save_profiles(profiles, base_dir=base_dir)
    return profiles


def save_profiles(profiles, base_dir=None):
    pfile = _profiles_path(base_dir)
    os.makedirs(os.path.dirname(pfile), exist_ok=True)
    tmp = pfile + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(profiles, f, ensure_ascii=False, indent=2)
    for _ in range(3):
        try:
            os.replace(tmp, pfile)
            break
        except PermissionError:
            time.sleep(0.02)


# ---------------- Game-Style Save / Load Snapshots ----------------

_CFG_KEYS = (
    "gpt_model", "sovits_model", "text_lang", "prompt_lang",
    "top_k", "top_p", "temperature", "repetition_penalty",
    "speed_factor", "streaming_mode", "min_chunk_length", "ref_preset",
)


def _saves_path(base_dir=None):
    return os.path.join(base_dir or AUTO_TTS_DIR, "tts_saves.json")


def _clean_cfg_snapshot(cfg):
    return {k: cfg[k] for k in _CFG_KEYS if k in cfg}


def load_saves(base_dir=None):
    sfile = _saves_path(base_dir)
    default = {"auto_backup": None, "slots": []}
    if not os.path.isfile(sfile):
        return default
    try:
        with open(sfile, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("auto_backup", None)
            if not isinstance(data.get("slots"), list):
                data["slots"] = []
            return data
    except Exception:
        pass
    return default


def _write_saves(data, base_dir=None):
    sfile = _saves_path(base_dir)
    os.makedirs(os.path.dirname(sfile), exist_ok=True)
    tmp = sfile + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    for _ in range(3):
        try:
            os.replace(tmp, sfile)
            break
        except PermissionError:
            time.sleep(0.02)


def save_auto_backup(cfg, reason="自動優化前", base_dir=None):
    data = load_saves(base_dir)
    ts = time.strftime("%m-%d %H:%M:%S")
    snap = {
        "id": f"auto_{int(time.time() * 1000)}",
        "name": f"[自動] {reason}",
        "ts": ts,
        "kind": "auto",
        "cfg": _clean_cfg_snapshot(cfg),
    }
    data["auto_backup"] = snap
    manuals = [s for s in data["slots"] if s.get("kind") != "auto"]
    autos = [s for s in data["slots"] if s.get("kind") == "auto"]
    autos.insert(0, snap)
    data["slots"] = manuals + autos[:5]
    _write_saves(data, base_dir)
    return snap


def create_manual_save(name, cfg, base_dir=None):
    data = load_saves(base_dir)
    ts = time.strftime("%m-%d %H:%M")
    snap = {
        "id": f"save_{int(time.time() * 1000)}",
        "name": (name or "").strip() or f"存檔 {ts}",
        "ts": ts,
        "kind": "manual",
        "cfg": _clean_cfg_snapshot(cfg),
    }
    data["slots"].insert(0, snap)
    _write_saves(data, base_dir)
    return snap


def delete_save_slot(slot_id, base_dir=None):
    data = load_saves(base_dir)
    before = len(data["slots"])
    data["slots"] = [s for s in data["slots"] if s.get("id") != slot_id]
    if data.get("auto_backup") and data["auto_backup"].get("id") == slot_id:
        data["auto_backup"] = None
    if len(data["slots"]) != before:
        _write_saves(data, base_dir)
        return True
    return False


def get_latest_auto_backup(base_dir=None):
    return load_saves(base_dir).get("auto_backup")
