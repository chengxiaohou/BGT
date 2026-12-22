"""日语增强识别：音量归一化 + VAD 分段 + Whisper ONNX。

只给 TUI 的增强识别选项使用，不改动原有的 SenseVoice 识别流程（选项 4/5）。
"""

import os
import re
import sys
from typing import Dict, List, Tuple

import numpy as np
import sherpa_onnx

from .asr_sherpa import extract_audio_file, read_wav_to_samples

WHISPER_MODEL_DIR_NAME = "sherpa-onnx-whisper-turbo"
WHISPER_MODEL_FILES = (
    "turbo-encoder.int8.onnx",
    "turbo-decoder.int8.onnx",
    "turbo-tokens.txt",
)
WHISPER_MODEL_BASE_URLS = (
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-whisper-turbo/resolve/main",
    "https://huggingface.co/csukuangfj/sherpa-onnx-whisper-turbo/resolve/main",
)
VAD_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
)

MAX_CHUNK_SECONDS = 20.0
WHISPER_MAX_CHUNK_SECONDS = 28.0
MAX_SUBTITLE_CHARS = 24
MAX_SUBTITLE_SECONDS = 8.0
MIN_SPEECH_SECONDS = 0.2
WHISPER_MAX_CHARS_PER_SECOND = 18.0
FILLER_CHARS = "嗯啊呃哦喔唉哎。？！….,!?·~～-—，、；：''\"\"（）()「」『』"


def _download_file(urls: Tuple[str, ...], dest: str, show_progress: bool, label: str) -> None:
    """下载模型文件到 dest，依次尝试多个镜像地址，使用临时文件避免留下半截文件。"""
    import requests

    part_path = dest + ".part"
    last_error = None
    for url in urls:
        try:
            if show_progress:
                print(f"正在下载{label}...")
            with requests.get(url, stream=True, timeout=(15, 120)) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                downloaded = 0
                with open(part_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1 << 20):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if show_progress and total > 0:
                            percent = downloaded / total * 100
                            sys.stdout.write(f"\r模型下载: {percent:.1f}%")
                            sys.stdout.flush()
                if show_progress and total > 0:
                    print()
            os.replace(part_path, dest)
            return
        except Exception as exc:  # 尝试下一个镜像
            last_error = exc
            if os.path.exists(part_path):
                os.remove(part_path)
    raise RuntimeError(f"下载{label}失败: {last_error}")


def ensure_whisper_turbo_model(models_root: str = "models", show_progress: bool = True) -> str:
    """确保 Whisper turbo ONNX 模型文件齐全，返回模型目录路径。"""
    model_dir = os.path.join(models_root, WHISPER_MODEL_DIR_NAME)
    os.makedirs(model_dir, exist_ok=True)
    for filename in WHISPER_MODEL_FILES:
        dest = os.path.join(model_dir, filename)
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            continue
        urls = tuple(f"{base}/{filename}" for base in WHISPER_MODEL_BASE_URLS)
        _download_file(
            urls,
            dest,
            show_progress,
            f"日语增强识别模型 {filename}（首次约 1GB）",
        )
    return model_dir


def ensure_vad_model(models_root: str = "models", show_progress: bool = True) -> str:
    """确保 silero VAD 模型存在，返回模型路径。"""
    os.makedirs(models_root, exist_ok=True)
    vad_path = os.path.join(models_root, "silero_vad.onnx")
    if os.path.isfile(vad_path) and os.path.getsize(vad_path) > 0:
        return vad_path
    _download_file(
        (VAD_MODEL_URL,),
        vad_path,
        show_progress,
        "语音活动检测模型（约 2MB）",
    )
    return vad_path


def _normalize_samples(samples: np.ndarray) -> Tuple[np.ndarray, float]:
    """把整体音量提到接近满幅，改善小声 vlog 的识别效果。"""
    if len(samples) == 0:
        return samples, 1.0
    peak = float(np.max(np.abs(samples)))
    if peak <= 1e-6:
        return samples, 1.0
    target = 0.9
    gain = min(target / peak, 50.0)
    if gain <= 1.05:
        return samples.astype(np.float32), 1.0
    return (samples * gain).astype(np.float32), gain


