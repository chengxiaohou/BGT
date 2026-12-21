"""Gist 备份/恢复（数据格式与网页版兼容）。"""

import json

import requests

GIST_API = "https://api.github.com/gists"
GIST_FILENAME = "bili-subtitles-data.json"
GIST_DESCRIPTION = "Bili-Subtitles 数据备份"


def _raise_for_error(response) -> dict:
    """把 GitHub 的错误响应转换成可读的异常。"""
    if response.ok:
        return response.json()
    try:
        message = response.json().get("message", "")
    except ValueError:
        message = response.text[:200]
    raise ValueError(f"GitHub API 返回 HTTP {response.status_code}：{message}")


def upload_gist(token: str, gist_id: str, data: dict) -> str:
    """上传数据到 Gist，返回 Gist ID（gist_id 为空时自动创建）。"""
    if not token:
        raise ValueError("请先在设置中填写 GitHub Token")

    content = json.dumps(data, ensure_ascii=False, indent=2)
    headers = {"Authorization": f"token {token}", "Content-Type": "application/json"}

    if gist_id:
        url = f"{GIST_API}/{gist_id}"
        payload = {"files": {GIST_FILENAME: {"content": content}}}
        response = requests.patch(url, headers=headers, json=payload, timeout=20)
    else:
        url = GIST_API
        payload = {
            "description": GIST_DESCRIPTION,
            "public": False,
            "files": {GIST_FILENAME: {"content": content}},
        }
        response = requests.post(url, headers=headers, json=payload, timeout=20)

    result = _raise_for_error(response)
    return result.get("id") or gist_id


def download_gist(gist_id: str, token: str = "") -> dict:
    """从 Gist 下载备份数据，返回解析后的 dict。"""
    if not gist_id:
        raise ValueError("请先在设置中填写 Gist ID")

    headers = {"Authorization": f"token {token}"} if token else {}
    response = requests.get(f"{GIST_API}/{gist_id}", headers=headers, timeout=20)
    result = _raise_for_error(response)

    gist_file = (result.get("files") or {}).get(GIST_FILENAME)
    if not gist_file or not gist_file.get("content"):
        raise ValueError(f"Gist 中未找到 {GIST_FILENAME}")

    try:
        data = json.loads(gist_file["content"])
    except ValueError as exc:
        raise ValueError(f"Gist 数据格式错误：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Gist 数据格式错误：内容不是对象")
    return data
