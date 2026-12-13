# -*- coding: utf-8 -*-
"""五层统一归一化架构、闭合词表、缓存 fail-closed 与迁移回归测试。"""
from __future__ import annotations

import importlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import DEFAULT_LOCATION
from core.weather_evidence import point_hash
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from werkzeug.datastructures import MultiDict

from core import constants, health_profiles, normalization, weather
from core.db_models import FamilyMember, FamilyMemberProfile, ForecastVintage, User, WeatherCache
from core.status_content import FORBIDDEN_TERMS
from core.time_utils import today_local, utcnow


class _MemoryRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def setex(self, key, _ttl_seconds, value):
        self.data[key] = value


def test_external_goalpost_normalize_monotonicity_clipping_and_fail_closed():
    assert normalization.external_goalpost_normalize(24.0, 24.0, 29.0) == pytest.approx(0.0)
    assert normalization.external_goalpost_normalize(26.5, 24.0, 29.0) == pytest.approx(0.5)
    assert normalization.external_goalpost_normalize(29.0, 24.0, 29.0) == pytest.approx(1.0)
    assert normalization.external_goalpost_normalize(33.0, 24.0, 29.0, clip=True) == pytest.approx(1.0)
    assert normalization.external_goalpost_normalize(34.0, 24.0, 29.0, clip=False) == pytest.approx(2.0)
    assert normalization.external_goalpost_normalize(5.0, -6.5, 5.0, invert=True) == pytest.approx(0.0)
    assert normalization.external_goalpost_normalize(-6.5, -6.5, 5.0, invert=True) == pytest.approx(1.0)

    for bad_value in (None, True, False, float('nan'), float('inf'), float('-inf'), 'bad'):
        assert normalization.external_goalpost_normalize(bad_value, 0.0, 10.0) is None

    with pytest.raises(ValueError):
        normalization.external_goalpost_normalize(5.0, 10.0, 10.0)


def test_apparent_temperature_and_rothfusz_domain_gates():
    apt = normalization.apparent_temperature_c(35.0, 70.0, 1.5)
    assert apt is not None
    assert 42.0 < apt < 44.0

    for bad_args in (
        (None, 60.0, 2.0),
        (30.0, float('nan'), 2.0),
        (30.0, 105.0, 2.0),
        (30.0, 60.0, -0.5),
        (True, 60.0, 2.0),
    ):
        assert normalization.apparent_temperature_c(*bad_args) is None

    # WPC 用简式与气温的平均值判定回归适用条件，不用固定湿度截断。
    outside_temp = normalization.rothfusz_heat_index_c(26.6, 50.0)
    assert outside_temp['domain_valid'] is False
    assert outside_temp['heat_index_c'] is None
    assert outside_temp['screen_c'] == pytest.approx(26.61)

    dry = normalization.rothfusz_heat_index_c(32.0, 39.9)
    assert dry['domain_valid'] is True
    assert dry['method'] == 'wpc_rothfusz'

    boundary = normalization.rothfusz_heat_index_c(26.7, 40.0)
    assert boundary['domain_valid'] is False
    assert boundary['reason'] == 'below_wpc_screen'

    hot_ok = normalization.rothfusz_heat_index_c(35.0, 70.0)
    assert hot_ok['domain_valid'] is True
    assert hot_ok['heat_index_c'] == pytest.approx(50.34, abs=0.05)


