"""B站空间接口：搜索 UP 主、获取投稿列表（需要 WBI 签名）。"""

import hashlib
import re
import time
import urllib.parse

from curl_cffi import requests

from .bilibili import _HEADERS, _load_cookies

# WBI 签名的混淆表（与 B站前端一致）
_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


def _cookie_string(cookies_file: str = None) -> str:
    """从 Netscape Cookie 文件读取 bilibili Cookie，拼成请求头用的字符串。"""
    if not cookies_file:
        return ""
    try:
        cookies = _load_cookies(cookies_file)
    except Exception:
        return ""
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _headers(cookie: str = "") -> dict:
    headers = dict(_HEADERS)
    headers["Referer"] = "https://space.bilibili.com/"
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _get_json(url: str, cookie: str = "", timeout: int = 15) -> dict:
    # 用 curl_cffi 模拟 Chrome 的 TLS 指纹，否则空间接口会被 B站 WAF 以 412/-352 拦截
    response = requests.get(
        url, headers=_headers(cookie), impersonate="chrome", timeout=timeout
    )
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    return response.json()


def _mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in _MIXIN_KEY_ENC_TAB)[:32]


def _get_wbi_keys(cookie: str = "") -> tuple:
    """获取 WBI 的 img_key / sub_key（nav 接口未登录时仍会返回）。"""
    data = _get_json("https://api.bilibili.com/x/web-interface/nav", cookie)
    wbi_img = (data.get("data") or {}).get("wbi_img") or {}
    img_url = wbi_img.get("img_url") or ""
    sub_url = wbi_img.get("sub_url") or ""
    if not img_url or not sub_url:
        raise ValueError("获取 WBI 密钥失败")
    key = lambda u: u.rsplit("/", 1)[-1].split(".")[0]
    return key(img_url), key(sub_url)


def _encode_wbi(params: dict, img_key: str, sub_key: str) -> str:
    """按 B站规则对参数做 WBI 签名，返回可直接拼到 URL 的查询串。"""
    mixed = _mixin_key(img_key + sub_key)
    signed = dict(params)
    signed["wts"] = int(time.time())
    query = "&".join(
        f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(v), safe='')}"
        for k, v in sorted(signed.items())
    )
    w_rid = hashlib.md5((query + mixed).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={w_rid}"


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def search_up(keyword: str, cookies_file: str = None) -> dict:
    """搜索 UP 主：支持空间链接（按 mid 直查）或名称搜索。

    返回 {"mid", "name", "avatar"}，找不到时抛出 ValueError。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("请输入 UP 主名称或空间链接")

    cookie = _cookie_string(cookies_file)

    mid_match = re.search(r"space\.bilibili\.com/(\d+)", keyword)
    if mid_match:
        mid = mid_match.group(1)
        # 空间接口有概率性风控，带 Cookie 与纯请求头各试两轮；再后备公开 card 接口
        attempts = ([cookie, ""] if cookie else [""]) * 2
        last_error = ""
        for attempt_cookie in attempts:
            for url in (
                f"https://api.bilibili.com/x/space/acc/info?mid={mid}",
                f"https://api.bilibili.com/x/web-interface/card?mid={mid}",
            ):
                try:
                    data = _get_json(url, attempt_cookie)
                except Exception as exc:
                    last_error = str(exc)
                    continue
                info = data.get("data") or {}
                card = info.get("card") or {}
                if data.get("code") == 0 and info:
                    return {
                        "mid": info.get("mid") or card.get("mid") or mid,
                        "name": info.get("name") or card.get("name", ""),
                        "avatar": info.get("face") or card.get("face", ""),
                    }
                last_error = f"code={data.get('code')} {data.get('message', '')}".strip()
        raise ValueError(f"未找到该 UP 主（{last_error or '接口无返回'}）")

    img_key, sub_key = _get_wbi_keys(cookie)
    query = _encode_wbi(
        {"keyword": keyword, "search_type": "bili_user"}, img_key, sub_key
    )
    data = _get_json(
        f"https://api.bilibili.com/x/web-interface/search/type?{query}", cookie
    )
    results = ((data.get("data") or {}).get("result")) or []
    if data.get("code") == 0 and results:
        user = results[0]
        return {
            "mid": user.get("mid"),
            "name": _strip_html(user.get("uname", "")),
            "avatar": user.get("upic", ""),
        }
    raise ValueError("未找到该 UP 主，请检查名称是否正确")


def get_up_videos(mid: int, cookies_file: str = None, page_size: int = 10) -> list:
    """获取 UP 主最新投稿（按发布时间倒序），返回视频信息列表。"""
    if not mid:
        raise ValueError("缺少 UP 主 ID")

    cookie = _cookie_string(cookies_file)
    img_key, sub_key = _get_wbi_keys(cookie)

    # B站对空间接口有概率性风控：先带用户 Cookie，再退回纯请求头。
    # 不使用伪造的 buvid（会触发 -352 风控）。
    attempts = [cookie, ""] if cookie else [""]
    attempts = attempts * 3

    params = {"mid": mid, "ps": page_size, "pn": 1, "order": "pubdate", "w_webid": "0"}
    last_error = ""
    data = None
    for index, attempt_cookie in enumerate(attempts):
        query = _encode_wbi(params, img_key, sub_key)
        url = f"https://api.bilibili.com/x/space/wbi/arc/search?{query}"
        try:
            data = _get_json(url, attempt_cookie)
        except Exception as exc:
            last_error = str(exc)
            data = None
        else:
            if data.get("code") == 0:
                break
            last_error = f"code={data.get('code')} {data.get('message', '')}".strip()
            data = None
        # 风控窗口期内连续请求更容易失败，重试之间稍作停顿
        if index < len(attempts) - 1:
            time.sleep(0.8)

    if not data:
        raise ValueError(f"获取投稿列表失败（{last_error or '未知错误'}）")

    vlist = ((data.get("data") or {}).get("list") or {}).get("vlist") or []
    videos = []
    for item in vlist:
        if not item.get("bvid"):
            continue
        videos.append({
            "bvid": item.get("bvid"),
            "title": _strip_html(item.get("title", "")),
            "created": item.get("created") or item.get("pubdate") or 0,
            "length": item.get("length") or item.get("duration") or "",
            "play": item.get("play") or 0,
        })
    return sorted(videos, key=lambda v: v.get("created") or 0, reverse=True)
