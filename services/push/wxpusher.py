# -*- coding: utf-8 -*-
"""单收件人 WxPusher 渠道。只核对渠道受理，不推断已送达、已读或已行动。"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import requests
from flask import current_app, has_app_context

from services.external_api import record_external_api_timing as _record_external_api_timing

logger = logging.getLogger(__name__)


def _cfg(key: str, default=None):
    if has_app_context():
        return current_app.config.get(key, default)
    return default


def accepted(result, uid):
    """只记渠道受理。渠道明确返回单项失败时，不能仅凭最外层成功就停止重试。"""
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False
    raw = result.get("raw")
    if raw is None:
        return True
    if not isinstance(raw, dict) or raw.get("code", 1000) not in (1000, "1000"):
        return False
    items = raw.get("data")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    item = items[0]
    if item.get("uid") != uid or not ("code" in item or "status" in item):
        return False
    return (("code" not in item or item["code"] in (1000, "1000"))
            and ("status" not in item or str(item["status"]).lower() == "success"))


def send(uid: str, title: str, content: str, url: Optional[str] = None) -> Dict[str, Any]:
    """仅返回本次受理状态和闭合错误码，不返回接收者标识或供应商响应。"""
    uid = (str(uid).strip() if uid is not None else "")
    if not uid:
        return {"ok": False, "error": "missing uid"}

    app_token = (_cfg("WXPUSHER_APP_TOKEN") or "").strip()
    api_base = (_cfg("WXPUSHER_API_BASE") or "").strip() or "https://wxpusher.zjiecode.com/api"
    if not app_token:
        return {"ok": False, "error": "missing WXPUSHER_APP_TOKEN"}

    try:
        parts = urlsplit(api_base)
    except ValueError:
        return {"ok": False, "error": "channel_invalid_endpoint"}
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        return {"ok": False, "error": "channel_invalid_endpoint"}
    endpoint = f"{api_base.rstrip('/')}/send/message"
    payload = {
        "appToken": app_token,
        "content": content or "",
        "summary": (title or "")[:80],
        "contentType": 1,  # 纯文本
        "uids": [uid],
    }
    if url:
        payload["url"] = url

    start_ts = time.perf_counter()
    try:
        resp = requests.post(endpoint, json=payload, timeout=10, allow_redirects=False)
        _record_external_api_timing("wxpusher_send", (time.perf_counter() - start_ts) * 1000, resp.status_code)
        if resp.status_code != 200:
            return {"ok": False, "error": "channel_http_error"}
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            return {"ok": False, "error": "channel_invalid_reply"}
    except Exception as exc:
        logger.info("家庭推送渠道未确认受理，异常类型=%s", type(exc).__name__)
        return {"ok": False, "error": "channel_unavailable"}

    # 外层成功仅说明请求已处理，必须一并核对当前接收者的单项状态。
    if data.get("code") in (1000, "1000") and accepted({"ok": True, "raw": data}, uid):
        return {"ok": True}
    return {"ok": False, "error": "channel_rejected"}
