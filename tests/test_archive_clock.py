"""只解析离线连接参数，不向测试机或外部服务发起连接。"""
import pytest

from core.config import resolve_engine_options


@pytest.mark.parametrize('kind', ['postgresql', 'postgresql+psycopg', 'postgresql+psycopg2'])
def test_postgres_app_clock_is_utc_with_existing_options(kind, monkeypatch):
    monkeypatch.setenv('PGOPTIONS', '-c statement_timeout=7000')
    url = kind + '://example.invalid/sample'
    assert resolve_engine_options(url)['connect_args']['options'] == '-c statement_timeout=7000 -c timezone=UTC'
    override = url + '?options=-c%20lock_timeout%3D3000%20-c%20timezone%3DAsia%2FShanghai'
    assert resolve_engine_options(override)['connect_args']['options'] == (
        '-c lock_timeout=3000 -c timezone=Asia/Shanghai -c timezone=UTC')
    with pytest.raises(ValueError, match='重复'):
        resolve_engine_options(url + '?options=one&options=two')
    monkeypatch.delenv('PGOPTIONS')
    assert resolve_engine_options(url)['connect_args'] == {'options': '-c timezone=UTC'}


def test_app_clock_does_not_pass_libpq_options_to_other_drivers(monkeypatch):
    monkeypatch.setenv('PGOPTIONS', '-c timezone=Pacific/Auckland')
    assert resolve_engine_options('sqlite://') == {}
    for scheme in ['mysql', 'postgresql+pg8000', 'postgresql+asyncpg']:
        assert 'connect_args' not in resolve_engine_options(scheme + '://example.invalid/sample')
