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
from flask import current_app, has_app_context

from services.external_api import record_external_api_timing as _record_external_api_timing

logger = logging.getLogger(__name__)


def _cfg(key: str, default=None):
    if has_app_context():
        return current_app.config.get(key, default)
    return default


def send(uid: str, title: str, content: str, url: Optional[str] = None) -> Dict[str, Any]:
    """Send a message to a single WxPusher UID.

    Returns:
      {ok: bool, msg_id?: str, error?: str, raw?: object}
    """
    uid = (str(uid).strip() if uid is not None else "")
    if not uid:
        return {"ok": False, "error": "missing uid"}

    app_token = (_cfg("WXPUSHER_APP_TOKEN") or "").strip()
    api_base = (_cfg("WXPUSHER_API_BASE") or "").strip() or "https://wxpusher.zjiecode.com/api"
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

    # 外层成功仅说明请求已处理，调用方还会核对当前接收者的单项状态。
    code = data.get("code")
    if code in (1000, "1000"):
        msg_id = None
        try:
            items = data.get("data") or []
            if isinstance(items, list) and items:
                msg_id = str(items[0].get("messageId") or items[0].get("msgId") or "") or None
        except Exception:
            msg_id = None
        return {"ok": True, "msg_id": msg_id, "raw": data}

    return {"ok": False, "error": "channel_rejected"}

