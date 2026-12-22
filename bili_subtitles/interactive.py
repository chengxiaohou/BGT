"""B站视频字幕工具 - 交互模式（中文界面）。

运行方式：
    python -m bili_subtitles.interactive
"""

import datetime
import json
import os
import re
import select
import subprocess
import sys
import time
import urllib.parse

try:
    import termios
    import tty
except ImportError:  # Windows 没有 termios，退回需要回车的输入
    termios = None
    tty = None

from .cli import process_video
from .space import search_up, get_up_videos
from .backup import upload_gist, download_gist
from .translate import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_VARIANT,
    VARIANT_LABELS,
    translate_segments,
)
from .transcriber import (
    save_as_srt,
    build_output_filename,
    build_txt_header,
    parse_srt_text,
    update_srt_texts,
)


OUTPUT_DIR = "output"
OUTPUT_MODES = {"txt": "仅txt", "srt": "仅srt", "both": "txt + srt"}
SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".bili-subtitles.json")

# 测试性功能：本地媒体文件直接转字幕（目前仅日语）
LOCAL_MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".m4v", ".webm", ".ts", ".m4a", ".mp3", ".aac", ".wav", ".flac"}


BANNER = """==============================================
    B站视频字幕工具 · 交互模式
==============================================
  B站视频
  1. B站视频链接转字幕
  2. 查看UP主投稿
  3. 关注UP主管理
  4. 设置登录Cookie
  5. 设置输出格式
  g. Gist备份 / 恢复
  ----------------------------------------------
  本地文件
  6. 本地文件转字幕（日语）
  7. 本地文件转中文字幕（日语→中文）
  8. 本地文件转中文字幕（Whisper turbo 增强）
  9. 本地文件转中文字幕（MLX Whisper 增强）
  10. 修复补充翻译
  11. 单句翻译（日语→中文）
  t. 翻译设置（日语→中文）
  ----------------------------------------------
  h. 查看帮助
  0. 退出
=============================================="""

HELP = """可用命令:
  【B站视频】
  1. B站视频链接转字幕   粘贴B站链接，生成字幕并保存到 output/
  2. 查看UP主投稿   列出已关注 UP 主，选择后查看最新投稿并提取字幕
  3. 关注UP主管理   添加关注、查看列表、取消关注
  4. 设置登录Cookie  指定 cookies.txt 路径，用于获取AI字幕
  5. 设置输出格式   仅txt / 仅srt / 两者都要（仅用于B站视频）
  g. Gist备份 / 恢复   备份关注列表、提取记录和 Cookie 到 GitHub Gist

  【本地文件】
  6. 本地文件转字幕   输入本地媒体文件路径，只输出日语字幕 <视频名>.ja.srt（保存在视频同目录）
  7. 本地文件转中文字幕   日语识别后逐条翻译，输出日文 <视频名>.ja.srt 与中文 <视频名>.srt；中文字幕与视频同名，播放器可自动识别；已有日文字幕会自动跳过识别
  8. 本地文件转中文字幕（Whisper turbo 增强）   音量归一化 + silero VAD + Whisper turbo ONNX（sherpa-onnx，本地 CPU 推理）；输出 <视频名>.enhanced.ja.srt 与 <视频名>.srt
  9. 本地文件转中文字幕（MLX Whisper 增强）   音量归一化 + silero VAD + mlx-whisper（Apple Silicon Metal 加速）；输出 <视频名>.mlx.ja.srt 与 <视频名>.mlx.zh.srt，测试期间与选项 7/8 输出分开保存
  10. 修复补充翻译   对之前未翻译的条目重新翻译并回填到中文字幕
  11. 单句翻译（日语→中文）   输入一句日语，使用当前翻译设置中的本地模型即时输出中文，不生成文件
  t. 翻译设置   本地翻译模型（Ollama 等 OpenAI 兼容接口）与译文语言（简体/繁体）

  本地文件字幕均保存在视频文件同目录；常规与 Whisper turbo 增强的中文字幕与视频同名 <视频名>.srt，便于播放器自动加载。

  h. 查看帮助
  0. 退出

提示: 不选菜单也可以直接粘贴 B站链接或本地媒体路径"""


def _discard_pending_input(fd: int, timeout: float = 0.08) -> None:
    """丢掉单键执行后残留的回车等输入，避免污染下一步的输入提示。"""
    try:
        while select.select([fd], [], [], timeout)[0]:
            if not os.read(fd, 1):
                break
    except OSError:
        pass


def _instant_digits(count: int) -> set:
    """可单键立即执行的数字：不会成为其它选项前缀的数字。

    列表超过 9 项时，1 可能是 10、11 的前缀，需要回车确认；
    0 表示返回，永远不会是其它选项的前缀，始终立即执行。
    """
    if count <= 9:
        return set("0123456789")
    values = [str(i) for i in range(count + 1)]  # 0 表示返回
    return {
        str(d) for d in range(10)
        if not any(v != str(d) and v.startswith(str(d)) for v in values)
    }