def test_ehf_tv01_and_hot_night_excess_contracts():
    short_series = [32.0] * 32
    assert normalization.compute_ehf_metrics(short_series)['status'] == 'insufficient_history'

    nan_series = [32.0, float('nan')] + [26.0] * 31
    assert normalization.compute_ehf_metrics(nan_series)['status'] == 'insufficient_history'

    heatwave_series = [33.0, 32.5, 32.0] + [26.0] * 30
    ehf_res = normalization.compute_ehf_metrics(heatwave_series, t95=30.2)
    assert ehf_res['status'] == 'ok'
    assert ehf_res['ehi_sig'] == pytest.approx(32.5 - 30.2)
    assert ehf_res['ehi_accl'] == pytest.approx(32.5 - 26.0)
    assert ehf_res['ehf'] == pytest.approx((32.5 - 30.2) * (32.5 - 26.0))
    assert 0.0 < ehf_res['ehf_severity'] <= 1.0

    cool_series = [22.0] * 33
    cool_res = normalization.compute_ehf_metrics(cool_series, t95=30.2)
    assert cool_res['status'] == 'ok'
    assert cool_res['ehf'] == 0.0

    tv = normalization.compute_tv_0_1(24.0, 36.0, 22.0, 34.0)
    assert tv is not None and tv > 5.0
    assert normalization.compute_tv_0_1(30.0, 25.0, 22.0, 34.0) is None
    assert normalization.compute_tv_0_1(None, 35.0, 22.0, 34.0) is None

    assert normalization.compute_hot_night_excess(24.0) == pytest.approx(0.0)
    assert normalization.compute_hot_night_excess(26.5) == pytest.approx(0.5)
    assert normalization.compute_hot_night_excess(29.0) == pytest.approx(1.0)
    assert normalization.compute_hot_night_excess(None) is None


def test_layer1_convex_envelope_prevents_single_day_dilution_and_excludes_forecast_aqi():
    # 单日极端高温，夜间凉爽且无空气污染：凸包络不应被均值稀释至低/中档
    day_only_extreme = normalization.compute_layer1_weather_hazard(
        temp_c=39.0,
        tmax_c=39.0,
        tmin_c=20.0,
        rh_pct=70.0,
        wind_ms=1.0,
        prev_tmin_c=20.0,
        prev_tmax_c=29.0,
        air_quality_available=False,
        is_forecast=False,
    )
    assert day_only_extreme['status'] == 'ok'
    assert day_only_extreme['components']['heat'] == pytest.approx(1.0)
    assert day_only_extreme['H_t'] >= 0.70
    assert day_only_extreme['air_quality_mode'] == 'unavailable'
    assert 'air' not in day_only_extreme['components']

    # 昼夜复合热浪触发协同加成项
    day_and_night = normalization.compute_layer1_weather_hazard(
        temp_c=39.0,
        tmax_c=39.0,
        tmin_c=28.0,
        rh_pct=70.0,
        wind_ms=1.0,
        prev_tmin_c=27.0,
        prev_tmax_c=38.0,
        air_quality_available=False,
        is_forecast=False,
    )
    assert day_and_night['synergy_bonus'] > 0.0
    assert day_and_night['H_t'] > day_only_extreme['H_t']

    # 7 日预报即使误传 aqi 也绝不纳入空气分量，必须标 unavailable_forecast
    forecast_res = normalization.compute_layer1_weather_hazard(
        temp_c=28.0,
        tmax_c=32.0,
        tmin_c=23.0,
        rh_pct=65.0,
        wind_ms=2.0,
        aqi=250,
        pm25=180,
        air_quality_available=True,
        is_forecast=True,
    )
    assert forecast_res['air_quality_mode'] == 'unavailable_forecast'
    assert 'air' not in forecast_res['components']

    # 实况有新鲜空气质量观测时正常纳入 air
    obs_air = normalization.compute_layer1_weather_hazard(
        temp_c=24.0,
        tmax_c=26.0,
        tmin_c=18.0,
        rh_pct=55.0,
        wind_ms=2.0,
        aqi=180,
        pm25=130,
        air_quality_available=True,
        is_forecast=False,
    )
    assert obs_air['air_quality_mode'] == 'observed'
    assert obs_air['components']['air'] > 0.7

    # Mock 数据 fail-closed
    mock_res = normalization.compute_layer1_weather_hazard(
        temp_c=37.0, tmax_c=39.0, tmin_c=29.0, rh_pct=70.0, wind_ms=1.5, is_mock=True
    )
    assert mock_res['status'] == 'unavailable'
    assert mock_res['H_t'] is None


