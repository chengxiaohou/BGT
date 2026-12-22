"""MLX Whisper 日语增强识别：音量归一化 + VAD 分段 + mlx-whisper。

仅用于 TUI 的 MLX 增强选项，与 Whisper turbo ONNX 增强方案输出分开保存，互不覆盖。
"""

import os
import sys
from typing import Dict, List

from .asr_ja_enhanced import (
    MAX_CHUNK_SECONDS,
    _detect_speech_segments,
    _download_file,
    _is_hallucination,
    _normalize_samples,
    _split_with_timing,
    ensure_vad_model,
)
from .asr_sherpa import extract_audio_file, read_wav_to_samples

MLX_MODEL_REPO = "mlx-community/whisper-large-v3-turbo"
MLX_MODEL_DIR_NAME = "mlx-whisper-large-v3-turbo"
MLX_MODEL_FILES = (
    ("config.json", 50),
    ("weights.safetensors", 1_000_000_000),
)
MLX_MODEL_BASE_URLS = (
    f"https://hf-mirror.com/{MLX_MODEL_REPO}/resolve/main",
    f"https://huggingface.co/{MLX_MODEL_REPO}/resolve/main",
)


def ensure_mlx_whisper_model(models_root: str = "models", show_progress: bool = True) -> str:
    """确保 MLX Whisper turbo 模型文件齐全，返回本地模型目录。"""
    model_dir = os.path.join(models_root, MLX_MODEL_DIR_NAME)
    os.makedirs(model_dir, exist_ok=True)
    for filename, min_size in MLX_MODEL_FILES:
        dest = os.path.join(model_dir, filename)
        if os.path.isfile(dest) and os.path.getsize(dest) >= min_size:
            continue
        urls = tuple(f"{base}/{filename}" for base in MLX_MODEL_BASE_URLS)
        _download_file(
            urls,
            dest,
            show_progress,
            f"MLX Whisper 日语增强模型 {filename}（首次约 1.6GB）",
        )
    return model_dir


def _transcribe_segment_mlx(
    part,
    model_dir: str,
    start: float,
    end: float,
) -> List[Dict]:
    """识别一个 VAD 语音片段，返回相对整段音频的 [{start, end, text}]。"""
    import mlx_whisper

    result = mlx_whisper.transcribe(
        part,
        path_or_hf_repo=model_dir,
        language="ja",
        task="transcribe",
        condition_on_previous_text=False,
        verbose=None,
    )
    segments = result.get("segments") or []
    output: List[Dict] = []
    if not segments:
        text = (result.get("text") or "").strip()
        if text and not _is_hallucination(text, end - start):
            output.extend(_split_with_timing(text, start, end))
        return output

    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        seg_start = start + max(0.0, float(seg.get("start", 0.0)))
        seg_end = min(end, start + max(0.05, float(seg.get("end", end - start))))
        if _is_hallucination(text, seg_end - seg_start):
            continue
        output.extend(_split_with_timing(text, seg_start, seg_end))
    return output


def transcribe_local_file_mlx_ja(
    file_path: str,
    show_progress: bool = True,
    models_root: str = "models",
) -> List[Dict]:
    """用音量归一化 + VAD + MLX Whisper turbo 识别日语本地媒体。"""
    model_dir = ensure_mlx_whisper_model(models_root, show_progress)
    vad_model_path = ensure_vad_model(models_root, show_progress)

    if show_progress:
        print("  正在加载 MLX Whisper 日语增强模型...")

    wav_path = extract_audio_file(file_path, show_progress)
    samples, sample_rate = read_wav_to_samples(wav_path)
    samples, gain = _normalize_samples(samples)
    if show_progress and gain > 1.05:
        print(f"  检测到音量偏小，已自动提升 {gain:.1f} 倍音量")

    speech_segments = _detect_speech_segments(samples, sample_rate, vad_model_path)
    if not speech_segments:
        if show_progress:
            print("  ⚠ 未检测到明显语音段，改用整段切分兜底")
        total = len(samples) / sample_rate
        speech_segments = []
        offset = 0.0
        while offset < total:
            speech_segments.append((offset, min(total, offset + MAX_CHUNK_SECONDS)))
            offset += MAX_CHUNK_SECONDS
    elif show_progress:
        print(f"  检测到 {len(speech_segments)} 个语音片段，开始识别...")

    total_segments = len(speech_segments)
    results: List[Dict] = []
    for idx, (start, end) in enumerate(speech_segments, 1):
        if end - start > MAX_CHUNK_SECONDS:
            end = start + MAX_CHUNK_SECONDS
        part = samples[int(start * sample_rate):int(end * sample_rate)]
        if len(part) == 0:
            continue
        results.extend(_transcribe_segment_mlx(part, model_dir, start, end))
        if show_progress:
            percent = idx / total_segments * 100
            sys.stdout.write(f"\rMLX 识别进度: {percent:.1f}% ({idx}/{total_segments})")
            sys.stdout.flush()

    if show_progress:
        print()
    return results
