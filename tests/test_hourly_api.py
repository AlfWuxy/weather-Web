"""从请求到页面的小时参考检查，数据仅为测试边界构造。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import api_service as api


AT = datetime(2024, 12, 31, 23, 42, 0, tzinfo=timezone(timedelta(hours=8)))


def sample(n):
    times = [AT.replace(minute=0) + timedelta(hours=i) for i in range(n+1)]
    return dict(
        schema='duchang-hourly-v1', available=True, source='Open-Meteo',
        issued_at=None, reference='duchang_county', offset_km=3.34,
        generated_at=AT.isoformat(), expires_at=times[1].isoformat(),
        timeline=[dict(time=a.isoformat(), end=b.isoformat(), temperature=0.,
                       precipitation_probability=None if j == 0 else 0., precipitation_mm=0.)
                  for j, (a, b) in enumerate(zip(times[:-1], times[1:], strict=True))],
    )


def enable(monkeypatch, client, fetch):
    monkeypatch.setitem(client.application.config, 'DEMO_MODE', False)
    monkeypatch.setattr(api, 'utcnow', lambda: AT.astimezone(timezone.utc))
    monkeypatch.setattr(api, 'get_weather_fetcher', lambda: SimpleNamespace(get_short_term_nowcast=fetch))
    monkeypatch.setattr(api, 'ensure_user_location_valid', lambda: pytest.fail('不读取家庭地点'))


def test_only_reference_point(monkeypatch, client):
    calls = []

    def fetch(city, hours):
        calls.append((city, hours))
        return sample(hours)

    enable(monkeypatch, client, fetch)
    for path, n in (("/api/weather/nowcast", 6), ("/api/v1/weather/nowcast?hours=24&location=任意位置", 24),
                    ("/api/v1/weather/nowcast?hours=48", 48)):
        response = client.get(path)
        value = response.get_json()
        assert response.status_code == 200 and value["success"] is True
        assert response.cache_control.no_store and response.cache_control.private
        assert value["data"] == sample(n)
        assert '任意位置' not in str(value)
    assert calls == [('都昌县', 6), ('都昌县', 24), ('都昌县', 48)]


def test_bad_duration_and_demo_never_request(client, monkeypatch):
    enable(monkeypatch, client, lambda *args, **kwargs: pytest.fail('不发请求'))
    for arg in ('', '0', '25', '47', '49', '6.0', '06', '1&hours=24', '6&hours=6', '-1', 'nan'):
        response = client.get('/api/weather/nowcast?hours='+arg)
        assert response.status_code == 400
        assert response.get_json()['data']['available'] is False
    monkeypatch.setitem(client.application.config, 'DEMO_MODE', True)
    assert not client.get('/api/weather/nowcast').get_json()['data']['timeline']


@pytest.mark.parametrize('url', ['/api/weather/nowcast', '/api/v1/weather/nowcast?hours=24',
                                 '/api/v1/weather/nowcast?hours=48'])
def test_demo_session_never_touches_provider(client, monkeypatch, url):
    enable(monkeypatch, client, lambda *a, **kw: pytest.fail('演示会话不调用真实服务'))
    monkeypatch.setattr(api, 'get_weather_fetcher', lambda: pytest.fail('演示会话不初始化服务'))
    with client.session_transaction() as saved:
        saved['demo_mode'] = True
    response = client.get(url)
    assert response.status_code == 200 and response.cache_control.no_store
    assert response.get_json()['data']['available'] is False


def test_invalid_or_unavailable_service(client, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('供应商原文不外发')

    for source in (fail, lambda *a, **kw: None, lambda *a, **kw: {'available': True, 'timeline': []}):
        enable(monkeypatch, client, source)
        result = client.get('/api/weather/nowcast').get_json()
        assert result["data"]["timeline"] == []
        assert result["data"]["available"] is False
        assert '供应商原文' not in str(result)
    for change in (dict(is_mock=True), dict(issued_at=AT.isoformat()), dict(community='未核实'),
                   dict(schema='v0'), dict(reference='other'), dict(offset_km=True),
                   dict(expires_at=(AT+timedelta(hours=1)).isoformat())):
        enable(monkeypatch, client, lambda city, hours: dict(sample(hours), **change))
        assert not client.get('/api/weather/nowcast').get_json()['data']['available']
    enable(monkeypatch, client, lambda city, hours: sample(hours))
    monkeypatch.setattr(api, 'utcnow', lambda: AT + timedelta(minutes=18))
    assert not client.get('/api/weather/nowcast').get_json()['data']['available']


def test_hourly_pages_and_separate_sources(admin_client, monkeypatch):
    monkeypatch.setattr('blueprints.tools.get_qweather_forecast_with_cache',
                        lambda *_a, **_kw: ([], False, {}))
    for target, n in (('/analysis/history', 6), ('/forecast-7day', 48)):
        response = admin_client.get(target)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert f'data-count="{n}"' in body and 'data-url="/api/v1/weather/nowcast"' in body
        assert 'js/hourly-reference.js' in body and 'css/hourly-reference.css' in body
        assert '发布时间未知' in body and 'Open-Meteo' in body
        assert 'wf-hotspot' not in body and '短临决策窗口' not in body
        if n == 48:
            assert '7 天天气正在更新' in body and '你选的时段只留在本页' in body
