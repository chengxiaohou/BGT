"""把日语字幕逐条翻译成中文。

使用本地 OpenAI 兼容接口（默认 Ollama：http://localhost:11434/v1），
不依赖任何付费服务，也不上传音频或字幕到外部服务器。

翻译按批进行，每批都要求模型返回「序号||译文」的逐行结果，
并强制校验序号连续、条数一致，任何一条缺失都会重试，避免漏译。
模型流式输出时，会实时显示当前正在翻译的日文句子和已生成的中文。
单条翻译失败不会终止流程：失败条目 text 返回 None，由调用方记录稍后修复。
"""

import json
import re
import sys

import requests


DEFAULT_BASE_URL = "http://localhost:11434/v1"
DEFAULT_MODEL = "qwen2.5:7b-instruct"
DEFAULT_VARIANT = "simplified"
VARIANT_LABELS = {
    "simplified": "简体中文",
    "traditional": "繁体中文",
}

# 每批翻译的条数。太大会让本地小模型丢条或照抄原文；太小则上下文不足。
BATCH_SIZE = 8

# 每批额外带上前面若干条日文作为上下文，帮助处理省略主语与指代。
CONTEXT_LINES = 3

REQUEST_TIMEOUT = 600

def _build_system_prompt(chinese_variant: str = DEFAULT_VARIANT) -> str:
    if chinese_variant == "traditional":
        target_name = "繁体中文"
        glyph_rule = "译文必须是繁体中文，使用繁体字形（例如：這個、說話、天氣、學校），不得出现简体字。"
        example = "巴爾醬呢"
    else:
        target_name = "简体中文"
        glyph_rule = "译文必须是简体中文。"
        example = "巴尔酱呢"
    return f"""你是日语影视字幕的中文译者。把每条日文字幕译成{target_name}，逐条对应。
这些字幕主要来自日常生活 vlog、两人之间的随性日常对话，不是正式书面语或纪录片旁白；请使用自然、口语化、贴合日常对话情境的中文，结合上下文理解省略的主语、口语缩略和语气词，但不要编造原文没有的信息。
硬性要求：
1. 只输出译文，不合并、不拆分、不增补，条数必须与输入相同。
2. 每行格式固定为「序号||译文」，例如输入「1. こんにちは。」应输出「1||你好。」
3. 序号从 1 开始、连续、与输入一一对应。
4. {glyph_rule}纯数字、与中文写法相同的日文汉字词可以保留原样；含假名的内容必须译成中文，译文不得残留平假名或片假名。
5. 片假名名字/昵称按读音音译成中文，称呼（ちゃん/さん/くん 等）也要译成中文，例如「バルちゃんねえ」应译为「{example}」。
6. 人名、地名、作品名前后一致；数字、时间、否定与疑问语气与原文一致。
7. 不要输出解释、思考过程、标题或代码块。"""


SYSTEM_PROMPT = _build_system_prompt(DEFAULT_VARIANT)


class TranslationError(Exception):
    """翻译失败（接口不可用、连接中断或返回格式异常）。"""