def test_layer2_hourly_weights_modulation_and_fan_safety_quadrants():
    warm_w = normalization.build_hourly_weights('warm')
    cold_w = normalization.build_hourly_weights('cold')
    assert len(warm_w) == 24 and sum(warm_w) == pytest.approx(1.0)
    assert len(cold_w) == 24 and sum(cold_w) == pytest.approx(1.0)
    assert sum(warm_w[11:17]) > sum(warm_w[5:10])
    assert sum(cold_w[5:10]) > sum(cold_w[11:17])

    # 平移不变性：温度整体 +8°C 不改变逐时归一化权重（防温度幅值重复计权）
    hourly_base = [20.0 + (6.0 if 11 <= h <= 16 else 0.0) for h in range(24)]
    hourly_shifted = [t + 8.0 for t in hourly_base]
    w_base = normalization.build_hourly_weights('warm', hourly_temps=hourly_base)
    w_shift = normalization.build_hourly_weights('warm', hourly_temps=hourly_shifted)
    assert w_base == pytest.approx(w_shift)

    # 未提供作息/农活时标 standard_baseline
    base_l2 = normalization.compute_layer2_exposure_modulation(season='warm')
    assert base_l2['exposure_mode'] == 'standard_baseline'
    assert 0.0 <= base_l2['E_tilde'] <= 1.0

    # 重体力农活 + 无制冷 + 连续热夜显著抬升 E_tilde
    agri_l2 = normalization.compute_layer2_exposure_modulation(
        season='warm',
        agri_intensity_code='heavy',
        indoor_cooling_code='none',
        recent_tmin_desc=[28.5, 28.0, 27.5],
    )
    assert agri_l2['exposure_mode'] == 'personalized_modulation'
    assert agri_l2['E_tilde'] > base_l2['E_tilde']

    # 室外气温或药物类别不能换算成个人卧室风扇安全许可。
    for temp, rh, medication in ((36.0, 30.0, False), (37.2, 60.0, True),
                                  (37.2, 60.0, False), (38.2, 60.0, False)):
        fan = normalization.evaluate_fan_safety_quadrant(temp, rh, 75, has_anticholinergic=medication)
        assert fan['fan_allowed'] is None
        assert fan['fan_alone_sufficient'] is False
        assert fan['fan_upper_limit_c'] is None
        assert '室温' in fan['guidance_zh']

    missing_fan = normalization.evaluate_fan_safety_quadrant(None, 60.0, 75)
    assert missing_fan['status'] == 'unavailable'
    assert missing_fan['fan_allowed'] is None


def test_layer3_med_vulnerability_triple_whammy_and_mild_weather_static_alerts():
    unassessed = normalization.compute_layer3_vulnerability(0.55, medication_class_codes=None)
    assert unassessed['med_profile_status'] == 'unassessed'
    assert unassessed['v_med'] == 0.0
    assert unassessed['V_i'] == pytest.approx(0.55)

    none_med = normalization.compute_layer3_vulnerability(0.55, medication_class_codes=['NONE'])
    assert none_med['med_profile_status'] == 'none_reported'
    assert none_med['V_i'] == pytest.approx(0.55)

    # 同时勾选三种类别才给出三类标记，两种仍保留独立复核入口。
    no_tw = normalization.compute_layer3_vulnerability(
        0.45,
        medication_class_codes=['MED_DIURETIC'],
        season='warm',
    )
    pair = normalization.compute_layer3_vulnerability(
        0.45, medication_class_codes=['MED_DIURETIC', 'MED_NSAID'], season='warm',
    )
    with_tw = normalization.compute_layer3_vulnerability(
        0.45, medication_class_codes=['MED_DIURETIC', 'MED_NSAID', 'MED_RAAS'], season='warm',
    )
    assert pair['triple_whammy_detected'] is False
    assert pair['medication_combination'] == 'two_classes_selected'
    assert with_tw['medication_combination'] == 'three_classes_selected'
    assert no_tw['triple_whammy_detected'] is False
    assert with_tw['triple_whammy_detected'] is True
    assert with_tw['V_i'] > no_tw['V_i']

    # 冷季吸入剂敏感度高于暖季
    cold_inh = normalization.compute_layer3_vulnerability(
        0.40,
        medication_class_codes=['MED_INHALER'],
        season='cold',
    )
    warm_inh = normalization.compute_layer3_vulnerability(
        0.40,
        medication_class_codes=['MED_INHALER'],
        season='warm',
    )
    assert cold_inh['v_med_physio'] > warm_inh['v_med_physio']

    # 温和天（h_heat=0, h_cold=0）仍保留储运/余药静态提示且禁自行停药
    mild_prep = normalization.compute_layer3_vulnerability(
        0.35,
        medication_class_codes=['MED_INSULIN'],
        med_storage_env_code='uncooled_high_heat',
        med_supply_buffer_code='lt_7d',
        med_climate_review_code='pending_review',
        h_heat=0.0,
        h_cold=0.0,
    )
    alert_codes = {item['code'] for item in mild_prep['static_med_prep_alerts']}
    assert {'STORAGE_HIGH_HEAT_RISK', 'SUPPLY_BUFFER_LT_7D', 'CLIMATE_MED_REVIEW_PENDING'} <= alert_codes
    assert all('请勿自行停药' in item['message'] for item in mild_prep['static_med_prep_alerts'])