def _detect_speech_segments(
    samples: np.ndarray,
    sample_rate: int,
    vad_model_path: str,
) -> List[Tuple[float, float]]:
    """用 silero VAD 检测语音区间，返回 [(start_sec, end_sec)]。"""
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = vad_model_path
    cfg.silero_vad.threshold = 0.35
    cfg.silero_vad.min_silence_duration = 0.4
    cfg.silero_vad.min_speech_duration = MIN_SPEECH_SECONDS
    cfg.silero_vad.max_speech_duration = MAX_CHUNK_SECONDS
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = sample_rate
    cfg.num_threads = 2
    cfg.provider = "cpu"

    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
    raw_segments: List[Tuple[float, float]] = []
    window = 512
    for offset in range(0, len(samples), window):
        vad.accept_waveform(samples[offset:offset + window])
        while not vad.empty():
            seg = vad.front
            start = seg.start / sample_rate
            end = (seg.start + len(seg.samples)) / sample_rate
            raw_segments.append((start, end))
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        start = seg.start / sample_rate
        end = (seg.start + len(seg.samples)) / sample_rate
        raw_segments.append((start, end))
        vad.pop()

    total = len(samples) / sample_rate
    segments = []
    for start, end in raw_segments:
        # 前后留一点缓冲，避免 VAD 边界吃掉首尾音节
        start = max(0.0, start - 0.15)
        end = min(total, end + 0.15)
        if end - start >= MIN_SPEECH_SECONDS:
            segments.append((start, end))
    return segments


def _meaningful_text(text: str) -> str:
    return "".join(ch for ch in text if not ch.isspace() and ch not in FILLER_CHARS)


def _is_hallucination(text: str, duration: float) -> bool:
    """过滤明显的空文本、纯标点和长时间沉默导致的重复幻觉。"""
    if not _meaningful_text(text):
        return True
    if duration > 0 and len(text) / max(duration, 0.1) > 30:
        return True
    if re.search(r"(.{3,20})\1{3,}", text):
        return True
    return False


def _preprocess_audio_whisper(
    samples: np.ndarray,
    sample_rate: int,
) -> Tuple[np.ndarray, float]:
    """选项 8 专用音频预处理：高通滤波 + 稳健音量归一化。

    使用 99.5 分位峰值而不是绝对最大值，避免偶发爆音/碰撞声把整段语音压小。
    """
    data = np.asarray(samples, dtype=np.float32)
    if data.size == 0:
        return data, 1.0
    try:
        from scipy.signal import butter, sosfilt

        if sample_rate > 160 and 80.0 < sample_rate / 2:
            sos = butter(2, 80.0 / (sample_rate / 2), btype="highpass", output="sos")
            data = sosfilt(sos, data).astype(np.float32)
    except Exception:
        pass
    data = data - float(np.mean(data))
    abs_data = np.abs(data)
    peak = float(np.percentile(abs_data, 99.5))
    rms = float(np.sqrt(np.mean(np.square(data))))
    if peak <= 1e-6 or rms <= 1e-6:
        return data, 1.0
    target_rms = 0.10
    gain = min(target_rms / rms, 0.92 / peak, 30.0)
    if gain <= 1.05:
        return data, 1.0
    out = np.clip(data * gain, -0.98, 0.98).astype(np.float32)
    return out, gain


def _normalize_segment_loudness(
    part: np.ndarray,
    max_gain: float = 3.0,
    target_rms: float = 0.08,
) -> np.ndarray:
    """对单个语音片段做局部音量补偿，避免小声段落被 Whisper 漏掉。"""
    if len(part) == 0:
        return part
    data = np.asarray(part, dtype=np.float32)
    abs_data = np.abs(data)
    peak = float(np.percentile(abs_data, 99.5))
    rms = float(np.sqrt(np.mean(np.square(data))))
    if peak <= 1e-6 or rms <= 1e-6:
        return data
    gain = min(target_rms / rms, 0.92 / peak, max_gain)
    if gain <= 1.1:
        return data
    return np.clip(data * gain, -0.98, 0.98).astype(np.float32)


def _detect_speech_segments_whisper(
    samples: np.ndarray,
    sample_rate: int,
    vad_model_path: str,
) -> List[Tuple[float, float]]:
    """选项 8 专用 VAD：更低的语音阈值 + 合并短停顿，保留完整句上下文。"""
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = vad_model_path
    cfg.silero_vad.threshold = 0.28
    cfg.silero_vad.min_silence_duration = 0.35
    cfg.silero_vad.min_speech_duration = 0.25
    cfg.silero_vad.max_speech_duration = WHISPER_MAX_CHUNK_SECONDS
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = sample_rate
    cfg.num_threads = 2
    cfg.provider = "cpu"

    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
    raw_segments: List[Tuple[float, float]] = []
    window = 512
    for offset in range(0, len(samples), window):
        vad.accept_waveform(samples[offset:offset + window])
        while not vad.empty():
            seg = vad.front
            start = seg.start / sample_rate
            end = (seg.start + len(seg.samples)) / sample_rate
            raw_segments.append((start, end))
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        start = seg.start / sample_rate
        end = (seg.start + len(seg.samples)) / sample_rate
        raw_segments.append((start, end))
        vad.pop()

    total = len(samples) / sample_rate
    padded: List[List[float]] = []
    for start, end in raw_segments:
        start = max(0.0, start - 0.25)
        end = min(total, end + 0.25)
        if end - start >= 0.25:
            padded.append([start, end])

    # 合并间隔很短/因缓冲重叠的片段，避免把一句话切成失去上下文的碎片
    merged: List[List[float]] = []
    for start, end in padded:
        if not merged:
            merged.append([start, end])
            continue
        prev = merged[-1]
        if (
            start <= prev[1] + 0.25
            and max(end, prev[1]) - prev[0] <= WHISPER_MAX_CHUNK_SECONDS
        ):
            prev[1] = max(prev[1], end)
        else:
            merged.append([start, end])
    return [(round(start, 3), round(end, 3)) for start, end in merged]


