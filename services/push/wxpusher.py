# -*- coding: utf-8 -*-
"""WxPusher client (pilot channel).

API docs vary by deployment; we use the common send endpoint:
POST {WXPUSHER_API_BASE}/send/message
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

import requests
from core.config import WXPUSHER_API_BASE_DEFAULT, app_setting

from services.external_api import record_external_api_timing as _record_external_api_timing

logger = logging.getLogger(__name__)


def send(uid: str, title: str, content: str, url: Optional[str] = None) -> Dict[str, Any]:
    """向一个 UID 发送通知。成功保留消息编号和原始响应，失败仅返回固定原因。"""
    uid = (str(uid).strip() if uid is not None else "")
    if not uid:
        return {"ok": False, "error": "missing uid"}

    app_token = (app_setting("WXPUSHER_APP_TOKEN") or "").strip()
    api_base = (app_setting("WXPUSHER_API_BASE") or "").strip() or WXPUSHER_API_BASE_DEFAULT
    if not app_token:
        return {"ok": False, "error": "missing WXPUSHER_APP_TOKEN"}

    endpoint = f"{api_base.rstrip('/')}/send/message"
    payload = {
        "appToken": app_token,
        "content": content or "",
        "summary": (title or "")[:80],
        "contentType": 1,  # text
        "uids": [uid],
    }
    if url:
        payload["url"] = url

    start_ts = time.perf_counter()
    try:
        resp = requests.post(endpoint, json=payload, timeout=10)
    except Exception:
        # 网络异常正文可能含请求地址或凭证，不传给日志或投递记录。
        logger.info("WxPusher 传输失败")
        return {"ok": False, "error": "transport_error"}

    _record_external_api_timing("wxpusher_send", (time.perf_counter() - start_ts) * 1000, resp.status_code)
    if not 200 <= resp.status_code < 300:
        return {"ok": False, "error": "http_error"}
    try:
        data = resp.json()
    except Exception:
        return {"ok": False, "error": "invalid_response"}
    if not isinstance(data, dict) or data.get("code") is None:
        return {"ok": False, "error": "invalid_response"}
    if data["code"] not in (1000, "1000"):
        return {"ok": False, "error": "provider_rejected"}

    msg_id = None
    try:
        items = data.get("data") or []
        if isinstance(items, list) and items:
            msg_id = str(items[0].get("messageId") or items[0].get("msgId") or "") or None
    except Exception:
        msg_id = None
    return {"ok": True, "msg_id": msg_id, "raw": data}