def test_layer5_aps_sys_prep_and_cap_idempotent_gate():
    # 极端物理热暴露在未建档/居家下仍受 0.85*H_t 兜底，不被压成中低档
    aps_unassessed = normalization.compute_layer5_aps(h_t=1.0, e_tilde=0.0, v_i=0.0)
    assert aps_unassessed['status'] == 'ok'
    assert aps_unassessed['aps_score'] >= 85.0
    assert aps_unassessed['score_role'] == 'exploratory_action_priority'

    aps_zero = normalization.compute_layer5_aps(h_t=0.0, e_tilde=0.0, v_i=0.0)
    assert aps_zero['aps_score'] == pytest.approx(0.0)

    aps_max = normalization.compute_layer5_aps(h_t=1.0, e_tilde=1.0, v_i=1.0)
    assert aps_max['aps_score'] == pytest.approx(100.0)

    sys_prep = normalization.compute_layer5_sys_prep(
        h_t=0.75,
        e_pop_tilde=0.60,
        p_surge=0.80,
        lcc=0.50,
        cap_severity='Severe',
    )
    assert sys_prep['status'] == 'ok'
    assert sys_prep['s_sys'] == pytest.approx(0.70 * 0.80 + 0.30 * 0.50)
    assert sys_prep['final_tier'] >= 3

    # CAP 门控幂等性
    g1 = normalization.apply_cap_idempotent_gate(score=25.0, cap_severity='Extreme')
    g2 = normalization.apply_cap_idempotent_gate(base_tier=g1['final_tier'], cap_severity='Extreme')
    assert g1['final_tier'] == 4
    assert g2['final_tier'] == g1['final_tier']

    g_high = normalization.apply_cap_idempotent_gate(score=90.0, cap_severity='Minor')
    assert g_high['final_tier'] == 4
    assert g_high['cap_upgraded'] is False


@pytest.mark.parametrize('missing', [None, float('nan'), True, -0.1, 1.01])
def test_priority_does_not_impute_zero_for_invalid_components(missing):
    for keys in ((missing, .8, .9), (.8, missing, .9), (.8, .9, missing)):
        a = normalization.compute_layer5_aps(*keys)
        b = normalization.compute_layer5_sys_prep(*keys)
        assert a['status'] == b['status'] == 'unavailable'
        assert a['aps_score'] is b['sys_prep_score'] is None
    assert normalization.compute_layer5_sys_prep(.8, .9, p_surge=.8, lcc=missing)['status'] == 'unavailable'
    assert normalization.compute_layer5_sys_prep(.8, .9, p_surge=.8, lcc=0.)['status'] == 'ok'
    assert normalization.compute_layer5_sys_prep(.8, .9, s_sys=-1, p_surge=.8, lcc=.5)['status'] == 'unavailable'