def _is_hallucination_whisper(text: str, duration: float) -> bool:
    """选项 8 更严格的幻觉检测：更低的语速上限 + 更短片段的循环文本。"""
    if _is_hallucination(text, duration):
        return True
    meaningful = _meaningful_text(text)
    if duration > 0 and len(meaningful) / max(duration, 0.1) > WHISPER_MAX_CHARS_PER_SECOND:
        return True
    if re.search(r"(.{2,12})\1{3,}", text):
        return True
    return False


def _text_key(text: str) -> str:
    """用于判断相邻片段是否重复的文本归一化 key。"""
    return re.sub(
        r"[\s。、，,.!?！？…・~～\-—「」『』（）()\"'“”]+",
        "",
        text or "",
    )


def _filter_consecutive_duplicates(
    segments: List[Dict],
    last_key: str,
) -> Tuple[List[Dict], str]:
    """丢弃与上一片段完全相同的长文本，减少 Whisper 连续重复幻觉。"""
    kept: List[Dict] = []
    current = last_key
    for seg in segments:
        key = _text_key(seg.get("text", ""))
        if key and len(key) >= 4 and key == current:
            continue
        kept.append(seg)
        if key:
            current = key
    return kept, current


def _split_unit_text(text: str) -> List[str]:
    """把一段文本切成适合作为一条字幕的小段。"""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    sentences = re.findall(r"[^。！？!?]+[。！？!?」』”’）)]*", text)
    pieces: List[str] = []
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence) <= MAX_SUBTITLE_CHARS:
            pieces.append(sentence)
            continue
        # 超长句子先按逗号切，再按字数硬切
        comma_parts = re.findall(r"[^、，,]+[、，,]*", sentence)
        for part in comma_parts:
            part = part.strip()
            if not part:
                continue
            while len(part) > MAX_SUBTITLE_CHARS:
                pieces.append(part[:MAX_SUBTITLE_CHARS])
                part = part[MAX_SUBTITLE_CHARS:]
            if part:
                pieces.append(part)
    return pieces


