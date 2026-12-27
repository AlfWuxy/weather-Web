import importlib.util
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pandas as pd
import pytest

from services import dlnm_priors
from services.dlnm_risk_service import DLNMRiskService, LITERATURE_PRIORS


@pytest.fixture
def service(monkeypatch, tmp_path):
    for method in ('_load_weather_data', '_load_medical_data', '_train_model'):
        monkeypatch.setattr(DLNMRiskService, method, lambda self: None)
    model = DLNMRiskService(use_profile=False, profile_path=tmp_path / 'synthetic.json')
    model.literature_priors = deepcopy(LITERATURE_PRIORS)
    return model


def test_service_reexports_the_same_priors_as_the_pure_curve():
    assert LITERATURE_PRIORS is dlnm_priors.LITERATURE_PRIORS
    assert dlnm_priors.literature_rr(30, None, {}, LITERATURE_PRIORS) == 1.06


def test_file_alias_reuses_the_local_application_priors():
    source = Path(dlnm_priors.__file__).with_name('dlnm_risk_service.py')
    spec = importlib.util.spec_from_file_location('external_dlnm', source)
    model = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(model)
    assert model.LITERATURE_PRIORS is dlnm_priors.LITERATURE_PRIORS


@pytest.mark.parametrize(('temperature', 'expected'), [
    (-1, 1.60), (0, 1.60), (1.5, 1.525), (3, 1.45), (4.5, 1.40), (6, 1.35),
    (9, 1.275), (12, 1.20), (17.5, 1.10), (23, 1.0), (24, 1.01), (25, 1.02),
    (29.999, 1.02), (30, 1.06), (32.999, 1.06), (33, 1.08), (35.999, 1.08), (36, 1.15),
])
def test_default_literature_curve_at_and_between_thresholds(service, temperature, expected):
    assert service._get_literature_rr(temperature) == pytest.approx(expected)


def test_custom_priors_and_percentiles_use_instance_values(service):
    service.mmt = 24.0
    service.percentiles.update(p1=3.5, p5=4, p75=29, p90=29, p95=29, p99=29)
    service.literature_priors['heat_rr']['p75']['typical'] = 1.12
    service.literature_priors['heat_rr']['p99']['typical'] = 1.8

    # 冷侧窄区间的分母仍取 1；热侧分位重合时最高分位优先。
    assert service._get_literature_rr(3.75) == pytest.approx(1.4875)
    assert service._get_literature_rr(24) == 1.0
    assert service._get_literature_rr(28) == pytest.approx(1.096)
    assert service._get_literature_rr(29) == 1.8


@pytest.mark.parametrize(('local_mmt', 'profile_mmt'), [(None, 23.0), (0.0, 0.0)])
def test_curve_default_is_fixed_and_calibration_preserves_zero_mmt(service, local_mmt, profile_mmt):
    service.mmt = local_mmt
    service.literature_priors['mmt']['typical'] = 15.0
    assert service._get_literature_rr(23) == 1.0

    service.profile_path.write_text('{"curve": [{"temp": 20, "rr": 1}]}', encoding='utf-8')
    assert service._load_calibrated_profile()
    assert service.mmt == profile_mmt


def test_local_curve_fallback_respects_replaced_literature_method(service):
    service._get_literature_rr = lambda temperature: 1.75
    assert service._get_base_rr(29) == 1.75

    service.temperature_rr = {25.0: 1.25}
    assert service._get_base_rr(27) == 1.25
    assert service._get_base_rr(28) == pytest.approx(1.55)
    assert service._get_base_rr(30) == 1.75

    service.temperature_rr = {25.0: '无效'}
    assert service._get_base_rr(25) == 1.75


@pytest.mark.parametrize("mode", [
    "file", "directory", "dotted", "occupied", "same_prefix", "same_name",
])
def test_external_model_import_keeps_the_callers_search_path(tmp_path, mode):
    source = Path(__file__).resolve().parents[1] / 'services' / 'dlnm_risk_service.py'
    # 使用独立解释器，避免本进程已导入的 services 包掩盖路径依赖。
    script = """
import importlib.util
from pathlib import Path
import sys
from types import ModuleType

source = Path(sys.argv[1])
mode = sys.argv[2]
if mode in ('occupied', 'same_name'):
    host = ModuleType('services')
    host.__path__ = []
    sys.modules['services'] = host
if mode == 'same_name':
    host.__file__ = str(Path.cwd() / 'services' / '__init__.py')
    other = ModuleType('services.dlnm_priors')
    other.DEFAULT_MMT = 78.0
    other.LITERATURE_PRIORS = {'mmt': {'typical': 78.0}}
    other.literature_rr = lambda *args: 5.4
    host.dlnm_priors = sys.modules['services.dlnm_priors'] = other
if mode == 'directory':
    sys.path.insert(0, str(source.parent))
    before = list(sys.path)
    import dlnm_risk_service as model
else:
    before = list(sys.path)
    name = {
        'dotted': 'consumer.external_dlnm',
        'same_prefix': 'services.external_dlnm',
        'same_name': 'services.dlnm_risk_service',
    }.get(mode, 'external_dlnm')
    spec = importlib.util.spec_from_file_location(name, source)
    model = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(model)
assert sys.path == before
if mode == 'occupied':
    assert sys.modules['services'] is host
    assert 'services.dlnm_priors' not in sys.modules
if mode == 'same_name':
    assert sys.modules['services.dlnm_priors'] is other
    assert host.dlnm_priors is other
assert model.LITERATURE_PRIORS['mmt']['typical'] == 23.0
assert model.literature_rr(30, None, {}, model.LITERATURE_PRIORS) == 1.06
"""
    result = subprocess.run(
        [sys.executable, '-E', '-B', '-c', script, str(source), mode], cwd=tmp_path,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_direct_script_trains_on_synthetic_files_from_another_directory(tmp_path):
    project = tmp_path / 'checkout'
    scripts = project / 'services'
    weather = project / 'data' / 'raw'
    medical = project / 'data' / 'research'
    for directory in (scripts, weather, medical):
        directory.mkdir(parents=True)
    source_dir = Path(__file__).resolve().parents[1] / 'services'
    for name in ('__init__.py', 'dlnm_risk_service.py', 'dlnm_priors.py'):
        shutil.copy2(source_dir / name, scripts)

    dates = pd.date_range('2000-01-01', periods=48)
    pd.DataFrame({'date': dates, 'tmean': [15 + i % 16 for i in range(len(dates))]}).to_csv(
        weather / '逐日数据.csv', index=False,
    )
    visits = pd.DataFrame(index=dates, columns=range(15))
    # 旧工作簿按列序读取年龄、日期和病种，末列有值才能保留全部 15 列。
    visits[4] = '65岁'
    visits[5] = dates
    visits[8] = '呼吸'
    visits[14] = 0
    visits.to_excel(medical / '数据.xlsx', header=False, index=False)

    result = subprocess.run(
        [sys.executable, '-E', '-B', str(scripts / 'dlnm_risk_service.py')],
        cwd=tmp_path, env={**os.environ, 'DLNM_USE_PROFILE': '0'},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count('DLNM风险模型训练完成') == 3