def test_spatial_water_adjustment_dual_axis_and_leave_one_out_stability():
    cells = [
        {
            'cell_id': 'c1',
            'positive_population_support': True,
            'q3_lst_c_mean': 33.0,
            'permanent_water_pct': 0.0,
            'built_up_pct': 45.0,
            'age65_share_pct': 14.0,
            'tree_cover_pct': 10.0,
            'e2sfca_score': 0.8,
        },
        {
            'cell_id': 'c2',
            'positive_population_support': True,
            'q3_lst_c_mean': 31.2,
            'permanent_water_pct': 50.0,
            'built_up_pct': 8.0,
            'age65_share_pct': 26.0,
            'tree_cover_pct': 15.0,
            'e2sfca_score': 0.2,
        },
        {
            'cell_id': 'c3',
            'positive_population_support': True,
            'q3_lst_c_mean': 32.4,
            'permanent_water_pct': 10.0,
            'built_up_pct': 20.0,
            'age65_share_pct': 20.0,
            'tree_cover_pct': 25.0,
            'e2sfca_score': 0.5,
        },
        {
            'cell_id': 'c4',
            'positive_population_support': False,
            'q3_lst_c_mean': 29.0,
            'permanent_water_pct': 95.0,
            'built_up_pct': 0.0,
            'age65_share_pct': 0.0,
            'tree_cover_pct': 0.0,
            'e2sfca_score': 0.0,
        },
    ]

    adj_res = normalization.adjust_poyang_water_lst(cells)
    assert adj_res['status'] == 'ok' and adj_res['used_for_primary'] is False
    assert adj_res['slope'] < 0.0 and adj_res['fitted_count'] == 2
    shoreline_cell = next(c for c in adj_res['adjusted_cells'] if c['cell_id'] == 'c2')
    assert shoreline_cell['poyang_shoreline_flag'] is True
    assert shoreline_cell['lst_water_adjusted_c'] is None
    assert normalization.adjust_poyang_water_lst(32., 5.)['status'] == 'unavailable'
    assert normalization.adjust_poyang_water_lst(31., 99.6, slope=-.1)['lst_water_adjusted_c'] is None
    assert normalization.adjust_poyang_water_lst([33., 31.2, 32.4], [0., 50., 10.])[
        'adjusted_values'] == [33., None, 33.]

    with_age = [dict(row, age65_amount_band=band, night_lst_c=25.)
                for row, band in zip(adj_res['adjusted_cells'], [12, 1, 5, 0], strict=True)]
    scored = normalization.compute_dual_axis_spatial_scores(with_age)
    by_id = {c['cell_id']: c for c in scored}
    assert by_id['c4']['Risk_burden'] is None and by_id['c4']['comparison_status'] == 'no_population'
    assert by_id['c2']['HVI_intensity'] is None and by_id['c2']['comparison_status'] == 'water_review'
    assert by_id['c1']['Risk_burden'] == pytest.approx(8 + 10 + 9 + 9 + 24)
    assert by_id['c1']['HVI_intensity'] == pytest.approx(8 + 10 + 9 + 9 + 40 * 9 / 21)
    eligible = dict(with_age[1], permanent_water_pct=49.9)
    # 改变试算温差、岸线标签或旧的可达性代理，不影响主图。
    variants = [eligible, dict(eligible, lst_water_adjusted_c=70., e2sfca_score=1., poyang_shoreline_flag=False)]
    a, b = normalization.compute_dual_axis_spatial_scores(variants)
    assert a['HVI_intensity'] == b['HVI_intensity'] > by_id['c1']['HVI_intensity']
    assert a['Risk_burden'] == b['Risk_burden'] < by_id['c1']['Risk_burden']
    assert a['A_deficit'] is None
    kept = [a, by_id['c1'], by_id['c3']]
    stab = normalization.leave_one_out_rank_stability(kept, indicator_keys=('E_score', 'S_rate', 'amount01'))
    assert stab['status'] == 'ok'
    assert set(stab['spearman_by_excluded']) == {'E_score', 'S_rate', 'amount01'}
    assert -1.0 <= stab['min_spearman'] <= 1.0