def _split_with_timing(text: str, start: float, end: float) -> List[Dict]:
    """按字数比例分配时间，返回 [{start, end, text}]。"""
    pieces = _split_unit_text(text)
    if not pieces:
        return []
    if end <= start:
        end = start + 0.2
    weights = [max(1, len(_meaningful_text(piece))) for piece in pieces]
    total_weight = sum(weights)
    results: List[Dict] = []
    cursor = start
    total_duration = end - start
    for idx, (piece, weight) in enumerate(zip(pieces, weights)):
        ratio = weight / total_weight
        piece_duration = total_duration * ratio
        piece_start = cursor
        piece_end = end if idx == len(pieces) - 1 else cursor + piece_duration
        cursor = piece_end
        # 单条字幕超过最长时长时按字数再拆
        max_parts = max(1, int(np.ceil((piece_end - piece_start) / MAX_SUBTITLE_SECONDS)))
        if max_parts > 1:
            sub_len = max(1, len(piece) // max_parts)
            offset = 0
            sub_duration = (piece_end - piece_start) / max_parts
            for sub_idx in range(max_parts):
                sub_text = piece[offset:offset + sub_len] if sub_idx < max_parts - 1 else piece[offset:]
                offset += sub_len
                if not sub_text.strip():
                    continue
                sub_start = piece_start + sub_idx * sub_duration
                sub_end = piece_end if sub_idx == max_parts - 1 else sub_start + sub_duration
                if sub_end - sub_start >= 0.05:
                    results.append({
                        "start": round(sub_start, 2),
                        "end": round(sub_end, 2),
                        "text": sub_text.strip(),
                    })
        elif piece_end - piece_start >= 0.05:
            results.append({
                "start": round(piece_start, 2),
                "end": round(piece_end, 2),
                "text": piece.strip(),
            })
    return results


def _result_to_segments(result, chunk_start: float, chunk_end: float) -> List[Dict]:
    """把 Whisper 结果转换成字幕片段，优先使用句级时间戳。"""
    texts = getattr(result, "segment_texts", None) or []
    starts = getattr(result, "segment_timestamps", None) or []
    durations = getattr(result, "segment_durations", None) or []
    raw_items = []
    if texts and len(texts) == len(starts) == len(durations):
        for text, seg_start, seg_duration in zip(texts, starts, durations):
            start = chunk_start + max(0.0, float(seg_start))
            end = min(chunk_end, start + max(0.05, float(seg_duration)))
            raw_items.append((start, end, text or ""))
    else:
        text = (result.text or "").strip()
        if text:
            raw_items.append((chunk_start, chunk_end, text))

    segments: List[Dict] = []
    for start, end, text in raw_items:
        text = (text or "").strip()
        if not text or _is_hallucination_whisper(text, end - start):
            continue
        segments.extend(_split_with_timing(text, start, end))
    return segments


def transcribe_local_file_whisper_ja(
    file_path: str,
    show_progress: bool = True,
    models_root: str = "models",
) -> List[Dict]:
    """用音量归一化 + VAD + Whisper turbo 识别日语本地媒体，返回 [{start, end, text}]。"""
    model_dir = ensure_whisper_turbo_model(models_root, show_progress)
    vad_model_path = ensure_vad_model(models_root, show_progress)

    if show_progress:
        print("  正在加载 Whisper 日语增强模型...")
    recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=os.path.join(model_dir, "turbo-encoder.int8.onnx"),
        decoder=os.path.join(model_dir, "turbo-decoder.int8.onnx"),
        tokens=os.path.join(model_dir, "turbo-tokens.txt"),
        language="ja",
        task="transcribe",
        num_threads=min(6, os.cpu_count() or 4),
        decoding_method="greedy_search",
        enable_token_timestamps=False,
        enable_segment_timestamps=True,
    )

    wav_path = extract_audio_file(file_path, show_progress)
    samples, sample_rate = read_wav_to_samples(wav_path)
    samples, gain = _preprocess_audio_whisper(samples, sample_rate)
    if show_progress and gain > 1.05:
        print(f"  检测到音量偏小/动态范围大，已自动归一化音量（约 {gain:.1f} 倍）")

    speech_segments = _detect_speech_segments_whisper(samples, sample_rate, vad_model_path)
    if not speech_segments:
        # 极少数情况下 VAD 没检测到，兜底按 28 秒切块，避免整段丢失
        if show_progress:
            print("  ⚠ 未检测到明显语音段，改用整段切分兜底")
        total = len(samples) / sample_rate
        speech_segments = []
        offset = 0.0
        while offset < total:
            speech_segments.append(
                (offset, min(total, offset + WHISPER_MAX_CHUNK_SECONDS))
            )
            offset += WHISPER_MAX_CHUNK_SECONDS
    elif show_progress:
        print(f"  检测到 {len(speech_segments)} 个语音片段，开始识别...")

    total_segments = len(speech_segments)
    results: List[Dict] = []
    last_key = ""
    for idx, (start, end) in enumerate(speech_segments, 1):
        if end - start > WHISPER_MAX_CHUNK_SECONDS:
            end = start + WHISPER_MAX_CHUNK_SECONDS
        part = samples[int(start * sample_rate):int(end * sample_rate)]
        if len(part) == 0:
            continue
        part = _normalize_segment_loudness(part)
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, part)
        recognizer.decode_stream(stream)
        chunk_segments = _result_to_segments(stream.result, start, end)
        if not chunk_segments and end - start >= 0.5:
            # 对非常小声的片段再放大一次重试，提升弱语音召回
            retry_part = _normalize_segment_loudness(
                part, max_gain=8.0, target_rms=0.15
            )
            retry_stream = recognizer.create_stream()
            retry_stream.accept_waveform(sample_rate, retry_part)
            recognizer.decode_stream(retry_stream)
            chunk_segments = _result_to_segments(retry_stream.result, start, end)
        chunk_segments, last_key = _filter_consecutive_duplicates(
            chunk_segments, last_key
        )
        results.extend(chunk_segments)
        if show_progress:
            percent = idx / total_segments * 100
            sys.stdout.write(f"\r增强识别进度: {percent:.1f}% ({idx}/{total_segments})")
            sys.stdout.flush()

    if show_progress:
        print()
    return results
