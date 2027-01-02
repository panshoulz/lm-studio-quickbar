"""
GPT-SoVITS One-Click Auto-Trainer (V1 Prototype)
Standalone dark-themed Tkinter app launched from QuickBar 'TTS ▾ -> 一鍵訓練新角色 (V1)…'.

Pipeline:
  Stage 0 (Optional): BS-Roformer vocal separation via audio-separator CLI (UVR6-grade).
  Stage 1: Convert to 32kHz mono WAV + energy-based smart slicing (3-9s) + auto quality filter + pick best ref clip.
  Stage 2: Local CPU int8 faster-whisper ASR transcription -> GPT-SoVITS .list format.
  Stage 3: GPT-SoVITS v2ProPlus feature extraction (1-get-text, 2-get-hubert-wav32k, 2-get-sv, 3-get-semantic).
  Stage 4: Auto-calculated safe epochs & batch_size -> SoVITS (s2_train.py) & GPT (s1_train.py) with S2_NUM_WORKERS=0.
  Stage 5: Auto-register best ref audio + trained weights into QuickBar character profiles (tts_profiles.json).
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
import urllib.request
import wave

import numpy as np

AUTO_TTS_DIR = os.path.dirname(os.path.abspath(__file__))
if AUTO_TTS_DIR not in sys.path:
    sys.path.insert(0, AUTO_TTS_DIR)

try:
    import tts_auto_optimizer as _opt
except Exception:
    _opt = None

CREATE_NO_WINDOW = 0x08000000
SAMPLE_RATE = 32000


def _resolve_gsv_root():
    """Resolve GPT-SoVITS root dynamically (tts_config.json -> default local path)."""
    cfg_p = os.path.join(AUTO_TTS_DIR, "tts_config.json")
    if os.path.isfile(cfg_p):
        try:
            with open(cfg_p, "r", encoding="utf-8") as f:
                d = json.load(f)
            r = os.path.expandvars(str(d.get("gsv_root", "")))
            if r and os.path.isdir(r):
                return r
        except Exception:
            pass
    if _opt is not None and hasattr(_opt, "GSV_ROOT") and os.path.isdir(getattr(_opt, "GSV_ROOT", "")):
        return _opt.GSV_ROOT
    return ""


def _find_ffmpeg(gsv_root):
    for cand in (
        os.path.join(gsv_root, "ffmpeg.exe"),
        os.path.join(gsv_root, "runtime", "ffmpeg.exe"),
        shutil.which("ffmpeg") or "",
    ):
        if cand and os.path.isfile(cand):
            return cand
    return ""


def _utf8_env(extra=None):
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["S2_NUM_WORKERS"] = "0"  # Prevent WinError 1455 pagefile crash on Windows
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def _sanitize_exp_name(name):
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", (name or "").strip())
    cleaned = cleaned.strip("_-")
    if not cleaned:
        cleaned = f"Voice_{time.strftime('%m%d_%H%M')}"
    return cleaned[:40]


def _query_free_vram_gb():
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            creationflags=CREATE_NO_WINDOW,
            timeout=3,
            text=True,
        ).strip()
        return round(float(out.splitlines()[0].strip()) / 1024.0, 2)
    except Exception:
        return None


def _auto_plan_hyperparams(num_clips, free_vram_gb):
    """Auto-select safe epochs and batch size based on clip count and free VRAM."""
    if num_clips <= 40:
        s2_ep, s1_ep = 8, 10
    elif num_clips <= 120:
        s2_ep, s1_ep = 10, 15
    else:
        s2_ep, s1_ep = 12, 18

    if free_vram_gb is None:
        bs = 4
    elif free_vram_gb >= 10.0:
        bs = 6
    elif free_vram_gb >= 7.0:
        bs = 4
    else:
        bs = 2
    return {"s2_epochs": s2_ep, "s1_epochs": s1_ep, "batch_size": bs}


def _convert_to_32k_mono_wav(src_path, dst_wav, ffmpeg_exe):
    if src_path.lower().endswith(".wav"):
        try:
            with wave.open(src_path, "rb") as w:
                if w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == SAMPLE_RATE:
                    shutil.copy2(src_path, dst_wav)
                    return True, "direct_copy"
        except Exception:
            pass
    if not ffmpeg_exe:
        return False, "找不到 ffmpeg.exe，無法轉換非 32kHz 單聲道 WAV 音檔。"
    res = subprocess.run(
        [ffmpeg_exe, "-y", "-i", src_path, "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", dst_wav],
        creationflags=CREATE_NO_WINDOW,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False, f"ffmpeg 轉檔失敗：{res.stderr[-200:]}"
    return True, "ffmpeg"


def smart_slice_wav(wav_path, out_dir, prefix="clip", min_s=2.5, max_s=9.5, sil_thresh=320, min_sil_s=0.35):
    """Pure-numpy silence-aware audio slicer producing 3-9.5s 32kHz mono WAV clips."""
    os.makedirs(out_dir, exist_ok=True)
    with wave.open(wav_path, "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2 or not raw:
        return []
    arr = np.frombuffer(raw, dtype=np.int16)
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1).astype(np.int16)

    # Compute 20ms frame RMS/peak envelope
    hop = max(1, int(sr * 0.02))
    n_frames = len(arr) // hop
    if n_frames == 0:
        return []
    frames = arr[: n_frames * hop].reshape(n_frames, hop)
    peaks = np.max(np.abs(frames), axis=1)
    is_voice = peaks >= sil_thresh

    min_sil_frames = max(1, int(min_sil_s / 0.02))
    # Find speech segments separated by silence >= min_sil_s
    segments = []
    in_seg = False
    seg_start = 0
    sil_count = 0
    for i, v in enumerate(is_voice):
        if v:
            if not in_seg:
                in_seg = True
                seg_start = i
            sil_count = 0
        else:
            if in_seg:
                sil_count += 1
                if sil_count >= min_sil_frames:
                    seg_end = i - sil_count + 1
                    segments.append((seg_start * hop, seg_end * hop))
                    in_seg = False
                    sil_count = 0
    if in_seg:
        segments.append((seg_start * hop, n_frames * hop))

    # Merge very short adjacent segments & split segments longer than max_s
    max_samp = int(max_s * sr)
    min_samp = int(min_s * sr)
    pad_samp = int(0.08 * sr)
    final_spans = []
    cur_s, cur_e = None, None

    for s, e in segments:
        if cur_s is None:
            cur_s, cur_e = s, e
        elif (e - cur_s) <= max_samp and (cur_e - cur_s) < int(4.5 * sr):
            cur_e = e
        else:
            final_spans.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    if cur_s is not None:
        final_spans.append((cur_s, cur_e))

    out_files = []
    idx = 0
    for s, e in final_spans:
        # Hard-split overly long spans at lowest-energy point near target
        pos = s
        while pos < e:
            end = min(e, pos + max_samp)
            if (e - pos) > max_samp:
                # Find quietest 20ms frame in the last 2s of window
                win_start = max(pos + min_samp, end - int(2.0 * sr))
                if win_start < end:
                    sub = np.abs(arr[win_start:end])
                    step = max(1, int(0.02 * sr))
                    chunks = sub[: (len(sub) // step) * step].reshape(-1, step)
                    if len(chunks) > 0:
                        q_idx = int(np.argmin(np.mean(chunks, axis=1)))
                        end = win_start + q_idx * step
            if (end - pos) >= min_samp:
                a = max(0, pos - pad_samp)
                b = min(len(arr), end + pad_samp)
                clip = arr[a:b]
                idx += 1
                fp = os.path.join(out_dir, f"{prefix}_{idx:04d}.wav")
                with wave.open(fp, "wb") as wo:
                    wo.setnchannels(1)
                    wo.setsampwidth(2)
                    wo.setframerate(sr)
                    wo.writeframes(clip.tobytes())
                out_files.append(fp)
            pos = end
    return out_files


class AutoTrainerPipeline:
    """Runs the 6-stage GPT-SoVITS v2ProPlus auto-training pipeline with cancellation support."""

    def __init__(self, gsv_root, log_cb=None, progress_cb=None):
        self.gsv_root = gsv_root
        self.log_cb = log_cb
        self.progress_cb = progress_cb
        self.cancel_event = threading.Event()
        self._cur_proc = None

    def _log(self, msg):
        if callable(self.log_cb):
            self.log_cb(msg)

    def _prog(self, pct, stage_msg):
        if callable(self.progress_cb):
            self.progress_cb(pct, stage_msg)

    def cancel(self):
        self.cancel_event.set()
        if self._cur_proc is not None and self._cur_proc.poll() is None:
            try:
                self._cur_proc.terminate()
            except Exception:
                pass

    def _run_step(self, cmd, cwd, env, label):
        if self.cancel_event.is_set():
            raise RuntimeError("已手動中止訓練")
        self._log(f">>> 執行：{label}")
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        self._cur_proc = proc
        tail = []
        for line in proc.stdout:
            if self.cancel_event.is_set():
                proc.terminate()
                raise RuntimeError("已手動中止訓練")
            ln = line.rstrip()
            if ln:
                tail.append(ln)
                if len(tail) > 20:
                    tail.pop(0)
                if any(k in ln.lower() for k in ("epoch", "error", "traceback", "saving", "saved", "step", "done")):
                    self._log("  " + ln[:160])
        rc = proc.wait()
        self._cur_proc = None
        if rc != 0:
            raise RuntimeError(f"{label} 失敗（退出碼 {rc}）：\n" + "\n".join(tail[-8:]))

    def run(self, opts):
        gsv = self.gsv_root
        py = os.path.join(gsv, "runtime", "python.exe")
        if not os.path.isfile(py):
            raise RuntimeError(f"找不到 GPT-SoVITS Python：{py}")
        ffmpeg_exe = _find_ffmpeg(gsv)

        exp_name = _sanitize_exp_name(opts["char_name"])
        lang_code = opts.get("lang", "ZH").upper()
        lang_whisper = {"ZH": "zh", "JA": "ja", "EN": "en", "YUE": "zh", "KO": "ko"}.get(lang_code, None)
        use_sep = bool(opts.get("use_bs_roformer", False))
        stop_tts = bool(opts.get("stop_tts_first", True))
        src_path = opts["source_path"].strip()

        if stop_tts:
            self._prog(2, "暫停語音服務以釋放顯存…")
            cmd = (
                "Get-CimInstance Win32_Process | Where-Object { "
                "$_.CommandLine -like '*api_v2.py*' -or $_.CommandLine -like '*lm_auto_tts.py*' "
                "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", cmd], creationflags=CREATE_NO_WINDOW, timeout=8)
            time.sleep(0.5)

        free_vram = _query_free_vram_gb()
        self._log(f"[資訊] 角色實驗名：{exp_name} | 語種：{lang_code} | 可用顯存：{free_vram} GB")

        work_dir = os.path.join(gsv, "logs", f"auto_train_{exp_name}")
        raw_dir = os.path.join(work_dir, "0_raw32k")
        slice_dir = os.path.join(work_dir, "1_sliced")
        opt_dir = os.path.join(gsv, "logs", exp_name)
        for d in (raw_dir, slice_dir, opt_dir):
            os.makedirs(d, exist_ok=True)

        # Collect input audio files
        exts = (".wav", ".mp3", ".flac", ".m4a", ".ogg")
        if os.path.isdir(src_path):
            src_files = [
                os.path.join(src_path, fn)
                for fn in sorted(os.listdir(src_path))
                if fn.lower().endswith(exts)
            ]
        elif os.path.isfile(src_path):
            src_files = [src_path]
        else:
            raise RuntimeError(f"找不到素材路徑：{src_path}")
        if not src_files:
            raise RuntimeError("所選路徑中沒有支援的音訊檔 (.wav/.mp3/.flac/.m4a)。")

        # Stage 0: Optional BS-Roformer vocal separation
        if use_sep:
            self._prog(8, "Stage 0：執行 BS-Roformer 人聲分離…")
            sep_out = os.path.join(work_dir, "0_vocals")
            os.makedirs(sep_out, exist_ok=True)
            check_sep = subprocess.run([py, "-c", "import audio_separator"], creationflags=CREATE_NO_WINDOW, capture_output=True)
            if check_sep.returncode != 0:
                raise RuntimeError("尚未安裝 audio-separator。請先執行 pip install audio-separator[gpu] 或先取消勾選去伴奏（改用乾聲）。")
            separated = []
            for fp in src_files:
                self._run_step(
                    [
                        py, "-m", "audio_separator.utils.cli", fp,
                        "-m", "model_bs_roformer_ep_317_sdr_12.9755.ckpt",
                        "--single_stem", "Vocals",
                        "--output_dir", sep_out,
                        "--output_format", "WAV",
                    ],
                    cwd=sep_out,
                    env=_utf8_env(),
                    label=f"BS-Roformer 分離 {os.path.basename(fp)}",
                )
            for fn in sorted(os.listdir(sep_out)):
                if fn.lower().endswith(".wav"):
                    separated.append(os.path.join(sep_out, fn))
            if separated:
                src_files = separated

        # Stage 1: Convert & smart slice + audit filter
        self._prog(15, "Stage 1：轉檔 32kHz 並自動切片篩選乾淨人聲…")
        all_clips = []
        for idx, fp in enumerate(src_files):
            if self.cancel_event.is_set():
                raise RuntimeError("已手動中止訓練")
            wav32 = os.path.join(raw_dir, f"src_{idx:03d}.wav")
            ok_c, info_c = _convert_to_32k_mono_wav(fp, wav32, ffmpeg_exe)
            if not ok_c:
                raise RuntimeError(info_c)
            clips = smart_slice_wav(wav32, slice_dir, prefix=f"{exp_name}_{idx:02d}")
            all_clips.extend(clips)

        if not all_clips:
            raise RuntimeError("切片後沒有產生有效語音片段（請確認音檔不是靜音或過短）。")

        # Audit clips & pick best reference audio (4-8s, highest score)
        clean_clips = []
        best_ref = (0, None)
        for cp in all_clips:
            if _opt is not None:
                ra = _opt.audit_ref_audio(cp)
                dur = ra.get("metrics", {}).get("dur_s", 0.0)
                if ra["score"] < 45 or dur < 2.2 or dur > 11.5:
                    continue
                clean_clips.append(cp)
                if 3.8 <= dur <= 8.2 and ra["score"] > best_ref[0]:
                    best_ref = (ra["score"], cp)
            else:
                clean_clips.append(cp)
        if not clean_clips:
            clean_clips = all_clips
        if best_ref[1] is None:
            best_ref = (80, clean_clips[0])

        self._log(f"[切片] 共切出 {len(all_clips)} 段，自動篩留 {len(clean_clips)} 段乾淨語音；最佳參考音：{os.path.basename(best_ref[1])}（{best_ref[0]}分）")
        if len(clean_clips) < 5:
            self._log("[提醒] 乾淨片段少於 5 段，訓練效果可能有限，建議提供至少 1～5 分鐘乾淨單人語音。")

        # Stage 2: Local CPU faster-whisper ASR
        self._prog(28, f"Stage 2：自動語音辨識標註（共 {len(clean_clips)} 段）…")
        if _opt is None:
            raise RuntimeError("找不到 tts_auto_optimizer.py，無法載入 faster-whisper。")
        list_path = os.path.join(work_dir, f"{exp_name}.list")
        valid_entries = []
        best_ref_text = ""
        for i, cp in enumerate(clean_clips):
            if self.cancel_event.is_set():
                raise RuntimeError("已手動中止訓練")
            with open(cp, "rb") as f:
                txt = _opt.transcribe_wav_bytes(f.read(), lang_whisper)
            txt = (txt or "").replace("|", " ").strip()
            if len(txt) < 2:
                continue
            valid_entries.append((cp, txt))
            if cp == best_ref[1]:
                best_ref_text = txt
            if (i + 1) % 10 == 0 or (i + 1) == len(clean_clips):
                self._prog(28 + int(17 * (i + 1) / len(clean_clips)), f"Stage 2：ASR 標註進度 {i+1}/{len(clean_clips)}")

        if not valid_entries:
            raise RuntimeError("ASR 標註結果為空，請確認素材語種是否選對。")
        with open(list_path, "w", encoding="utf-8", newline="\n") as f:
            for cp, txt in valid_entries:
                f.write(f"{cp}|{exp_name}|{lang_code}|{txt}\n")
        self._log(f"[標註] 完成 {len(valid_entries)} 條訓練清單：{list_path}")

        # Stage 3: GPT-SoVITS 1A / 1B / 1B-SV / 1C
        self._prog(48, "Stage 3：抽取文字、HuBERT、聲紋與語意特徵…")
        s2_cfg_tpl = os.path.join(gsv, "GPT_SoVITS", "configs", "s2v2ProPlus.json")
        s2G_pre = os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "v2Pro", "s2Gv2ProPlus.pth")
        s2D_pre = os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "v2Pro", "s2Dv2ProPlus.pth")
        sv_pre = os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "sv", "pretrained_eres2netv2w24s4ep4.ckpt")
        bert_dir = os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "chinese-roberta-wwm-ext-large")
        hubert_dir = os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "chinese-hubert-base")
        s1_pre = os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "s1v3.ckpt")
        if not os.path.isfile(s1_pre):
            cands = glob.glob(os.path.join(gsv, "GPT_SoVITS", "pretrained_models", "gsv-v2final-pretrained", "s1*.ckpt"))
            s1_pre = cands[0] if cands else s1_pre

        base_env = _utf8_env({
            "inp_text": list_path,
            "inp_wav_dir": slice_dir,
            "exp_name": exp_name,
            "i_part": "0",
            "all_parts": "1",
            "opt_dir": opt_dir,
            "bert_pretrained_dir": bert_dir,
            "cnhubert_base_dir": hubert_dir,
            "sv_path": sv_pre,
            "pretrained_s2G": s2G_pre,
            "s2config_path": s2_cfg_tpl,
            "is_half": "True",
            "version": "v2ProPlus",
            "_CUDA_VISIBLE_DEVICES": "0",
        })

        self._run_step([py, "GPT_SoVITS/prepare_datasets/1-get-text.py"], gsv, base_env, "1A 文本特徵提取")
        self._prog(54, "Stage 3：HuBERT 與 32k 音訊特徵…")
        self._run_step([py, "GPT_SoVITS/prepare_datasets/2-get-hubert-wav32k.py"], gsv, base_env, "1B HuBERT 提取")
        self._prog(60, "Stage 3：v2ProPlus 聲紋向量提取…")
        self._run_step([py, "GPT_SoVITS/prepare_datasets/2-get-sv.py"], gsv, base_env, "1B-SV 聲紋提取")
        self._prog(66, "Stage 3：語意 Token 提取…")
        self._run_step([py, "GPT_SoVITS/prepare_datasets/3-get-semantic.py"], gsv, base_env, "1C 語意特徵提取")

        # Merge part 0 files into expected final names if needed
        for src_p, dst_p in (
            (os.path.join(opt_dir, "2-name2text-0.txt"), os.path.join(opt_dir, "2-name2text.txt")),
            (os.path.join(opt_dir, "6-name2semantic-0.tsv"), os.path.join(opt_dir, "6-name2semantic.tsv")),
        ):
            if os.path.isfile(src_p) and not os.path.isfile(dst_p):
                shutil.copy2(src_p, dst_p)

        # Stage 4: Auto-planned SoVITS & GPT training
        plan = _auto_plan_hyperparams(len(valid_entries), free_vram)
        self._log(f"[排程] 自動規劃：SoVITS={plan['s2_epochs']}ep, GPT={plan['s1_epochs']}ep, batch={plan['batch_size']}")

        # Build temp SoVITS config
        sov_save_dir = os.path.join(gsv, "SoVITS_weights_v2ProPlus")
        gpt_save_dir = os.path.join(gsv, "GPT_weights_v2ProPlus")
        os.makedirs(sov_save_dir, exist_ok=True)
        os.makedirs(gpt_save_dir, exist_ok=True)

        with open(s2_cfg_tpl, "r", encoding="utf-8") as f:
            s2_cfg = json.load(f)
        s2_cfg["train"]["batch_size"] = plan["batch_size"]
        s2_cfg["train"]["epochs"] = plan["s2_epochs"]
        s2_cfg["train"]["gpu_numbers"] = "0"
        s2_cfg["train"]["save_every_epoch"] = max(2, plan["s2_epochs"] // 2)
        s2_cfg["train"]["if_save_latest"] = True
        s2_cfg["train"]["if_save_every_weights"] = True
        s2_cfg["train"]["pretrained_s2G"] = s2G_pre
        s2_cfg["train"]["pretrained_s2D"] = s2D_pre
        s2_cfg["data"]["exp_dir"] = opt_dir
        s2_cfg["model"]["version"] = "v2ProPlus"
        s2_cfg["s2_ckpt_dir"] = opt_dir
        s2_cfg["save_weight_dir"] = sov_save_dir
        s2_cfg["name"] = exp_name
        s2_cfg["version"] = "v2ProPlus"
        tmp_s2_json = os.path.join(work_dir, "tmp_s2.json")
        with open(tmp_s2_json, "w", encoding="utf-8") as f:
            json.dump(s2_cfg, f, ensure_ascii=False, indent=2)

        self._prog(72, f"Stage 4：訓練 SoVITS（{plan['s2_epochs']} epochs）…")
        self._run_step([py, "GPT_SoVITS/s2_train.py", "--config", tmp_s2_json], gsv, _utf8_env({"_CUDA_VISIBLE_DEVICES": "0"}), "SoVITS 訓練")

        # Build temp GPT YAML
        import yaml
        s1_tpl = os.path.join(gsv, "GPT_SoVITS", "configs", "s1longer-v2.yaml")
        with open(s1_tpl, "r", encoding="utf-8") as f:
            s1_cfg = yaml.safe_load(f)
        s1_cfg["train"]["batch_size"] = plan["batch_size"]
        s1_cfg["train"]["epochs"] = plan["s1_epochs"]
        s1_cfg["train"]["save_every_n_epoch"] = max(3, plan["s1_epochs"] // 2)
        s1_cfg["train"]["if_save_latest"] = True
        s1_cfg["train"]["if_save_every_weights"] = True
        s1_cfg["train"]["half_weights_save_dir"] = gpt_save_dir
        s1_cfg["train"]["exp_name"] = exp_name
        s1_cfg["pretrained_s1"] = s1_pre
        s1_cfg["train_semantic_path"] = os.path.join(opt_dir, "6-name2semantic.tsv")
        s1_cfg["train_phoneme_path"] = os.path.join(opt_dir, "2-name2text.txt")
        s1_cfg["output_dir"] = os.path.join(opt_dir, "logs_s1_v2ProPlus")
        s1_cfg["data"]["num_workers"] = 0
        tmp_s1_yaml = os.path.join(work_dir, "tmp_s1.yaml")
        with open(tmp_s1_yaml, "w", encoding="utf-8") as f:
            yaml.safe_dump(s1_cfg, f, allow_unicode=True)

        self._prog(86, f"Stage 4：訓練 GPT（{plan['s1_epochs']} epochs）…")
        self._run_step([py, "GPT_SoVITS/s1_train.py", "--config_file", tmp_s1_yaml], gsv, _utf8_env({"_CUDA_VISIBLE_DEVICES": "0"}), "GPT 訓練")

        # Stage 5: Auto-register weights, reference audio, and QuickBar character profile
        self._prog(96, "Stage 5：自動匯入快速條角色設定檔…")
        gpt_cands = sorted(glob.glob(os.path.join(gsv, "GPT_weights_v2ProPlus", f"{exp_name}*.ckpt")), key=os.path.getmtime, reverse=True)
        sov_cands = sorted(glob.glob(os.path.join(gsv, "SoVITS_weights_v2ProPlus", f"{exp_name}*.pth")), key=os.path.getmtime, reverse=True)
        if not gpt_cands or not sov_cands:
            raise RuntimeError("訓練完成但未找到輸出的 .ckpt / .pth 權重檔，請查看日誌。")

        gpt_rel = os.path.relpath(gpt_cands[0], gsv).replace("\\", "/")
        sov_rel = os.path.relpath(sov_cands[0], gsv).replace("\\", "/")

        ref_dst_dir = os.path.join(gsv, "Reference Audio")
        os.makedirs(ref_dst_dir, exist_ok=True)
        ref_dst = os.path.join(ref_dst_dir, f"{exp_name}_auto_ref.wav")
        shutil.copy2(best_ref[1], ref_dst)

        ref_key = f"auto_{exp_name.lower()}"
        ref_label = f"{opts['char_name'].strip() or exp_name}（自動精選參考音）"
        custom_refs_path = os.path.join(AUTO_TTS_DIR, "custom_refs.json")
        crefs = {}
        if os.path.isfile(custom_refs_path):
            try:
                with open(custom_refs_path, "r", encoding="utf-8") as f:
                    crefs = json.load(f)
            except Exception:
                crefs = {}
        crefs[ref_label] = {"key": ref_key, "wav": ref_dst, "text": best_ref_text, "aux": []}
        with open(custom_refs_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(crefs, f, ensure_ascii=False, indent=2)

        # Also sync into open-source tts_config.json if present so both editions stay in sync
        tts_cfg_path = os.path.join(AUTO_TTS_DIR, "tts_config.json")
        if os.path.isfile(tts_cfg_path):
            try:
                with open(tts_cfg_path, "r", encoding="utf-8") as f:
                    tcfg_data = json.load(f)
                if isinstance(tcfg_data, dict):
                    presets = tcfg_data.get("ref_presets")
                    if not isinstance(presets, dict):
                        presets = {}
                    presets[ref_label] = {"key": ref_key, "wav": ref_dst, "text": best_ref_text, "aux": []}
                    tcfg_data["ref_presets"] = presets
                    with open(tts_cfg_path, "w", encoding="utf-8", newline="\n") as f:
                        json.dump(tcfg_data, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

        profs = _opt.load_profiles()
        prof_name = opts["char_name"].strip() or exp_name
        prof_cfg = {
            "gpt_model": gpt_rel,
            "sovits_model": sov_rel,
            "text_lang": "zh",
            "prompt_lang": lang_whisper or "zh",
            "top_k": 12,
            "top_p": 0.85,
            "temperature": 0.65,
            "repetition_penalty": 1.45,
            "speed_factor": 1.0,
            "streaming_mode": 2,
            "min_chunk_length": 16,
            "ref_preset": ref_key,
            "last_opt_summary": "自動訓練完成",
        }
        profs[prof_name] = prof_cfg
        _opt.save_profiles(profs)

        # Stage 6 (Optional): Auto-run one-click optimizer & create initial S/L save slot
        opt_summary = "未執行自動優化"
        if bool(opts.get("auto_optimize_after", True)):
            self._prog(97, "Stage 6：啟動臨時 TTS 引擎執行一鍵自動優化…")
            api_log = os.path.join(AUTO_TTS_DIR, "tts_api.log")
            api_proc = None
            try:
                with open(api_log, "w", encoding="utf-8", errors="replace") as lf:
                    api_proc = subprocess.Popen(
                        [py, "api_v2.py", "-a", "127.0.0.1", "-p", "9880", "-c", "GPT_SoVITS/configs/tts_infer.yaml"],
                        cwd=gsv,
                        env=_utf8_env(),
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        creationflags=CREATE_NO_WINDOW,
                    )
                deadline = time.monotonic() + 75.0
                ready = False
                while time.monotonic() < deadline and not self.cancel_event.is_set():
                    if api_proc.poll() is not None:
                        break
                    try:
                        with urllib.request.urlopen("http://127.0.0.1:9880/docs", timeout=1.0) as resp:
                            if resp.status == 200:
                                ready = True
                                break
                    except Exception:
                        pass
                    time.sleep(0.3)

                if ready:
                    def _opt_prog(p, m):
                        self._prog(97 + int(p * 0.025), f"Stage 6 自動優化：{m}")

                    opt_res = _opt.run_auto_optimize(dict(prof_cfg), progress_cb=_opt_prog, cancel_event=self.cancel_event)
                    if opt_res.get("ok"):
                        best_cfg = opt_res["best_cfg"]
                        best_sc = opt_res["best_score"]
                        best_lbl = opt_res["best_label"]
                        profs = _opt.load_profiles()
                        profs[prof_name].update(best_cfg)
                        profs[prof_name]["last_opt_score"] = best_sc
                        profs[prof_name]["last_opt_summary"] = f"{best_lbl} ({best_sc}分)"
                        _opt.save_profiles(profs)
                        _opt.create_manual_save(f"{prof_name}（訓練優化初始檔 {best_sc}分）", best_cfg)
                        opt_summary = f"{best_lbl}（{best_sc} 分，已存 S/L 初始檔）"
                        self._log(f"[自動優化] 完成：{opt_summary}")
                    else:
                        opt_summary = f"自動優化略過：{opt_res.get('error', '')}"
                        self._log(f"[自動優化] {opt_summary}")
                else:
                    opt_summary = "臨時 TTS API 啟動逾時，略過自動優化（可稍後於控制面板手動點選）"
                    self._log(f"[自動優化] {opt_summary}")
            except Exception as e:
                opt_summary = f"自動優化異常：{str(e)[:60]}"
                self._log(f"[自動優化] {opt_summary}")
            finally:
                if api_proc is not None and api_proc.poll() is None:
                    try:
                        api_proc.terminate()
                        api_proc.wait(timeout=5)
                    except Exception:
                        try:
                            api_proc.kill()
                        except Exception:
                            pass

        self._prog(100, f"全部完成！角色：{prof_name}")
        self._log(f"=== 一條龍訓練完成 ===\n  角色：{prof_name}\n  GPT：{gpt_rel}\n  SoVITS：{sov_rel}\n  參考音：{ref_dst}\n  自動優化：{opt_summary}")
        return {"profile": prof_name, "gpt": gpt_rel, "sovits": sov_rel, "ref": ref_dst, "opt_summary": opt_summary}


class AutoTrainerGUI:
    BG = "#1b1d24"
    BTN_BG = "#262936"
    BTN_HOVER = "#323648"
    FG = "#e5e7eb"
    MUTED = "#9ca3af"
    CYAN = "#38bdf8"
    GREEN = "#4ade80"
    AMBER = "#fbbf24"
    RED = "#f87171"

    def __init__(self):
        self.gsv_root = _resolve_gsv_root()
        self.pipeline = None
        self.running = False

        self.root = tk.Tk()
        self.root.title("GPT-SoVITS 一鍵自動訓練工具（V1 雛形）")
        self.root.geometry("600x545")
        self.root.resizable(False, False)
        self.root.configure(bg=self.BG)

        self.name_var = tk.StringVar(value="")
        self.src_var = tk.StringVar(value="")
        self.lang_var = tk.StringVar(value="ZH")
        self.sep_var = tk.BooleanVar(value=False)
        self.stop_tts_var = tk.BooleanVar(value=True)
        self.auto_opt_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="就緒：放入一段乾淨單人聲音，一鍵自動完成訓練並建好角色檔。")

        self._build_ui()

    def _btn(self, parent, text, cmd, fg=None):
        b = tk.Label(
            parent, text=text, bg=self.BTN_BG, fg=fg or self.FG,
            font=("Microsoft JhengHei UI", 9, "bold"), cursor="hand2", padx=10, pady=4,
        )
        b.bind("<Button-1>", lambda _e: cmd())
        b.bind("<Enter>", lambda _e: b.configure(bg=self.BTN_HOVER))
        b.bind("<Leave>", lambda _e: b.configure(bg=self.BTN_BG))
        return b

    def _build_ui(self):
        pad = tk.Frame(self.root, bg=self.BG, padx=14, pady=12)
        pad.pack(fill="both", expand=True)

        tk.Label(pad, text="GPT-SoVITS 一鍵自動訓練（V1 雛形）", bg=self.BG, fg=self.CYAN, font=("Microsoft JhengHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(pad, text="只需提供乾淨單人聲音（建議 2～15 分鐘），自動切片 -> 標註 -> 訓練 -> 匯入快速條角色。", bg=self.BG, fg=self.MUTED, font=("Microsoft JhengHei UI", 9)).pack(anchor="w", pady=(2, 10))

        r1 = tk.Frame(pad, bg=self.BG)
        r1.pack(fill="x", pady=3)
        tk.Label(r1, text="角色名稱：", bg=self.BG, fg=self.FG, font=("Microsoft JhengHei UI", 9), width=11, anchor="w").pack(side="left")
        tk.Entry(r1, textvariable=self.name_var, bg=self.BTN_BG, fg=self.FG, insertbackground=self.FG, bd=1, relief="solid").pack(side="left", fill="x", expand=True, ipady=2)

        tk.Label(r1, text="  素材語種：", bg=self.BG, fg=self.FG, font=("Microsoft JhengHei UI", 9)).pack(side="left")
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("AT.TCombobox", fieldbackground=self.BTN_BG, background=self.BTN_BG, foreground=self.FG)
        ttk.Combobox(r1, textvariable=self.lang_var, values=["ZH", "JA", "EN", "YUE", "KO"], state="readonly", width=6, style="AT.TCombobox").pack(side="left")

        r2 = tk.Frame(pad, bg=self.BG)
        r2.pack(fill="x", pady=(6, 4))
        tk.Label(r2, text="乾淨人聲：", bg=self.BG, fg=self.FG, font=("Microsoft JhengHei UI", 9), width=11, anchor="w").pack(side="left")
        tk.Entry(r2, textvariable=self.src_var, bg=self.BTN_BG, fg=self.FG, insertbackground=self.FG, bd=1, relief="solid").pack(side="left", fill="x", expand=True, ipady=2)
        self._btn(r2, "選音檔", self._pick_file).pack(side="left", padx=(6, 2))
        self._btn(r2, "選資料夾", self._pick_dir).pack(side="left")

        chk_kw = dict(bg=self.BG, fg=self.FG, selectcolor=self.BTN_BG, activebackground=self.BG, activeforeground=self.CYAN, font=("Microsoft JhengHei UI", 9))
        tk.Checkbutton(pad, text="素材有背景音樂 / 雜音（先用 BS-Roformer-1297 自動去伴奏）", variable=self.sep_var, **chk_kw).pack(anchor="w", pady=(6, 0))
        tk.Checkbutton(pad, text="開始前自動暫停 TTS 語音服務以釋放顯存（推薦）", variable=self.stop_tts_var, **chk_kw).pack(anchor="w", pady=(2, 0))
        tk.Checkbutton(pad, text="訓練完成後自動執行「一鍵自動優化」並建立初始 S/L 存檔（推薦）", variable=self.auto_opt_var, **chk_kw).pack(anchor="w", pady=(2, 8))

        tk.Label(pad, textvariable=self.status_var, bg=self.BG, fg=self.AMBER, font=("Microsoft JhengHei UI", 9)).pack(anchor="w")
        style.configure("AT.Horizontal.TProgressbar", troughcolor=self.BTN_BG, background=self.CYAN)
        self.pbar = ttk.Progressbar(pad, orient="horizontal", mode="determinate", maximum=100, style="AT.Horizontal.TProgressbar")
        self.pbar.pack(fill="x", pady=(4, 8))

        self.log_box = scrolledtext.ScrolledText(pad, height=13, bg=self.BTN_BG, fg=self.FG, font=("Consolas", 9), state="disabled", bd=1, relief="solid")
        self.log_box.pack(fill="both", expand=True)

        br = tk.Frame(pad, bg=self.BG)
        br.pack(fill="x", pady=(10, 0))
        self.start_btn = self._btn(br, "開始一鍵自動訓練", self._start, fg=self.GREEN)
        self.start_btn.pack(side="left")
        self.stop_btn = self._btn(br, "中止訓練", self._cancel, fg=self.RED)
        self.stop_btn.pack(side="left", padx=8)
        self._btn(br, "關閉", self.root.destroy).pack(side="right")

    def _pick_file(self):
        p = filedialog.askopenfilename(title="選擇乾淨人聲音訊檔", filetypes=[("音訊檔", "*.wav *.mp3 *.flac *.m4a *.ogg"), ("所有檔案", "*.*")])
        if p:
            self.src_var.set(p)
            if not self.name_var.get().strip():
                self.name_var.set(os.path.splitext(os.path.basename(p))[0][:18])

    def _pick_dir(self):
        d = filedialog.askdirectory(title="選擇乾淨人聲音訊資料夾")
        if d:
            self.src_var.set(d)
            if not self.name_var.get().strip():
                self.name_var.set(os.path.basename(d)[:18])

    def _log(self, msg):
        def _u():
            self.log_box.configure(state="normal")
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.root.after(0, _u)

    def _prog(self, pct, msg):
        self.root.after(0, lambda: (self.pbar.configure(value=pct), self.status_var.set(f"[{pct}%] {msg}")))

    def _start(self):
        if self.running:
            return
        if not self.gsv_root or not os.path.isdir(self.gsv_root):
            messagebox.showerror("錯誤", "找不到 GPT-SoVITS 目錄，請先設定。")
            return
        if not self.src_var.get().strip():
            messagebox.showwarning("提醒", "請先選擇乾淨人聲音檔或資料夾。")
            return
        if not self.name_var.get().strip():
            messagebox.showwarning("提醒", "請先輸入角色名稱。")
            return

        self.running = True
        self.pipeline = AutoTrainerPipeline(self.gsv_root, log_cb=self._log, progress_cb=self._prog)
        opts = {
            "char_name": self.name_var.get().strip(),
            "source_path": self.src_var.get().strip(),
            "lang": self.lang_var.get(),
            "use_bs_roformer": self.sep_var.get(),
            "stop_tts_first": self.stop_tts_var.get(),
            "auto_optimize_after": self.auto_opt_var.get(),
        }

        def _worker():
            try:
                res = self.pipeline.run(opts)
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "訓練完成",
                        f"角色「{res['profile']}」已自動訓練並加入快速條角色清單！\n"
                        f"自動優化結果：{res.get('opt_summary', '')}\n\n"
                        "下一步：回到快速條開啟語音，在「TTS 控制面板」切到這個新角色即可直接對話。",
                    ),
                )
            except Exception as e:
                self._log(f"[錯誤] {e}")
                self._prog(0, f"未完成：{str(e)[:60]}")
                self.root.after(0, lambda err=str(e): messagebox.showerror("訓練未完成", err))
            finally:
                self.running = False

        threading.Thread(target=_worker, daemon=True).start()

    def _cancel(self):
        if self.pipeline is not None and self.running:
            self.pipeline.cancel()
            self._log("[系統] 正在中止訓練…")

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    AutoTrainerGUI().run()