def test_closed_constants_and_zero_forbidden_terms():
    assert len(constants.MEDICATION_CLASS_CODES) == 15
    assert 'NONE' in constants.MEDICATION_CLASS_CODES
    assert set(constants.CHRONIC_OPTIONS) == {'高血压', '糖尿病', '冠心病', '慢阻肺', '哮喘', '脑卒中', '关节炎'}
    assert '心脑血管敏感' in constants.RISK_TAG_OPTIONS

    root = Path(__file__).resolve().parents[1]
    for rel in (
        'core/constants.py',
        'core/normalization.py',
        'core/health_profiles.py',
        'core/weather.py',
        'migrations/versions/0017_holistic_prep_and_vintage.py',
    ):
        text = (root / rel).read_text(encoding='utf-8')
        for term in FORBIDDEN_TERMS:
            assert term not in text, f'{rel} 不得出现禁用词 {term}'

    # 对 core/db_models.py 仅检查新增字段与 ForecastVintage 定义不含禁用词（避开既有的 users 表名）
    db_models_text = (root / 'core/db_models.py').read_text(encoding='utf-8')
    vintage_block = db_models_text[db_models_text.index('class ForecastVintage'):]
    for term in FORBIDDEN_TERMS:
        assert term not in vintage_block, f'ForecastVintage 不得出现禁用词 {term}'


