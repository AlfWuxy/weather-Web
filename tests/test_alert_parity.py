"""跨端回放。使用固定时钟和合成响应，禁止发起真实预警请求或消息投递。"""

from datetime import datetime, timedelta, timezone
from itertools import product
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
NOW = datetime(2026, 7, 12, 15, 55, 33, 987654, tzinfo=timezone.utc)
CREDITS = ["合成公报来源", "https://example.invalid/notice"]
STATES = ("active", "upcoming", "expired", "removed", "update", "absent")


def _time(minutes):
    return (NOW + timedelta(minutes=minutes)).isoformat()


def _message(code, kind="alert", old=None, start=-1, end=12):
    return {
        "id": code, "eventType": {"name": "大风"}, "color": {"code": "orange"},
        "headline": f"合成预警[{code}]", "description": f"详情[{code}]",
        "senderName": f"来源[{code}]", "instruction": f"行动[{code}]",
        "messageType": {"code": kind, "supersedes": [old] if old else []},
        "issuedTime": _time(-2), "onsetTime": _time(-3),
        "effectiveTime": _time(start), "expireTime": _time(end),
    }


def _payload(states):
    rows = []
    for code, state in zip("abc", states):
        if state == "absent":
            continue
        rows.append(_message(code, start=5 if state == "upcoming" else -1, end=0 if state == "expired" else 12))
        if state == "removed":
            rows.append(_message(code + "X", "cancel", code))
        elif state == "update":
            rows.append(_message(code + "U", "update", code))
    return {"metadata": {"zeroResult": not rows, "attributions": CREDITS}, "alerts": rows}


def _expected(states, minutes):
    active, upcoming, changes = [], [], []
    for code, state in zip("abc", states):
        if minutes >= 12 or state in ("absent", "expired"):
            continue
        if state == "removed":
            changes.append(code + "X")
        elif state == "upcoming" and minutes < 5:
            upcoming.append(code)
        else:
            active.append(code + "U" if state == "update" else code)
    status = "active" if active or upcoming else "empty" if set(states) == {"absent"} else "ended"
    return [status, active, upcoming, changes]


_CHECK_MINIPROGRAM = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { alertView } = require('./miniprogram/pages/alerts/snapshot.js');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
for (const { data, now, expected } of cases) {
  const clock = Date.parse(now);
  const { view } = alertView(data, { earliest: clock, latest: clock });
  const ids = groups => groups.map(rows => rows.map(r => r.id).sort());
  assert.deepEqual([view.status, ...ids([view.active, view.upcoming, view.changes])], expected);
  assert.deepEqual(view.attributions, data.attributions);
}
"""


@pytest.mark.skipif(not NODE, reason="跨端对照需要 Node 运行小程序的纯展示函数")
def test_three_channels_agree_across_midnight(app, monkeypatch):
    from services import warning_service as service
    from services.push.dispatch import _build_notice

    app.config.update(
        QWEATHER_API_BASE="https://example.invalid/v7", QWEATHER_AUTH_MODE="api_key", QWEATHER_KEY="fixture",
        QWEATHER_CANONICAL_LOCATION="116.20,29.27", QWEATHER_WARNING_CACHE_TTL_MINUTES=20,
    )
    requests = []

    def respond(*args, **kwargs):
        requests.append(True)
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(service, "get_qweather_redis_client", lambda: None)
    monkeypatch.setattr(service, "reserve_qweather_request", lambda _: True)
    monkeypatch.setattr(service, "_LOCAL_WARNING_CACHE", {})
    monkeypatch.setattr(service.requests, "get", respond)
    monkeypatch.setattr(service, "utcnow", lambda: now)
    cases = []
    with app.app_context():
        for states in product(STATES, repeat=3):
            service._LOCAL_WARNING_CACHE.clear()
            now, payload = NOW, _payload(states)
            original = service.get_warning_snapshot("都昌")
            # 基于第一次核实的响应模拟界面停留和消息排队，与同一时刻重读缓存的服务端对照。
            for delta in (0, 4, 5, 10, 12, 19):
                now = NOW + timedelta(minutes=delta)
                live = service.get_warning_snapshot("都昌")
                assert live["checked_at"] == original["checked_at"] == NOW.isoformat()
                expected = _expected(states, delta)
                assert [
                    live["status"],
                    sorted(row["id"] for row in live["warnings"] if row["phase"] == "active"),
                    sorted(row["id"] for row in live["warnings"] if row["phase"] == "upcoming"),
                    sorted(row["id"] for row in live["changes"]),
                ] == expected
                notice = _build_notice(original, None, now)
                assert bool(notice) == bool(live["warnings"])
                if notice:
                    assert all(text in notice.content for text in ["QWeather", *CREDITS])
                    for row in payload["alerts"]:
                        visible = row["id"] in expected[1] + expected[2]
                        for field in ("instruction", "senderName", "description"):
                            assert (row[field] in notice.content) == visible
                cases.append({
                    "data": dict(original, location={"query": "都昌县参考点"}),
                    "now": now.isoformat(), "expected": expected,
                })
    assert len(requests) == 216 and len(cases) == 1296
    subprocess.run(
        [NODE, "-e", _CHECK_MINIPROGRAM], cwd=ROOT, input=json.dumps(cases),
        text=True, check=True, timeout=20, env={"TZ": "America/Chicago"},
    )
