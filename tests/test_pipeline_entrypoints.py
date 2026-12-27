# -*- coding: utf-8 -*-
"""后台 pipeline 入口契约测试。"""

import importlib
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest


ROOT_DIR = Path(__file__).resolve().parents[1]
PRODUCTION_PIPELINES = (
    'dispatch_alerts',
    'sync_weather_cache',
    'sync_weather_data',
)
DIRECT_PIPELINES = (
    *PRODUCTION_PIPELINES, 'analyze_surnames', 'import_data', 'precompute_community_risk',
)


def _subprocess_env(tmp_path, *, debug=True):
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env.update({
        'DATABASE_URI': f"sqlite:///{tmp_path / 'entrypoint.db'}",
        'SECRET_KEY': 'pipeline-entrypoint-test-key' if debug else '',
        'PAIR_TOKEN_PEPPER': '',
        'DEBUG': 'true' if debug else 'false',
        'DEMO_MODE': '1' if debug else '0',
        'QWEATHER_KEY': '',
        'AMAP_KEY': '',
        'SILICONFLOW_API_KEY': '',
        'RATE_LIMIT_STORAGE_URI': 'memory://',
        'REDIS_URL': '',
    })
    return env


@pytest.mark.parametrize('name', DIRECT_PIPELINES)
def test_pipeline_file_imports_when_repo_is_not_cwd(tmp_path, name):
    """旧 unit 直接运行深层脚本时，也必须能导入项目包。"""
    script_path = ROOT_DIR / 'services' / 'pipelines' / f'{name}.py'
    result = subprocess.run(
        [
            sys.executable,
            '-E',
            '-c',
            (
                "import runpy, sys; "
                "runpy.run_path(sys.argv[1], run_name='pipeline_entrypoint_contract')"
            ),
            str(script_path),
        ],
        cwd=tmp_path,
        env=_subprocess_env(tmp_path, debug=name not in PRODUCTION_PIPELINES),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "No module named 'core'" not in result.stderr


@pytest.mark.parametrize(('name', 'arguments'), [
    *((name, ['--help']) for name in PRODUCTION_PIPELINES),
    ('sync_weather_data', []),
])
def test_production_pipeline_modules_expose_help(tmp_path, name, arguments):
    """生产凭据缺失时，显式帮助和没有选任务的天气同步仍可使用。"""
    result = subprocess.run(
        [sys.executable, '-m', f'services.pipelines.{name}', *arguments],
        cwd=ROOT_DIR,
        env=_subprocess_env(tmp_path, debug=False),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert 'usage:' in result.stdout.lower()


@pytest.mark.parametrize(('name', 'arguments', 'operation'), [
    ('dispatch_alerts', ['--dedupe-hours', '9'], 'dispatch_alerts'),
    ('sync_weather_cache', ['--no-daily'], 'WeatherService'),
    ('sync_weather_data', ['--daily'], 'WeatherService'),
])
def test_running_pipeline_checks_production_config(monkeypatch, name, arguments, operation):
    """真正执行任务时，缺少生产密钥必须在派发、数据库写入或天气请求前报错。"""
    pipeline = importlib.import_module(f'services.pipelines.{name}')
    monkeypatch.setenv('DEBUG', 'false')
    monkeypatch.setenv('SECRET_KEY', '')
    monkeypatch.setattr(sys, 'argv', [name, *arguments])
    monkeypatch.setattr(pipeline, operation, lambda *args, **kwargs: pytest.fail('配置校验前执行了任务'))

    with pytest.raises(RuntimeError, match='SECRET_KEY 未设置'):
        pipeline.main()


def test_combined_weather_sync_creates_one_app(app, db_session, monkeypatch, tmp_path, capsys):
    from core.db_models import WeatherData
    from services.pipelines import sync_weather_data as pipeline

    factory = Mock(return_value=app)
    monkeypatch.setattr('core.app.create_app', factory)
    monkeypatch.setattr(pipeline.WeatherService, 'get_current_weather', lambda self, location: {})
    app.config['DEFAULT_CITY'] = '组合测试社区'
    csv_path = tmp_path / 'weather.csv'
    csv_path.write_text(
        ','.join(pipeline.CSV_RENAME_MAP) + '\n2026-07-11,26,29,23,76,2.5\n', encoding='utf-8',
    )
    monkeypatch.setattr(sys, 'argv', [
        'sync_weather_data', '--backfill', '--csv', str(csv_path), '--daily', '--action-daily',
        '--date', '2026-07-11',
    ])

    pipeline.main()

    factory.assert_called_once_with(register_blueprints=False)
    assert WeatherData.query.filter_by(location='组合测试社区').one().temperature == 26
    output = capsys.readouterr().out
    assert 'CSV backfill:' in output
    assert 'Daily sync:' in output
    assert 'Action daily sync:' in output


@pytest.mark.parametrize(
    ('script_name', 'arguments', 'expected_arguments'),
    (
        (
            'dispatch_alerts.sh',
            ('--dedupe-hours', '9'),
            ('-m', 'services.pipelines.dispatch_alerts', '--dedupe-hours', '9'),
        ),
        (
            'weather_cache_sync.sh',
            ('--no-daily',),
            ('-m', 'services.pipelines.sync_weather_cache', '--no-daily'),
        ),
        (
            'weather_sync.sh',
            (),
            ('-m', 'services.pipelines.sync_weather_data', '--daily', '--action-daily'),
        ),
        (
            'weather_sync.sh',
            ('',),
            ('-m', 'services.pipelines.sync_weather_data', '--daily', '--action-daily', '--date', ''),
        ),
        (
            'weather_sync.sh',
            ('2026-07-11',),
            (
                '-m',
                'services.pipelines.sync_weather_data',
                '--daily',
                '--action-daily',
                '--date',
                '2026-07-11',
            ),
        ),
    ),
)
def test_shell_wrapper_uses_repo_root_and_module_entrypoint(
    tmp_path,
    script_name,
    arguments,
    expected_arguments,
):
    """wrapper 从任意目录启动时，固定切到仓库根并使用 python -m。"""
    fake_python = tmp_path / 'fake-python'
    fake_python.write_text(
        '#!/bin/sh\n'
        'printf "cwd=%s\\n" "$PWD"\n'
        'for arg in "$@"; do printf "arg=%s\\n" "$arg"; done\n',
        encoding='utf-8',
    )
    fake_python.chmod(0o755)

    env = _subprocess_env(tmp_path)
    env['VENV_PY'] = str(fake_python)
    result = subprocess.run(
        ['bash', str(ROOT_DIR / 'scripts' / script_name), *arguments],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f'cwd={ROOT_DIR}' in result.stdout
    actual_arguments = tuple(
        line.removeprefix('arg=')
        for line in result.stdout.splitlines()
        if line.startswith('arg=')
    )
    assert actual_arguments == expected_arguments


@pytest.mark.parametrize('first', ['2026-07-11', ''])
def test_weather_sync_wrapper_rejects_extra_arguments_before_start(tmp_path, first):
    env = _subprocess_env(tmp_path)
    env['VENV_PY'] = str(tmp_path / 'must-not-run')
    result = subprocess.run(
        ['bash', str(ROOT_DIR / 'scripts/weather_sync.sh'), first, 'synthetic-extra'],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 2
    assert 'YYYY-MM-DD' in result.stderr
    assert 'synthetic-extra' not in result.stderr
