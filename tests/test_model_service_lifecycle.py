from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from services import dlnm_risk_service, forecast_service


SERVICES = [
    (dlnm_risk_service, 'DLNMRiskService', '_dlnm_service', dlnm_risk_service.get_dlnm_service),
    (forecast_service, 'ForecastService', '_forecast_service', forecast_service.get_forecast_service),
]


@pytest.fixture(params=SERVICES, ids=['dlnm', 'forecast'])
def service(request, monkeypatch):
    module, constructor_name, cached_name, get_service = request.param
    monkeypatch.setattr(module, cached_name, None)
    return module, constructor_name, cached_name, get_service


def test_overlapping_first_requests_construct_once(service, monkeypatch):
    module, constructor_name, cached_name, get_service = service
    first_started = Event()
    second_arrived = Event()

    def construct():
        if first_started.is_set():
            # 无锁时，第二个调用会直接进入构造器。
            second_arrived.set()
        else:
            first_started.set()
            assert second_arrived.wait(5)
        return object()

    lock_name = cached_name + '_lock'
    lock = getattr(module, lock_name, None)
    if lock is not None:
        class ObservedLock:
            def __enter__(self):
                assert getattr(module, cached_name) is None
                # 记录第二个调用确已到达锁，再交由服务原有的锁决定何时放行。
                if first_started.is_set():
                    second_arrived.set()
                return lock.__enter__()

            def __exit__(self, *args):
                return lock.__exit__(*args)

        monkeypatch.setattr(module, lock_name, ObservedLock())

    constructor = Mock(side_effect=construct)
    monkeypatch.setattr(module, constructor_name, constructor)
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(get_service)
        assert first_started.wait(5)
        assert getattr(module, cached_name) is None
        second = threads.submit(get_service)
        result = first.result(timeout=5)
        assert second.result(timeout=5) is result

    assert get_service() is result
    constructor.assert_called_once_with()


def test_constructor_exception_leaves_service_available_for_retry(service, monkeypatch):
    module, constructor_name, cached_name, get_service = service
    failure = RuntimeError('合成构造失败')
    expected = object()
    constructor = Mock(side_effect=[failure, expected])
    monkeypatch.setattr(module, constructor_name, constructor)

    with pytest.raises(RuntimeError) as caught:
        get_service()
    assert caught.value is failure
    assert getattr(module, cached_name) is None
    assert get_service() is expected
    assert get_service() is expected
    assert constructor.call_count == 2


def test_different_services_can_construct_at_the_same_time(monkeypatch):
    both_started = Barrier(2, timeout=5)

    def construct():
        both_started.wait()
        return object()

    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = []
        for module, constructor_name, cached_name, get_service in SERVICES:
            monkeypatch.setattr(module, cached_name, None)
            monkeypatch.setattr(module, constructor_name, construct)
            futures.append(threads.submit(get_service))
        assert futures[0].result(timeout=5) is not futures[1].result(timeout=5)