def test_migration_0017_head_idempotent_upgrade_downgrade_and_forecast_vintage(
    app, db_session, monkeypatch
):
    script = ScriptDirectory.from_config(Config('alembic.ini'))
    assert script.get_heads() == ['0017_holistic_prep_and_vintage']

    # 验证 0017 在仅含 0016 表结构的 SQLite 上幂等升级/降级
    migration = importlib.import_module('migrations.versions.0017_holistic_prep_and_vintage')
    engine = sa.create_engine('sqlite:///:memory:')
    metadata = sa.MetaData()
    sa.Table(
        'family_member_profiles',
        metadata,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('member_id', sa.Integer(), nullable=False),
        sa.Column('medications', sa.Text()),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        monkeypatch.setattr(migration, 'op', operations)
        migration.upgrade()
        migration.upgrade()
        cols = {c['name'] for c in sa.inspect(connection).get_columns('family_member_profiles')}
        tables = set(sa.inspect(connection).get_table_names())
        expected_cols = {
            'medication_class_codes',
            'med_storage_env_code',
            'med_supply_buffer_code',
            'med_climate_review_code',
            'indoor_cooling_code',
            'indoor_heating_code',
        }
        assert expected_cols <= cols
        assert 'forecast_vintages' in tables

        migration.downgrade()
        cols_after = {c['name'] for c in sa.inspect(connection).get_columns('family_member_profiles')}
        tables_after = set(sa.inspect(connection).get_table_names())
        assert expected_cols.isdisjoint(cols_after)
        assert 'forecast_vintages' not in tables_after

    # 验证 ORM 模型 ForecastVintage 可在测试库正常读写
    with app.app_context():
        vintage = ForecastVintage(
            issue_date=date(2026, 7, 15),
            target_date=date(2026, 7, 17),
            lead_day=2,
            source='QWeather',
            vintage_sha256='a' * 64,
            payload_json=json.dumps({'tmax': 37.5, 'tmin': 27.0}),
        )
        db_session.add(vintage)
        db_session.commit()
        assert ForecastVintage.query.filter_by(source='QWeather', lead_day=2).count() == 1


def test_weather_cache_rejects_mock_persistence_consecutive_hot_days_and_hourly_gates(
    app, db_session
):
    fake_redis = _MemoryRedis()
    real_payload = {
        'temperature_range_source': 'daily', 'temperature_range_date': today_local().isoformat(),
        'temperature_range_updated_at': utcnow().isoformat(), 'temperature_estimated': False,
        'weather_point_hash': point_hash(DEFAULT_LOCATION),
        'wind_speed_unit': 'm/s', 'aqi_standard': 'cn-mee',
        'temperature': 34.5,
        'temperature_max': 37.5,
        'temperature_min': 26.5,
        'humidity': 66.0,
        'pressure': 1004.0,
        'weather_condition': '晴',
        'wind_speed': 2.5,
        'pm25': 22.0,
        'aqi': 48,
        'air_quality_available': True,
        'observed_at': utcnow().isoformat(),
        'air_observed_at': utcnow().isoformat(),
        'data_source': 'QWeather',
        'is_mock': False,
    }
    mock_payload = {
        'temperature': 20.0,
        'temperature_max': 25.0,
        'temperature_min': 15.0,
        'humidity': 60.0,
        'is_mock': True,
        'data_source': 'Mock',
    }

    class _SwitchFetcher:
        def __init__(self):
            self.return_live = False

        def get_current_weather(self, _location):
            return dict(real_payload) if self.return_live else dict(mock_payload)

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.extensions['redis_client'] = fake_redis
        fetcher = _SwitchFetcher()
        weather.register_weather_fetcher(fetcher)

        # mock/fallback 绝不能写入 WeatherCache 或 Redis
        w1, cached1 = weather.get_weather_with_cache('都昌县')
        assert w1['is_mock'] is True
        assert cached1 is False
        assert WeatherCache.query.count() == 0
        assert fake_redis.data == {}

        # 旧库中若残留 is_mock=True，_cached_weather_payload_usable 必须返回 False 以便恢复真实天气
        assert weather._cached_weather_payload_usable(mock_payload) is False
        db_session.add(WeatherCache(
            location='都昌县',
            fetched_at=utcnow(),
            payload=json.dumps(mock_payload, ensure_ascii=False),
            is_mock=True,
        ))
        db_session.commit()

        fetcher.return_live = True
        w2, cached2 = weather.get_weather_with_cache('都昌县')
        assert cached2 is False
        assert w2['is_mock'] is False
        assert w2['temperature'] == 34.5
        assert WeatherCache.query.filter_by(location='都昌县').one().is_mock is False

        w3, cached3 = weather.get_weather_with_cache('都昌县')
        assert cached3 is True
        assert w3['temperature'] == 34.5

        # 无真实观测或演示数据不返回虚构天数。
        assert weather.get_consecutive_hot_days('都昌县', target_date=today_local(), today_max=None) is None
        assert weather.get_consecutive_hot_days(
            '都昌县', target_date=today_local(), today_max=37.0, weather_data=mock_payload
        ) is None
        assert weather.get_consecutive_hot_days(
            '都昌县', target_date=today_local(), today_max=30.0, weather_data=real_payload
        ) is None
        assert weather.get_consecutive_hot_days(
            '都昌县', target_date=today_local(), today_max=34.5, weather_data=dict(
                real_payload, temperature_max=34.5, temperature_range_source='daily',
                temperature_range_date=today_local().isoformat(), temperature_range_updated_at=utcnow().isoformat(),
            ),
        ) == 0

        app.config['DEMO_MODE'] = True
        assert weather.get_consecutive_hot_days('都昌县') is None

    # 逐小时序列标准化与校验
    qweather_24h = {
        'code': '200',
        'updateTime': '2026-07-15T00:00+08:00',
        'hourly': [
            {'fxTime': f'2026-07-15T{h:02d}:00+08:00', 'temp': str(26 + h % 8), 'humidity': '65', 'windSpeed': '2.1'}
            for h in range(6)
        ],
    }
    series = weather.normalize_hourly_series(qweather_24h)
    assert len(series) == 6
    assert weather.is_hourly_forecast_usable(qweather_24h, require_humidity=True, require_wind=True,
                                            at='2026-07-15T00:05+08:00') is True
    assert weather.is_hourly_forecast_usable({'is_mock': True, 'hourly': qweather_24h['hourly']}) is False
    assert weather.is_hourly_forecast_usable({'hourly': qweather_24h['hourly'][:2]}, min_points=4) is False


def test_health_profiles_fail_closed_weather_dedup_and_closed_med_codes(app, db_session):
    # 1. weather.temperature=None 绝不可当成 0°C 触发低温<=5°C；真实 0°C 可以触发
    reminder = SimpleNamespace(weather_triggers=json.dumps({'low_temp': 5, 'high_aqi': 100}))
    triggered_missing, _ = health_profiles.reminder_triggered(
        reminder, SimpleNamespace(temperature=None, humidity=None, aqi=None)
    )
    assert triggered_missing is False

    triggered_zero, reason_zero = health_profiles.reminder_triggered(
        reminder, SimpleNamespace(temperature=0.0, humidity=50.0, aqi=None)
    )
    assert triggered_zero is True
    assert '低温≤5°C' in reason_zero

    profile_stub = SimpleNamespace(weather_thresholds=json.dumps({'low_temp': 5, 'high_aqi': 100}))
    assert health_profiles.member_weather_triggered(
        profile_stub, SimpleNamespace(temperature=None, humidity=None, aqi=None)
    ) == []
    assert '低温≤5°C' in health_profiles.member_weather_triggered(
        profile_stub, SimpleNamespace(temperature=0.0, humidity=50.0, aqi=None)
    )

    # 2. 同义 risk_tags 去重 vs 正交标签保留
    member = SimpleNamespace(
        age=72,
        chronic_diseases=json.dumps(['高血压', '糖尿病'], ensure_ascii=False),
    )
    prof_syn = SimpleNamespace(
        risk_tags=json.dumps(['心脑血管敏感', '糖代谢关注'], ensure_ascii=False),
        metrics=None,
        weather_thresholds=None,
    )
    prof_none = SimpleNamespace(risk_tags=None, metrics=None, weather_thresholds=None)
    res_syn = health_profiles.compute_member_risk(member, prof_syn)
    res_none = health_profiles.compute_member_risk(member, prof_none)
    assert res_syn['score'] == res_none['score']
    assert set(res_syn['deduplicated_risk_tags']) == {'心脑血管敏感', '糖代谢关注'}

    prof_orth = SimpleNamespace(
        risk_tags=json.dumps(['心脑血管敏感', '户外劳动者'], ensure_ascii=False),
        metrics=None,
        weather_thresholds=None,
    )
    res_orth = health_profiles.compute_member_risk(member, prof_orth)
    assert res_orth['score'] == res_none['score'] + 5

    # 3. 表单闭合药码解析（拒绝自由文本，NONE 互斥）与数据库往返
    form = MultiDict([
        ('medication_class_codes', 'MED_DIURETIC'),
        ('medication_class_codes', 'MED_NSAID'),
        ('medication_class_codes', 'NONE'),
        ('medication_class_codes', '自由输入假药名'),
        ('med_storage_env_code', 'uncooled_high_heat'),
        ('med_supply_buffer_code', 'lt_7d'),
        ('med_climate_review_code', 'pending_review'),
        ('indoor_cooling_code', 'fan_only'),
        ('indoor_heating_code', 'none'),
    ])
    assert health_profiles.medication_form_error(form)
    assert health_profiles.build_member_profile_form_payload(form)['medication_class_codes'] is None
    form.setlist('medication_class_codes', ['MED_DIURETIC', 'MED_NSAID'])
    assert health_profiles.medication_form_error(form) is None
    payload = health_profiles.build_member_profile_form_payload(form)
    assert json.loads(payload['medication_class_codes']) == ['MED_DIURETIC', 'MED_NSAID']
    assert payload['med_storage_env_code'] == 'uncooled_high_heat'
    assert payload['med_supply_buffer_code'] == 'lt_7d'
    assert payload['indoor_cooling_code'] == 'fan_only'

    with app.app_context():
        user = User(username='med_profile_user', role='user')
        user.set_password('pw123456')
        db_session.add(user)
        db_session.flush()
        db_member = FamilyMember(
            user_id=user.id,
            name='外婆',
            relation='外婆',
            age=76,
            gender='女性',
            chronic_diseases=json.dumps(['高血压'], ensure_ascii=False),
        )
        db_session.add(db_member)
        db_session.flush()
        db_prof = FamilyMemberProfile(member_id=db_member.id, **payload)
        db_session.add(db_prof)
        db_session.commit()

        ctx = health_profiles.profile_to_context(db_prof)
        assert ctx['medication_class_codes'] == ['MED_DIURETIC', 'MED_NSAID']
        assert ctx['med_storage_env_code'] == 'uncooled_high_heat'

        risk = health_profiles.compute_member_risk(db_member, db_prof)
        assert risk['med_profile_status'] == 'assessed'
        assert risk['layer3_vulnerability']['triple_whammy_detected'] is False
        assert risk['layer3_vulnerability']['medication_combination'] == 'two_classes_selected'
        assert risk['score'] == 15 + 25 + 8
        assert risk['static_med_prep_alerts']