def _iter_deltas(base_url: str, model: str, messages: list):
    """流式请求接口，逐块产出模型新增文本。

    兼容 SSE（Ollama/OpenAI 流式）与不支持流式、直接返回完整 JSON 的服务。
    """
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "stream": True,
    }
    try:
        resp = requests.post(url, json=payload, stream=True, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
    except requests.ConnectionError as exc:
        raise TranslationError(
            f"连不上本地翻译模型（{base_url}）。请先启动 Ollama 并执行 "
            f"`ollama pull {model}`，或在「翻译设置」里改成你本地的接口地址"
        ) from exc
    except requests.RequestException as exc:
        raise TranslationError(f"翻译接口请求失败（{base_url}）：{exc}") from exc

    content_type = resp.headers.get("content-type", "")
    if "event-stream" not in content_type:
        # 服务忽略了 stream 参数，退回一次性解析
        try:
            data = resp.json()
            yield data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise TranslationError(f"翻译接口返回格式异常：{exc}") from exc
        return

    try:
        for raw in resp.iter_lines(decode_unicode=False):
            if not raw:
                continue
            text = raw.decode("utf-8", "replace")
            line = text[5:].strip() if text.startswith("data:") else text.strip()
            if line == "[DONE]":
                break
            try:
                data = json.loads(line)
            except ValueError:
                continue
            for choice in data.get("choices") or []:
                piece = (choice.get("delta") or {}).get("content")
                if piece:
                    yield piece
    except requests.RequestException as exc:
        raise TranslationError(f"翻译接口中断：{exc}") from exc


def _strip_think(text: str) -> str:
    """去掉部分推理模型输出的思考过程。"""
    return re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", text, flags=re.S).strip()


def _one_line(text: str) -> str:
    """把译文压成单行，避免 SRT 里出现换行导致时间轴错乱。"""
    return re.sub(r"\s+", " ", text).strip().strip('"“”')


def _render_stream_line(line: str, source_by_id: dict, active, shown: int, offset: int = 0):
    """把流式中的一行「序号||译文」实时打印出来，返回新的 (当前序号, 已显示长度)。"""
    matched = re.match(r"^\s*(\d+)\s*\|\|\s?", line)
    if not matched:
        return active, shown
    sid = int(matched.group(1))
    body = line[matched.end():]
    if sid != active:
        if active is not None:
            sys.stdout.write("\n")
        sys.stdout.write(f"\n  [{offset + sid}] {source_by_id.get(sid, '')}\n    → ")
        active, shown = sid, 0
    if len(body) > shown:
        sys.stdout.write(body[shown:])
        sys.stdout.flush()
        shown = len(body)
    return active, shown


def _stream_chat(
    base_url: str,
    model: str,
    messages: list,
    source_by_id=None,
    offset: int = 0,
) -> str:
    """流式请求并返回完整内容；source_by_id 不为空时同步打印翻译过程。"""
    parts = []
    pending = ""
    active = None
    shown = 0
    for piece in _iter_deltas(base_url, model, messages):
        parts.append(piece)
        if source_by_id is None:
            continue
        pending += piece
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            active, shown = _render_stream_line(line, source_by_id, active, shown, offset)
            if active is not None:
                sys.stdout.write("\n")
                sys.stdout.flush()
            active, shown = None, 0
        active, shown = _render_stream_line(pending, source_by_id, active, shown, offset)
    if source_by_id is not None and pending.strip():
        active, shown = _render_stream_line(pending, source_by_id, active, shown, offset)
        if active is not None:
            sys.stdout.write("\n")
            sys.stdout.flush()
    return "".join(parts)


def _has_kana(text: str) -> bool:
    return bool(re.search(r"[\u3040-\u30ff\u31f0-\u31ff]", text))


def _same_text_allowed(source: str) -> bool:
    """判断译文与日文原文相同是否合理。

    纯数字、英文、与中文写法相同的日文汉字词（如「学校」「笑」）允许保持原样；
    含假名的内容必须翻译，片假名名字/称呼也要音译成中文，不允许原样保留。
    """
    return not _has_kana(_one_line(source))


def _parse_partial(content: str, expected_ids: list, source_by_id: dict) -> tuple:
    """解析「序号||译文」结果，返回 (有效译文映射, 问题说明或 None)。

    缺失、空译文、照抄日文原文、译文仍残留假名的条目会被剔除；
    其余有效条目仍可正常使用。
    """
    text = _strip_think(content)
    raw = {}
    for line in text.splitlines():
        matched = re.match(r"^\s*(\d+)\s*\|\|\s*(.+?)\s*$", line)
        if not matched:
            continue
        sid = int(matched.group(1))
        zh = _one_line(matched.group(2))
        if zh and sid in expected_ids:
            raw[sid] = zh

    missing = [sid for sid in expected_ids if sid not in raw]
    copied = [
        sid for sid in expected_ids
        if raw.get(sid) == _one_line(source_by_id[sid])
        and not _same_text_allowed(source_by_id[sid])
    ]
    rejected = {}
    for sid in copied:
        rejected[sid] = raw.pop(sid)
    kana_left = [
        sid for sid in expected_ids
        if sid in raw
        and _has_kana(source_by_id[sid])
        and _has_kana(raw[sid])
    ]
    for sid in kana_left:
        rejected[sid] = raw.pop(sid)
    problems = []
    if missing:
        problems.append(f"缺少 {len(missing)} 条译文（序号 {missing}）")
    if copied:
        detail = "；".join(f"[{sid}] {rejected[sid]}" for sid in copied)
        problems.append(
            f"第 {copied} 条照抄了日文原文，未翻译（模型输出: {detail}）"
        )
    if kana_left:
        detail = "；".join(f"[{sid}] {rejected[sid]}" for sid in kana_left)
        problems.append(
            f"第 {kana_left} 条译文仍残留日文假名（模型输出: {detail}）"
        )
    return raw, "；".join(problems) if problems else None


def _translate_batch(
    batch: list,
    context: list,
    base_url: str,
    model: str,
    show_progress: bool = True,
    offset: int = 0,
    chinese_variant: str = DEFAULT_VARIANT,
) -> tuple:
    """翻译一个批次，返回 (成功映射, 错误说明或 None)。

    结果不完整时重试一次，仍缺失则保留已成功条目并返回问题说明，不抛异常。
    """
    expected_ids = list(range(1, len(batch) + 1))
    source_by_id = {i: seg["text"] for i, seg in enumerate(batch, 1)}
    lines = [f"{i}. {seg['text']}" for i, seg in enumerate(batch, 1)]
    user_parts = []
    if context:
        user_parts.append("上文（仅作参考，不要翻译）：\n" + "\n".join(context))
    user_parts.append(
        f"请把下面 {len(batch)} 条日文字幕（日常生活 vlog / 日常对话语境）"
        f"逐条译成中文，严格输出 {len(batch)} 行「序号||译文」：\n"
        + "\n".join(lines)
    )
    messages = [
        {"role": "system", "content": _build_system_prompt(chinese_variant)},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    best = {}
    last_error = None
    for attempt in range(2):
        if attempt and show_progress:
            print("\n  ⚠ 本批结果不完整，正在重试...")
        content = _stream_chat(
            base_url, model, messages, source_by_id if show_progress else None, offset
        )
        mapping, error = _parse_partial(content, expected_ids, source_by_id)
        for sid, zh in mapping.items():
            best.setdefault(sid, zh)
        if error is None:
            if show_progress:
                print()
            return {sid: best[sid] for sid in expected_ids}, None
        last_error = error
        messages = messages + [
            {"role": "assistant", "content": content},
            {
                "role": "user",
                "content": f"上一版结果有问题：{error}。请按要求重发完整结果，"
                f"必须包含序号 1 到 {len(batch)} 的全部 {len(batch)} 条。",
            },
        ]
    if show_progress:
        print()
    return best, last_error


def translate_segments(
    segments: list,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    show_progress: bool = True,
    chinese_variant: str = DEFAULT_VARIANT,
) -> tuple:
    """逐条翻译字幕片段，返回 (results, error)。

    results 与输入等长、时间轴不变；未翻译成功的条目 text 为 None。
    单批出现漏译/照抄时继续翻译后续批次；只有接口连接类错误会中止后续尝试，
    error 为 None 或错误说明。
    """
    if not segments:
        return [], None
    if chinese_variant not in VARIANT_LABELS:
        chinese_variant = DEFAULT_VARIANT

    results = [
        {"start": seg["start"], "end": seg["end"], "text": None}
        for seg in segments
    ]
    total = len(segments)
    fatal_error = None
    last_error = None
    for offset in range(0, total, BATCH_SIZE):
        batch = segments[offset:offset + BATCH_SIZE]
        context = [
            seg["text"] for seg in segments[max(0, offset - CONTEXT_LINES):offset]
        ]
        if show_progress:
            end = offset + len(batch)
            print(f"  第 {offset + 1}-{end} 条（共 {total} 条）")
        try:
            mapping, error = _translate_batch(
                batch,
                context,
                base_url,
                model,
                show_progress=show_progress,
                offset=offset,
                chinese_variant=chinese_variant,
            )
        except TranslationError as exc:
            fatal_error = f"第 {offset + 1} 条起翻译中断：{exc}"
            if show_progress:
                print(f"\n  ⚠ {fatal_error}")
                print(f"    后续 {total - offset} 条记为未翻译，稍后可修复")
                print()
            break
        if error:
            last_error = error

        batch_failed = 0
        for index, seg in enumerate(batch, 1):
            text = mapping.get(index)
            results[offset + index - 1]["text"] = text
            if text is None:
                batch_failed += 1
        if show_progress:
            if batch_failed:
                print(
                    f"  ⚠ 本批有 {batch_failed} 条未翻译（{error}），已记录待修复"
                )
            print(f"  ✓ 已处理 {offset + len(batch)}/{total} 条")
            print()
    if fatal_error:
        return results, fatal_error
    if any(r["text"] is None for r in results):
        return results, last_error
    return results, None