def _read_menu_command(
    prompt: str,
    instant=True,
    instant_sequences=None,
    instant_letters=None,
) -> str:
    """读菜单命令。

    instant=True：任意单个数字键按下即执行（数字是唯一解）。
    instant=数字集合：只有集合内的数字按下即执行，其余数字需回车
    （列表超过 9 项时，1 可能是 10 的前缀，不能立即执行）。
    instant_sequences：多字符指令集合，输入完整后也可直接执行（如 10）。
    instant_letters：单字母指令集合，按下后直接执行，无需回车（如 g/t/h）。
    instant=False：所有输入都按回车确认。
    非数字、非 instant_letters 输入（如粘贴链接、路径）始终按回车确认。
    """
    if termios is None or not sys.stdin.isatty():
        return input(prompt).strip()

    sys.stdout.write(prompt)
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    buf = bytearray()
    try:
        tty.setraw(fd)
        while True:
            data = os.read(fd, 1)
            if not data:
                raise EOFError
            if data == b"\x03":  # Ctrl-C
                raise KeyboardInterrupt
            if data == b"\x04":  # Ctrl-D
                raise EOFError
            if data in (b"\r", b"\n"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return buf.decode("utf-8", "ignore").strip()
            if data in (b"\x7f", b"\x08"):  # 退格
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            buf.extend(data)
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            # 单个数字即唯一解，按下就直接执行，无需回车
            if len(buf) == 1 and data.isdigit():
                key = data.decode()
                if instant is True or (
                    isinstance(instant, (set, frozenset)) and key in instant
                ):
                    _discard_pending_input(fd)
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    return key
            # 单字母指令（g/t/h/q）也按下即执行
            if len(buf) == 1 and data.isalpha():
                key = data.decode("utf-8", "ignore")
                if instant_letters and key.lower() in instant_letters:
                    _discard_pending_input(fd)
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    return key.lower()
            if instant_sequences and buf.decode("utf-8", "ignore") in instant_sequences:
                key = buf.decode("utf-8", "ignore")
                _discard_pending_input(fd)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return key
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _default_cookies() -> str:
    """自动使用当前目录下的 cookies.txt（如果存在）。"""
    path = os.path.join(os.getcwd(), "cookies.txt")
    return path if os.path.isfile(path) else None


def _load_settings() -> dict:
    """读取本地保存的设置（输出格式、Cookie路径等）。"""
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_settings(settings: dict) -> None:
    """把设置保存到本地文件，让下次启动能记住。"""
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _reveal_in_finder(path: str) -> bool:
    """在 macOS 访达中打开并选中该文件，成功返回 True。"""
    if sys.platform != "darwin":
        return False
    try:
        subprocess.run(["open", "-R", path], check=True)
        return True
    except Exception:
        return False


def _save_results(
    text: str,
    segments,
    srt_content,
    title: str,
    uploader: str,
    pubdate,
    output_mode: str,
):
    """按输出模式保存文件，返回 (txt_path, srt_path)，不打印路径。"""
    out_dir = os.path.join(os.getcwd(), OUTPUT_DIR)
    os.makedirs(out_dir, exist_ok=True)
    safe_title = build_output_filename(title, uploader, pubdate)

    txt_path = None
    if output_mode in ("txt", "both"):
        txt_path = os.path.join(out_dir, f"{safe_title}.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(build_txt_header(title, uploader, pubdate) + text)

    srt_path = None
    if output_mode in ("srt", "both") and (segments or srt_content):
        srt_path = os.path.join(out_dir, f"{safe_title}.srt")
        if segments:
            save_as_srt(segments, srt_path)
        else:
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(srt_content)
    return txt_path, srt_path


def _local_output_dir(path: str) -> str:
    """本地媒体的输出目录：视频文件所在目录。"""
    return os.path.dirname(os.path.abspath(path))


def _display_path(path: str) -> str:
    """用相对当前目录的路径展示文件，方便用户直接看到位置。"""
    try:
        return os.path.relpath(path, os.getcwd())
    except ValueError:
        return path


def _translation_variant(settings: dict) -> str:
    """读取译文语言设置，默认简体中文。"""
    variant = settings.get("translate_variant", DEFAULT_VARIANT)
    return variant if variant in VARIANT_LABELS else DEFAULT_VARIANT


def _register_todo(settings: dict, todo_path: str) -> None:
    """记录本地待修复文件路径，便于选项 10 在任意视频目录下找回。"""
    paths = settings.get("pending_todo_files")
    if not isinstance(paths, list):
        paths = []
    abs_path = os.path.abspath(todo_path)
    if abs_path not in {os.path.abspath(p) for p in paths if isinstance(p, str)}:
        paths.append(abs_path)
        settings["pending_todo_files"] = paths
        _save_settings(settings)


def _unregister_todo(settings: dict, todo_path: str) -> None:
    """从设置中移除已清理的待修复记录。"""
    paths = settings.get("pending_todo_files")
    if not isinstance(paths, list):
        return
    abs_path = os.path.abspath(todo_path)
    remaining = [
        p for p in paths
        if isinstance(p, str) and os.path.abspath(p) != abs_path
    ]
    if len(remaining) != len(paths):
        settings["pending_todo_files"] = remaining
        _save_settings(settings)


def _output_paths(title: str, suffix: str = "", out_dir: str = None, zh_suffix: str = None) -> tuple:
    """返回 (中文 SRT 路径, 待修复记录路径)。

    中文字幕默认与视频同名（<视频名>.srt），方便播放器自动识别；
    测试中的 MLX 增强方案通过 zh_suffix 输出独立文件，避免覆盖其他方案产物。
    """
    safe_title = build_output_filename(title, "", None)
    if out_dir is None:
        out_dir = os.path.join(os.getcwd(), OUTPUT_DIR)
    os.makedirs(out_dir, exist_ok=True)
    if zh_suffix is None:
        zh_path = os.path.join(out_dir, f"{safe_title}.srt")
    else:
        zh_path = os.path.join(out_dir, f"{safe_title}{zh_suffix}.zh.srt")
    return (
        zh_path,
        os.path.join(out_dir, f"{safe_title}{suffix}.zh.todo.json"),
    )


def _save_chinese_subtitles(
    segments,
    title: str,
    settings: dict,
    suffix: str = "",
    out_dir: str = None,
    zh_suffix: str = None,
) -> None:
    """把日文字幕逐条译成中文并另存为 .zh.srt；个别失败会记录并继续。"""
    if not segments or not settings.get("translate_enabled", True):
        return
    base_url = settings.get("translate_base_url") or DEFAULT_BASE_URL
    model = settings.get("translate_model") or DEFAULT_MODEL
    chinese_variant = _translation_variant(settings)
    print(f"  正在生成中文字幕（本地模型 {model}，{VARIANT_LABELS[chinese_variant]}）...")
    zh_segments, error = translate_segments(
        segments,
        base_url=base_url,
        model=model,
        chinese_variant=chinese_variant,
    )
    failed = [i for i, seg in enumerate(zh_segments) if not seg.get("text")]
    translated = len(segments) - len(failed)
    if translated == 0:
        print(f"  ⚠ 中文字幕未生成: {error or '全部条目翻译失败'}")
        return

    # 未翻译条目先用日文原文占位，保证中文字幕的时间轴和条数与日文一致
    for i in failed:
        zh_segments[i]["text"] = segments[i]["text"]

    zh_path, todo_path = _output_paths(title, suffix, out_dir, zh_suffix)
    save_as_srt(zh_segments, zh_path)
    if failed:
        todo = {
            "title": title,
            "zh_srt": os.path.basename(zh_path),
            "items": [
                {
                    "index": i,
                    "start": segments[i]["start"],
                    "end": segments[i]["end"],
                    "text": segments[i]["text"],
                }
                for i in failed
            ],
        }
        with open(todo_path, "w", encoding="utf-8") as f:
            json.dump(todo, f, ensure_ascii=False, indent=2)
        _register_todo(settings, todo_path)
        print(
            f"  ⚠ 中文字幕已生成: {_display_path(zh_path)}"
            f"（已翻译 {translated}/{len(segments)} 条）"
        )
        print(
            f"    未翻译 {len(failed)} 条已记录到 {os.path.basename(todo_path)}，"
            "将自动尝试修复一次（仍失败可用选项 10）"
        )
        if error:
            print(f"    最后一次错误: {error}")
        print("  正在自动尝试修复未翻译条目...")
        _repair_todo_file(todo_path, settings)
    else:
        if os.path.isfile(todo_path):
            os.remove(todo_path)
        _unregister_todo(settings, todo_path)
        print(f"  ✓ 中文字幕已生成: {_display_path(zh_path)}（{len(zh_segments)} 条）")


def _repair_todo_file(todo_path: str, settings: dict) -> None:
    """重新翻译一条待修复记录中的条目，并回填到对应 .zh.srt。"""
    print()
    try:
        with open(todo_path, encoding="utf-8") as f:
            todo = json.load(f)
    except (OSError, ValueError) as exc:
        print(f"  ✗ 读取待修复记录失败: {exc}")
        print()
        return

    items = todo.get("items") or []
    if not items:
        os.remove(todo_path)
        _unregister_todo(settings, todo_path)
        print("  ✓ 记录为空，无需修复")
        print()
        return
    todo_dir = os.path.dirname(os.path.abspath(todo_path))
    zh_path = os.path.join(todo_dir, todo.get("zh_srt") or "")
    if not os.path.isfile(zh_path):
        print(f"  ✗ 找不到中文字幕文件: {os.path.basename(zh_path)}，无法回填")
        print()
        return

    base_url = settings.get("translate_base_url") or DEFAULT_BASE_URL
    model = settings.get("translate_model") or DEFAULT_MODEL
    chinese_variant = _translation_variant(settings)
    print(
        f"  正在修复 {os.path.basename(zh_path)}，待翻译 {len(items)} 条"
        f"（本地模型 {model}，{VARIANT_LABELS[chinese_variant]}）..."
    )
    segments = [
        {"start": item["start"], "end": item["end"], "text": item["text"]}
        for item in items
    ]
    results, error = translate_segments(
        segments,
        base_url=base_url,
        model=model,
        chinese_variant=chinese_variant,
    )
    updates = {}
    remaining = []
    for item, result in zip(items, results):
        if result.get("text"):
            updates[int(item["index"])] = result["text"]
        else:
            remaining.append(item)
    repaired = len(updates)

    if updates:
        with open(zh_path, encoding="utf-8") as f:
            srt_text = f.read()
        with open(zh_path, "w", encoding="utf-8") as f:
            f.write(update_srt_texts(srt_text, updates))

    if remaining:
        todo["items"] = remaining
        with open(todo_path, "w", encoding="utf-8") as f:
            json.dump(todo, f, ensure_ascii=False, indent=2)
        print(f"  ⚠ 本次修复 {repaired} 条，仍有 {len(remaining)} 条未完成")
        if error:
            print(f"    原因: {error}")
        print(f"    记录保留在 {os.path.basename(todo_path)}，可再次运行选项 10")
    else:
        if os.path.isfile(todo_path):
            os.remove(todo_path)
        _unregister_todo(settings, todo_path)
        print(f"  ✓ 已修复 {repaired} 条并回填到 {_display_path(zh_path)}")
    print()


def _pending_todo_paths(settings: dict) -> list:
    """收集待修复记录：兼容 output/ 旧记录，以及视频同目录的本地记录。"""
    out_dir = os.path.abspath(os.path.join(os.getcwd(), OUTPUT_DIR))
    candidates = []
    if os.path.isdir(out_dir):
        for name in sorted(os.listdir(out_dir)):
            if name.endswith(".zh.todo.json"):
                candidates.append(os.path.join(out_dir, name))

    registry = settings.get("pending_todo_files")
    if isinstance(registry, list):
        valid_registry = []
        for path in registry:
            if not isinstance(path, str):
                continue
            abs_path = os.path.abspath(path)
            if os.path.isfile(abs_path) and abs_path.endswith(".zh.todo.json"):
                valid_registry.append(abs_path)
                candidates.append(abs_path)
        if valid_registry != registry:
            settings["pending_todo_files"] = valid_registry
            _save_settings(settings)

    seen = set()
    result = []
    for path in candidates:
        abs_path = os.path.abspath(path)
        if abs_path not in seen:
            seen.add(abs_path)
            result.append(abs_path)
    return result


def _repair_translations(settings: dict) -> None:
    """选项 10：列出待修复记录，选一个进行补充翻译。"""
    print()
    out_dir = os.path.abspath(os.path.join(os.getcwd(), OUTPUT_DIR))
    todo_paths = _pending_todo_paths(settings)
    if not todo_paths:
        print("  ✓ 没有待修复的翻译记录")
        print()
        return
    if not settings.get("translate_enabled", True):
        print("  ⚠ 中文字幕翻译已在「翻译设置」中停用，请先按 t 启用")
        print()
        return

    print("=== 待修复的中文字幕 ===")
    for i, todo_path in enumerate(todo_paths, 1):
        count = 0
        try:
            with open(todo_path, encoding="utf-8") as f:
                count = len((json.load(f).get("items") or []))
        except (OSError, ValueError):
            pass
        name = os.path.basename(todo_path)
        label = name[:-len(".zh.todo.json")]
        todo_dir = os.path.dirname(todo_path)
        if todo_dir != out_dir:
            label = f"{label}（{_display_path(todo_dir)}）"
        print(f"  {i:>2}. {label}（待修复 {count} 条）")
    print("   0. 返回")
    choice = _read_menu_command("选择要修复的文件> ", instant=_instant_digits(len(todo_paths)))
    if choice in ("0", "", "q"):
        return
    if not choice.isdigit() or not (1 <= int(choice) <= len(todo_paths)):
        print("  ✗ 无效序号")
        print()
        return
    _repair_todo_file(todo_paths[int(choice) - 1], settings)


def _quick_translate(settings: dict) -> None:
    """选项 11（单句翻译）：连续输入日语单句，使用现有翻译能力即时输出中文。"""
    print()
    if not settings.get("translate_enabled", True):
        print("  ⚠ 中文字幕翻译已在「翻译设置」中停用，请先按 t 启用")
        print()
        return
    base_url = settings.get("translate_base_url") or DEFAULT_BASE_URL
    model = settings.get("translate_model") or DEFAULT_MODEL
    chinese_variant = _translation_variant(settings)
    print("  （单句翻译模式：输入 0 或直接回车返回主菜单）")
    while True:
        try:
            raw = input("请输入要翻译的日语> ").strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not raw or raw.lower() in ("0", "q", "quit", "exit", "退出"):
            print()
            return
        print(f"  正在翻译（本地模型 {model}，{VARIANT_LABELS[chinese_variant]}）...")
        results, error = translate_segments(
            [{"start": 0.0, "end": 1.0, "text": raw}],
            base_url=base_url,
            model=model,
            show_progress=False,
            chinese_variant=chinese_variant,
        )
        zh = results[0].get("text") if results else None
        if zh:
            print(f"  中文: {zh}")
        else:
            print(f"  ✗ 翻译失败: {error or '未返回译文'}")
        print()


def _translation_menu(settings: dict) -> None:
    """设置本地翻译接口（OpenAI 兼容）和译文语言（简体/繁体）。"""
    print()
    enabled = settings.get("translate_enabled", True)
    variant = _translation_variant(settings)
    base_url = settings.get("translate_base_url") or DEFAULT_BASE_URL
    model = settings.get("translate_model") or DEFAULT_MODEL
    print(f"  当前: {'已启用' if enabled else '已停用'}")
    print(f"  译文语言: {VARIANT_LABELS[variant]}")
    print(f"  接口: {base_url}")
    print(f"  模型: {model}")
    print(f"  默认用 Ollama：装好后执行 ollama pull {DEFAULT_MODEL}")
    print("  1. 启用并设置接口/模型")
    print("  2. 停用翻译")
    print("  3. 设置译文语言（简体/繁体）")
    print("  0. 返回")
    choice = _read_menu_command("请选择> ")
    if not choice or choice == "0":
        print()
        return
    if choice == "1":
        settings["translate_enabled"] = True
        raw = input(f"接口地址（回车保持 {base_url}）> ").strip().strip("\"'")
        if raw:
            base_url = raw
            settings["translate_base_url"] = raw
        raw = input(f"模型名（回车保持 {model}）> ").strip().strip("\"'")
        if raw:
            model = raw
            settings["translate_model"] = raw
        _save_settings(settings)
        print(f"  ✓ 已保存: 启用 | {VARIANT_LABELS[variant]} | {base_url} | {model}")
    elif choice == "2":
        settings["translate_enabled"] = False
        _save_settings(settings)
        print(f"  ✓ 已保存: 停用 | {VARIANT_LABELS[variant]} | {base_url} | {model}")
    elif choice == "3":
        lang_choice = _read_menu_command(
            "请选择译文语言（1=简体中文 2=繁体中文 0=返回）> "
        )
        mapping = {"1": "simplified", "2": "traditional"}
        if lang_choice in mapping:
            variant = mapping[lang_choice]
            settings["translate_variant"] = variant
            _save_settings(settings)
            print(f"  ✓ 已设置译文语言: {VARIANT_LABELS[variant]}")
        elif lang_choice not in ("0", ""):
            print("  ✗ 无效选择")
    else:
        print("  ✗ 无效选择")
    print()


def _is_local_media(path: str) -> bool:
    """判断是否为本地媒体文件（存在且扩展名匹配）。"""
    ext = os.path.splitext(path)[1].lower()
    return os.path.isfile(path) and ext in LOCAL_MEDIA_EXTS


def _normalize_local_path(raw: str) -> str:
    """去掉引号与 file:// 前缀，方便直接粘贴本地路径。"""
    path = raw.strip().strip("\"'")
    if path.startswith("file://"):
        path = urllib.parse.unquote(path[len("file://"):])
    return path


def _remember_local_path(settings: dict, path: str) -> None:
    """记住最近一次使用的本地视频路径，供下次输入 0 快速复用。"""
    abs_path = os.path.abspath(path)
    if settings.get("last_local_path") != abs_path:
        settings["last_local_path"] = abs_path
        _save_settings(settings)


def _prompt_local_media_path(settings: dict) -> str:
    """读取本地媒体路径；输入 0 时复用上次路径，无效时返回 None。"""
    last_path = settings.get("last_local_path")
    if isinstance(last_path, str) and last_path:
        print(f"  （输入 0 使用上次路径: {last_path}）")
    raw = input("请输入本地媒体文件路径> ").strip()
    if raw == "0":
        if not isinstance(last_path, str) or not last_path:
            print("  ⚠ 还没有上次路径记录")
            return None
        if not _is_local_media(last_path):
            print(f"  ✗ 上次路径已不存在或不是媒体文件: {last_path}")
            return None
        print(f"  ↪ 使用上次路径: {last_path}")
        return last_path
    path = _normalize_local_path(raw)
    if path and _is_local_media(path):
        _remember_local_path(settings, path)
    return path


def _segments_have_japanese(segments) -> bool:
    """粗略判断字幕内容是否为日语（含假名）。"""
    return any(
        re.search(r"[\u3040-\u30ff\u31f0-\u31ff]", seg.get("text", ""))
        for seg in segments
    )


def _read_srt_segments(srt_path: str) -> list:
    try:
        with open(srt_path, encoding="utf-8") as f:
            return parse_srt_text(f.read())
    except OSError:
        return []


def _process_local_file(path: str, show_progress: bool = True) -> tuple:
    """对本地媒体文件做日语语音识别，返回 (text, segments, srt_content, title, uploader, pubdate)。

    若视频同目录下已存在 `<视频名>.ja.srt`，则直接复用，跳过语音识别；
    旧版本的无后缀日文字幕 `<视频名>.srt` 会被自动迁移为 `.ja.srt`。
    """
    from .asr_sherpa import transcribe_local_file_sense_voice

    title = os.path.splitext(os.path.basename(path))[0]
    safe_title = build_output_filename(title, "", None)
    out_dir = _local_output_dir(path)
    ja_srt_path = os.path.join(out_dir, f"{safe_title}.ja.srt")
    legacy_path = os.path.join(out_dir, f"{safe_title}.srt")
    if not os.path.isfile(ja_srt_path) and os.path.isfile(legacy_path):
        legacy_segments = _read_srt_segments(legacy_path)
        # 旧版日文字幕与新中文名冲突，只有确认像日语时才迁移，避免把新中文字幕误当日语
        if legacy_segments and _segments_have_japanese(legacy_segments):
            try:
                os.replace(legacy_path, ja_srt_path)
                print(f"  已将旧版日文字幕迁移为: {os.path.basename(ja_srt_path)}")
            except OSError:
                pass

    if os.path.isfile(ja_srt_path):
        segments = _read_srt_segments(ja_srt_path)
        if segments:
            print(f"  检测到已有日文字幕: {os.path.basename(ja_srt_path)}，跳过语音识别")
            text = "\n".join(seg["text"] for seg in segments)
            return text, segments, None, title, "", None

    print(f"  本地文件转字幕（日语）: {os.path.basename(path)}")
    segments = transcribe_local_file_sense_voice(path, language="ja", show_progress=show_progress)
    text = "\n".join(seg["text"] for seg in segments)
    return text, segments, None, title, "", None


def _save_local_japanese_srt(segments, title: str, suffix: str = ".ja", out_dir: str = None):
    """本地文件只输出日文字幕文件，返回路径；没有片段返回 None。"""
    if not segments:
        return None
    if out_dir is None:
        out_dir = os.path.join(os.getcwd(), OUTPUT_DIR)
    os.makedirs(out_dir, exist_ok=True)
    safe_title = build_output_filename(title, "", None)
    srt_path = os.path.join(out_dir, f"{safe_title}{suffix}.srt")
    save_as_srt(segments, srt_path)
    return srt_path


def _process_local_file_enhanced(path: str, show_progress: bool = True) -> tuple:
    """增强日语识别，返回 (segments, title)；同目录已有增强日文字幕时直接复用。"""
    from .asr_ja_enhanced import transcribe_local_file_whisper_ja

    title = os.path.splitext(os.path.basename(path))[0]
    safe_title = build_output_filename(title, "", None)
    out_dir = _local_output_dir(path)
    ja_srt_path = os.path.join(out_dir, f"{safe_title}.enhanced.ja.srt")
    legacy_path = os.path.join(out_dir, f"{safe_title}.enhanced.srt")
    if not os.path.isfile(ja_srt_path) and os.path.isfile(legacy_path):
        legacy_segments = _read_srt_segments(legacy_path)
        if legacy_segments:
            try:
                os.replace(legacy_path, ja_srt_path)
                print(f"  已将旧版增强日文字幕迁移为: {os.path.basename(ja_srt_path)}")
            except OSError:
                pass

    if os.path.isfile(ja_srt_path):
        segments = _read_srt_segments(ja_srt_path)
        if segments:
            print(f"  检测到已有增强日文字幕: {os.path.basename(ja_srt_path)}，跳过语音识别")
            return segments, title

    print(f"  本地文件增强识别（日语）: {os.path.basename(path)}")
    segments = transcribe_local_file_whisper_ja(path, show_progress=show_progress)
    return segments, title


def _handle_local_file_to_zh_enhanced(path: str, settings: dict) -> None:
    """增强识别本地媒体：日语识别 → 保存日文字幕 → 翻译并保存中文字幕。"""
    print()
    try:
        out_dir = _local_output_dir(path)
        segments, title = _process_local_file_enhanced(path, show_progress=True)
        print()
        srt_path = _save_local_japanese_srt(
            segments, title, suffix=".enhanced.ja", out_dir=out_dir
        )
        if srt_path:
            print(f"  ✓ 增强日文字幕: {_display_path(srt_path)}")
        if not segments:
            print("  ⚠ 未能从该文件识别出文本，未能生成中文字幕")
            print()
            return
        if not settings.get("translate_enabled", True):
            print("  ⚠ 中文字幕翻译已在「翻译设置」中停用")
            print()
            return
        _save_chinese_subtitles(
            segments, title, settings, suffix=".enhanced", out_dir=out_dir
        )
        print()
    except Exception as exc:
        print(f"  ✗ 处理失败: {exc}")
        print()


def _process_local_file_mlx_enhanced(path: str, show_progress: bool = True) -> tuple:
    """MLX Whisper 增强日语识别，返回 (segments, title)；已有结果时直接复用。"""
    from .asr_ja_mlx import transcribe_local_file_mlx_ja

    title = os.path.splitext(os.path.basename(path))[0]
    safe_title = build_output_filename(title, "", None)
    out_dir = _local_output_dir(path)
    ja_srt_path = os.path.join(out_dir, f"{safe_title}.mlx.ja.srt")
    if os.path.isfile(ja_srt_path):
        segments = _read_srt_segments(ja_srt_path)
        if segments:
            print(f"  检测到已有 MLX 日文字幕: {os.path.basename(ja_srt_path)}，跳过语音识别")
            return segments, title

    print(f"  本地文件 MLX 增强识别（日语）: {os.path.basename(path)}")
    segments = transcribe_local_file_mlx_ja(path, show_progress=show_progress)
    return segments, title


def _handle_local_file_to_zh_mlx_enhanced(path: str, settings: dict) -> None:
    """MLX 增强识别本地媒体：日语识别 → 输出独立命名的日文与中文字幕。"""
    print()
    try:
        out_dir = _local_output_dir(path)
        segments, title = _process_local_file_mlx_enhanced(path, show_progress=True)
        print()
        srt_path = _save_local_japanese_srt(
            segments, title, suffix=".mlx.ja", out_dir=out_dir
        )
        if srt_path:
            print(f"  ✓ MLX 日文字幕: {_display_path(srt_path)}")
        if not segments:
            print("  ⚠ 未能从该文件识别出文本，未能生成中文字幕")
            print()
            return
        if not settings.get("translate_enabled", True):
            print("  ⚠ 中文字幕翻译已在「翻译设置」中停用")
            print()
            return
        _save_chinese_subtitles(
            segments,
            title,
            settings,
            suffix=".mlx",
            out_dir=out_dir,
            zh_suffix=".mlx",
        )
        print()
    except Exception as exc:
        print(f"  ✗ 处理失败: {exc}")
        print()


def _handle_local_file(path: str) -> None:
    """处理单个本地媒体文件：识别 → 保存日文字幕，带进度。"""
    print()
    try:
        out_dir = _local_output_dir(path)
        _, segments, _, title, _, _ = _process_local_file(path, show_progress=True)
        print()
        srt_path = _save_local_japanese_srt(segments, title, suffix=".ja", out_dir=out_dir)
        if not srt_path:
            print("  ⚠ 未能从该文件识别出文本，未能生成SRT")
            print()
            return
        _reveal_in_finder(srt_path)
        print(f"  ✓ 字幕已生成: {_display_path(srt_path)}")
        print()
    except Exception as exc:
        print(f"  ✗ 处理失败: {exc}")
        print()


def _handle_local_file_to_zh(path: str, settings: dict) -> None:
    """本地媒体文件：日语识别 → 保存日文字幕 → 翻译并保存中文字幕。"""
    print()
    try:
        out_dir = _local_output_dir(path)
        _, segments, _, title, _, _ = _process_local_file(path, show_progress=True)
        print()
        srt_path = _save_local_japanese_srt(segments, title, suffix=".ja", out_dir=out_dir)
        if srt_path:
            print(f"  ✓ 日文字幕: {_display_path(srt_path)}")
        if not segments:
            print("  ⚠ 未能从该文件识别出文本，未能生成中文字幕")
            print()
            return
        if not settings.get("translate_enabled", True):
            print("  ⚠ 中文字幕翻译已在「翻译设置」中停用")
            print()
            return
        _save_chinese_subtitles(segments, title, settings, out_dir=out_dir)
        print()
    except Exception as exc:
        print(f"  ✗ 处理失败: {exc}")
        print()


def _handle_bilibili_url(url: str, cookies_file: str, output_mode: str, on_saved=None):
    """处理 B 站链接：取字幕/识别 → 保存 → 提示。"""
    print()
    try:
        text, segments, srt_content, title, uploader, pubdate = process_video(
            url, cookies_file=cookies_file, show_progress=True
        )
        print()
        txt_path, srt_path = _save_results(
            text, segments, srt_content, title, uploader, pubdate, output_mode
        )
        reveal_path = txt_path or srt_path
        if reveal_path and not _reveal_in_finder(reveal_path):
            print(f"  ✓ 字幕已生成: {os.path.basename(reveal_path)}（位于 {OUTPUT_DIR}/ 目录）")
        elif reveal_path:
            print(f"  ✓ 字幕已生成: {os.path.basename(reveal_path)}")
        elif output_mode == "srt":
            print("  ⚠ 该视频没有可用的SRT时间轴数据，未能生成SRT")
        if on_saved:
            on_saved(title)
        print()
    except Exception as exc:
        print(f"  ✗ 处理失败: {exc}")
        print()


def _followed_ups(settings: dict) -> list:
    ups = settings.get("followed_ups")
    return ups if isinstance(ups, list) else []


def _save_followed_ups(settings: dict, ups: list) -> None:
    settings["followed_ups"] = ups
    _save_settings(settings)


def _extracted_count(settings: dict) -> int:
    total = 0
    for item in (settings.get("extracted_videos") or {}).values():
        if isinstance(item, dict):
            total += len(item)
    return total


def _mark_extracted(settings: dict, name: str, mid, title: str) -> None:
    """记录某 UP 主的某条投稿已提取（对齐网页版数据结构）。"""
    extracted = settings.get("extracted_videos")
    if not isinstance(extracted, dict):
        extracted = {}
        settings["extracted_videos"] = extracted
    key = f"{name}/{mid}"
    bucket = extracted.get(key)
    if not isinstance(bucket, dict):
        bucket = {}
        extracted[key] = bucket
    bucket[title] = int(time.time() * 1000)
    _save_settings(settings)


def _is_extracted(settings: dict, name: str, mid, title: str) -> bool:
    bucket = (settings.get("extracted_videos") or {}).get(f"{name}/{mid}") or {}
    return bool(bucket.get(title))


def _format_date(timestamp) -> str:
    try:
        return datetime.datetime.fromtimestamp(int(timestamp)).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return "--"


def _print_ups(ups: list) -> None:
    for i, up in enumerate(ups, 1):
        print(f"  {i:>2}. {up.get('name', '未知')} (mid={up.get('mid')})")


def _pick_up(settings: dict):
    """列出关注的 UP 主并让用户选择一个。"""
    ups = _followed_ups(settings)
    if not ups:
        print("  暂无关注的 UP 主，请先添加")
        return None
    _print_ups(ups)
    print("  0. 取消")
    choice = _read_menu_command("输入序号（0 取消）> ", instant=_instant_digits(len(ups)))
    if choice in ("0", "", "q"):
        return None
    if not choice.isdigit() or not (1 <= int(choice) <= len(ups)):
        print("  ✗ 无效序号")
        return None
    return ups[int(choice) - 1]


def _show_up_videos(settings: dict, cookies_file: str, output_mode: str, up: dict) -> None:
    """展示某 UP 主最新投稿；选一个提取字幕，完成后停留在列表可继续。"""
    print(f"  正在获取「{up.get('name')}」的投稿...")
    try:
        videos = get_up_videos(up.get("mid"), cookies_file)
    except Exception as exc:
        print(f"  ✗ {exc}")
        return
    if not videos:
        print("  暂无投稿")
        return

    name, mid = up.get("name"), up.get("mid")
    # 超过 9 条时单数字可能是前缀（如 1 可能想输入 10）需回车；0 始终可单键返回
    instant = _instant_digits(len(videos))
    while True:
        print()
        print(f"=== {name} 的最新投稿（按时间倒序）===")
        for i, video in enumerate(videos, 1):
            status = "已提取" if _is_extracted(settings, name, mid, video["title"]) else "未提取"
            print(
                f"  {i:>2}. {_format_date(video.get('created'))}  "
                f"{video.get('length', ''):>7}  [{status}]  {video['title']}"
            )
        print("   0. 返回上一级")
        print()

        choice = _read_menu_command("输入序号提取字幕（0 返回）> ", instant=instant)
        if choice in ("0", "q"):
            return
        if not choice:
            continue
        if not choice.isdigit() or not (1 <= int(choice) <= len(videos)):
            print("  ✗ 无效序号")
            continue

        video = videos[int(choice) - 1]
        _handle_bilibili_url(
            f"https://www.bilibili.com/video/{video['bvid']}",
            cookies_file,
            output_mode,
            on_saved=lambda _title: _mark_extracted(settings, name, mid, video["title"]),
        )


def _manage_ups(settings: dict, cookies_file: str, output_mode: str) -> None:
    """关注 UP 主管理子菜单。"""
    while True:
        print()
        print("=== 关注 UP 主管理 ===")
        print("  1. 添加关注（名称或空间链接）")
        print("  2. 查看关注列表")
        print("  3. 取消关注")
        print("  0. 返回")
        command = _read_menu_command("> ")

        if command in ("0", "q"):
            return
        if not command:
            continue
        if command == "1":
            keyword = input("UP主名称或空间链接> ").strip()
            if not keyword:
                continue
            print("  搜索中...")
            try:
                up = search_up(keyword, cookies_file)
            except Exception as exc:
                print(f"  ✗ {exc}")
                continue
            ups = _followed_ups(settings)
            if any(str(u.get("mid")) == str(up["mid"]) for u in ups):
                print(f"  该 UP 主已在关注列表: {up.get('name')}")
                continue
            ups.append({
                "mid": up["mid"],
                "name": up.get("name", ""),
                "followedAt": int(time.time() * 1000),
            })
            _save_followed_ups(settings, ups)
            print(f"  ✓ 已关注: {up.get('name')} (mid={up['mid']})")
            continue
        if command == "2":
            ups = _followed_ups(settings)
            print()
            if not ups:
                print("  暂无关注的 UP 主")
            else:
                print(f"=== 关注的 UP 主（{len(ups)} 个）===")
                _print_ups(ups)
            continue
        if command == "3":
            up = _pick_up(settings)
            if not up:
                continue
            confirm = input(f"确定取消关注「{up.get('name')}」？(y/N)> ").strip().lower()
            if confirm == "y":
                ups = [
                    u for u in _followed_ups(settings)
                    if str(u.get("mid")) != str(up.get("mid"))
                ]
                _save_followed_ups(settings, ups)
                print("  ✓ 已取消关注")
            continue
        print("  ✗ 无效指令，请输入 1-3 或 0 返回")


def _view_up_videos(settings: dict, cookies_file: str, output_mode: str) -> None:
    """查看关注 UP 主的投稿：只有一个关注时直接进入，多个则先选 UP 主。"""
    ups = _followed_ups(settings)
    if not ups:
        print("  暂无关注的 UP 主，请先按 3 添加")
        return
    if len(ups) == 1:
        _show_up_videos(settings, cookies_file, output_mode, ups[0])
        return

    while True:
        print()
        print(f"=== 关注的 UP 主（{len(ups)} 个）===")
        _print_ups(ups)
        print("   0. 返回主菜单")
        choice = _read_menu_command("选择 UP 主> ", instant=_instant_digits(len(ups)))
        if choice in ("0", "q"):
            return
        if not choice:
            continue
        if not choice.isdigit() or not (1 <= int(choice) <= len(ups)):
            print("  ✗ 无效序号")
            continue
        _show_up_videos(settings, cookies_file, output_mode, ups[int(choice) - 1])


def _read_cookie_text(cookies_file: str) -> str:
    if not cookies_file or not os.path.isfile(cookies_file):
        return ""
    try:
        with open(cookies_file, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _gist_menu(settings: dict, cookies_file: str) -> str:
    """Gist 备份/恢复子菜单，返回可能被恢复流程更新后的 Cookie 文件路径。"""
    while True:
        token = settings.get("gist_token") or ""
        gist_id = settings.get("gist_id") or ""
        print()
        print("=== Gist 备份 / 恢复 ===")
        print(f"  Token: {'已设置' if token else '未设置'}    Gist ID: {gist_id or '未设置'}")
        print("  1. 设置 GitHub Token")
        print("  2. 设置 Gist ID")
        print("  3. 上传备份")
        print("  4. 下载恢复")
        print("  0. 返回")
        command = _read_menu_command("> ")

        if command in ("0", "q"):
            return cookies_file
        if not command:
            continue
        if command == "1":
            value = input("GitHub Token（ghp_ 开头，需 gist 权限）> ").strip()
            if value:
                settings["gist_token"] = value
                _save_settings(settings)
                print("  ✓ Token 已保存")
            continue
        if command == "2":
            value = input("Gist ID（留空则上传时自动创建）> ").strip()
            settings["gist_id"] = value
            _save_settings(settings)
            print(f"  ✓ Gist ID 已保存: {value or '（未设置）'}")
            continue
        if command == "3":
            data = {
                "followed_ups": _followed_ups(settings),
                "extracted_videos": settings.get("extracted_videos") or {},
                "cookies": _read_cookie_text(cookies_file),
            }
            try:
                new_id = upload_gist(token, gist_id, data)
            except Exception as exc:
                print(f"  ✗ 上传失败: {exc}")
                continue
            settings["gist_id"] = new_id
            _save_settings(settings)
            print(f"  ✓ 上传成功: {new_id}")
            print(
                f"    关注 {len(data['followed_ups'])} 个 UP 主，"
                f"{_extracted_count(settings)} 条提取记录"
            )
            continue
        if command == "4":
            try:
                data = download_gist(gist_id, token)
            except Exception as exc:
                print(f"  ✗ 下载失败: {exc}")
                continue
            if isinstance(data.get("followed_ups"), list):
                settings["followed_ups"] = data["followed_ups"]
            if isinstance(data.get("extracted_videos"), dict):
                settings["extracted_videos"] = data["extracted_videos"]
            cookies = data.get("cookies") or ""
            if cookies:
                target = cookies_file or os.path.join(os.getcwd(), "cookies.txt")
                try:
                    with open(target, "w", encoding="utf-8") as f:
                        f.write(cookies)
                    settings["cookies_file"] = target
                    cookies_file = target
                    print(f"  ✓ Cookie 已恢复到 {target}")
                except OSError as exc:
                    print(f"  ⚠ Cookie 写入失败: {exc}")
            _save_settings(settings)
            print(
                f"  ✓ 恢复完成: {len(_followed_ups(settings))} 个 UP 主，"
                f"{_extracted_count(settings)} 条提取记录"
            )
            continue
        print("  ✗ 无效指令，请输入 1-4 或 0 返回")


def main():
    print(BANNER)
    settings = _load_settings()
    output_mode = settings.get("output_mode", "both")
    if output_mode not in OUTPUT_MODES:
        output_mode = "both"
    cookies_file = settings.get("cookies_file")
    if not cookies_file or not os.path.isfile(cookies_file):
        cookies_file = _default_cookies()
    if cookies_file:
        print("  [登录] 已使用Cookie")
    else:
        print("  [登录] 未设置Cookie，AI字幕可能获取不到")
    print(f"  [B站输出] {OUTPUT_MODES[output_mode]}")
    print()

    show_menu = False
    while True:
        # 从子菜单返回时重新显示主菜单，让用户知道自己回到了主界面
        if show_menu:
            print()
            print(BANNER)
        show_menu = True
        try:
            command = _read_menu_command(
                "请选择功能> ",
                instant=_instant_digits(11),
                instant_sequences={"10", "11"},
                instant_letters={"g", "h", "t", "q"},
            )
        except (KeyboardInterrupt, EOFError):
            print("\n再见！")
            return

        if not command:
            continue

        lower = command.lower()
        if lower in ("0", "q", "quit", "exit", "退出"):
            print("再见！")
            return
        if lower in ("h", "help", "帮助"):
            print(HELP)
            continue
        if lower == "1":
            link = _read_menu_command("请粘贴B站视频链接> ", instant=False)
            if link:
                _handle_bilibili_url(link, cookies_file, output_mode)
            continue
        if lower == "2":
            _view_up_videos(settings, cookies_file, output_mode)
            continue
        if lower == "3":
            _manage_ups(settings, cookies_file, output_mode)
            continue
        if lower == "4":
            path = input("请输入Cookie文件路径> ").strip().strip("\"'")
            if os.path.isfile(path):
                cookies_file = path
                settings["cookies_file"] = path
                _save_settings(settings)
                print("  ✓ 已设置登录Cookie")
            else:
                print(f"  ✗ 找不到文件: {path}")
            continue
        if lower == "5":
            choice = _read_menu_command("请选择B站视频输出格式（1=仅txt 2=仅srt 3=两者都要）> ")
            mapping = {"1": "txt", "2": "srt", "3": "both"}
            if choice in mapping:
                output_mode = mapping[choice]
                settings["output_mode"] = output_mode
                _save_settings(settings)
                print(f"  ✓ 已设置B站视频输出: {OUTPUT_MODES[output_mode]}")
            else:
                print("  ✗ 无效选择，请输入 1、2 或 3")
            continue
        if lower == "6":
            path = _prompt_local_media_path(settings)
            if path is None:
                continue
            if _is_local_media(path):
                _handle_local_file(path)
            else:
                print(f"  ✗ 找不到可用的本地媒体文件: {path}")
            continue
        if lower == "7":
            path = _prompt_local_media_path(settings)
            if path is None:
                continue
            if _is_local_media(path):
                _handle_local_file_to_zh(path, settings)
            else:
                print(f"  ✗ 找不到可用的本地媒体文件: {path}")
            continue
        if lower == "8":
            path = _prompt_local_media_path(settings)
            if path is None:
                continue
            if _is_local_media(path):
                _handle_local_file_to_zh_enhanced(path, settings)
            else:
                print(f"  ✗ 找不到可用的本地媒体文件: {path}")
            continue
        if lower == "9":
            path = _prompt_local_media_path(settings)
            if path is None:
                continue
            if _is_local_media(path):
                _handle_local_file_to_zh_mlx_enhanced(path, settings)
            else:
                print(f"  ✗ 找不到可用的本地媒体文件: {path}")
            continue
        if lower == "10":
            _repair_translations(settings)
            continue
        if lower == "11":
            _quick_translate(settings)
            continue
        if lower == "g":
            cookies_file = _gist_menu(settings, cookies_file)
            continue
        if lower == "t":
            _translation_menu(settings)
            continue
        if command.isdigit():
            print("  ✗ 无效指令，请输入 1-11、g、t、h 或 0 退出")
            continue

        # 本地媒体文件：直接走日语语音识别转字幕（测试性功能）
        local_path = _normalize_local_path(command)
        if _is_local_media(local_path):
            _remember_local_path(settings, local_path)
            _handle_local_file(local_path)
            continue

        _handle_bilibili_url(command, cookies_file, output_mode)


if __name__ == "__main__":
    main()
