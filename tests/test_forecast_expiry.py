"""按北京日期核对七日页的重查时刻和刷新范围。只使用合成报文。"""
from datetime import datetime, timedelta, timezone
from html import unescape
import re

import pytest

from core.heat_inputs import LOCAL
from week_inputs import use_week, week


@pytest.fixture
def render(monkeypatch, app):
    app.config.update(CLINIC_PROJECTION_ENABLED=True, HEAT_HISTORY_ENABLED=False)
    monkeypatch.setattr('requests.sessions.Session.request', lambda *a, **k: pytest.fail('禁止联网'))

    def read(client, at, *, seconds=None, age=60, query='', code=None, source='QWeather', finish=None):
        stamp = at - timedelta(seconds=age)
        days, meta = week(source, code=code, at=stamp, start=at.date())
        if seconds is not None:
            meta.update(fetched_at=stamp.isoformat(), expires_at=(at + timedelta(seconds=seconds)).isoformat())
        now = [at]
        monkeypatch.setattr('blueprints.tools.today_local', lambda: now[0].date())
        monkeypatch.setattr('services.forecast_service.today_local', lambda: now[0].date())
        monkeypatch.setattr('services.forecast_batches.utcnow', lambda: now[0].astimezone(timezone.utc))
        monkeypatch.setattr('services.clinic_projection.utcnow', lambda: now[0].astimezone(timezone.utc))
        if finish:
            def advance(*a, **kw):
                now[0] = finish
                return [], {}
            monkeypatch.setattr('services.forecast_service.ForecastService.generate_7day_forecast', advance)
        if code:
            def town(selected):
                assert selected == code
                return days, meta
            monkeypatch.setattr('services.town_forecast.town_week', town)
            monkeypatch.setattr('blueprints.tools.get_qweather_forecast_with_cache',
                                lambda *a, **k: pytest.fail('禁止回落至县点'))
        else:
            use_week(monkeypatch, days, meta)
        result = client.get('/forecast-7day' + query)
        assert result.status_code == 200 and result.cache_control.no_store
        return result.text

    return read


def _window(body, at, last):
    assert body.count('class="wp-track"') == 7
    assert 'js/forecast_expiry.js' in body and at.date().isoformat() in body
    assert f'{last.month}月{last.day}日 {last:%H:%M}' in body
    template = body.split('<template id="wp-expired"', 1)[1].split('</template>', 1)[0]
    assert f'data-server-ms="{int(at.timestamp()*1000)}"' in template
    assert f'data-deadline-ms="{int(last.timestamp()*1000)}"' in template
    return unescape(re.search(r'href="([^"]+)"', template).group(1))


@pytest.mark.parametrize('hour,age,cache,valid', [
    (23, 60, 1200, 30),        # 未到缓存上限，先过本地午夜
    (10, 60, 55, 55),          # 截至剩余有效秒数，不能从读缓存时延长
    (10, 43133, 1200, 67),     # 预报本身到期更早
    (10, 43173, None, 27),     # 合法直取报文没有缓存字段
    (6, 60, 1200, 1200),       # 普通账号不能通过查询串打开机构时钟
])
def test_county_display_has_absolute_dates_and_first_cutoff(
    authenticated_client, render, hour, age, cache, valid,
):
    at = datetime(2026, 12, 31, hour, 59, 30, tzinfo=LOCAL)
    body = render(authenticated_client, at, seconds=cache, age=age, query='?review=clinic&note=untrusted')
    assert _window(body, at, at + timedelta(seconds=valid)) == '/forecast-7day'
    assert 'untrusted' not in body and '机构负荷复核' not in body


@pytest.mark.parametrize('query', ['?point=zhouxi&review=clinic', '?location=周溪镇&extra=untrusted'])
def test_refresh_keeps_only_verified_town(admin_client, render, query):
    at = datetime(2026, 7, 18, 6, 59, 30, tzinfo=LOCAL)
    body = render(admin_client, at, seconds=81, code='zhouxi', source='Open-Meteo', query=query)
    assert _window(body, at, at + timedelta(seconds=81)) == '/forecast-7day?point=zhouxi'
    assert 'untrusted' not in body and '机构负荷复核' not in body


def test_authorized_review_ends_at_decision_and_refresh_keeps_clinic(admin_client, render):
    at = datetime(2026, 7, 18, 6, 59, 59, tzinfo=LOCAL)
    query = '?point=county&review=clinic'
    next_clock = at + timedelta(seconds=1)
    for now, seconds in ((at, 1), (next_clock, 1200)):
        body = render(admin_client, now, query=query, seconds=1200)
        assert _window(body, now, now + timedelta(seconds=seconds)) == '/forecast-7day' + query
        assert body.count('暂无可核实的到报版本') == 7
    body = render(admin_client, at, query=query, seconds=1200, finish=next_clock)
    assert '本次查询跨过复核时刻' in body and '暂无可核实的到报版本' not in body
    assert _window(body, next_clock, at + timedelta(seconds=1200)) == '/forecast-7day' + query


@pytest.mark.parametrize('seconds,advance', [(0, 0), (1, 1), (20, 10)])
def test_no_active_clock_or_actions_for_expired_render(authenticated_client, render, seconds, advance):
    at = datetime(2026, 7, 18, 23, 59, 50, tzinfo=LOCAL)
    body = render(authenticated_client, at, source='Open-Meteo', seconds=seconds,
                  finish=at + timedelta(seconds=advance))
    assert '暂时没有可核实' in body
    assert 'data-deadline-ms' not in body and 'data-role="resident"' not in body and 'data-day=' not in body
