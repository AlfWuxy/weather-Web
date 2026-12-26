# -*- coding: utf-8 -*-
"""部署脚本回归测试。"""

import shlex
import subprocess
import sys
from pathlib import Path


def _load_deploy_script():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh"
    return script_path.read_text(encoding="utf-8")


def _load_transport_helper():
    return (Path(__file__).resolve().parents[1] / "scripts" / "deployment_security.sh").read_text(encoding="utf-8")


def _load_precompute_script():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "community_risk_precompute.sh"
    return script_path.read_text(encoding="utf-8")


def test_checkout_and_release_pytest_selection(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    source_checks = {
        "tests/test_architecture.py::test_versioned_python_directories_have_an_architectural_role",
        "tests/test_comprehensive_fixes.py::test_public_environment_example_uses_placeholders",
    }
    runtime_check = "tests/test_architecture.py::test_dependency_reader_resolves_package_and_deferred_imports"
    # 现有网络诊断同时标有 manual，用单标记用例分别验证两项默认排除条件。
    probe = tmp_path / "test_release_markers.py"
    probe.write_text(
        "import pytest\n"
        "@pytest.mark.manual\ndef test_manual(): pass\n"
        "@pytest.mark.network\ndef test_network(): pass\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    def collect(options):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "--collect-only", "-p", "no:cacheprovider",
             "-c", "pytest.ini", *options, *sorted(source_checks), runtime_check, str(probe)],
            cwd=root, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return {line for line in result.stdout.splitlines() if "::" in line}

    # 依次解析本地调用和远端命令的引号，让 pytest 收到部署脚本实际传递的参数。
    deploy_line, = (
        line for line in _load_deploy_script().splitlines()
        if line.startswith("remote_exec ") and " -m pytest " in line
    )
    _, remote_command = shlex.split(deploy_line)
    remote_argv = shlex.split(remote_command)
    assert remote_argv[:6] == ["cd", "$PROJECT_DIR", "&&", "$VENV_DIR/bin/python", "-m", "pytest"]
    deploy_options = remote_argv[6:]

    assert collect(["-q"]) == source_checks | {runtime_check}
    assert collect(deploy_options) == {runtime_check}


def test_deploy_script_checks_units_with_is_active():
    content = _load_deploy_script()

    assert 'check_remote_unit_active "case-weather"' in content
    assert 'check_remote_unit_active "case-weather-cache.timer"' in content
    assert 'check_remote_unit_active "case-weather-dispatch.timer"' in content
    assert 'check_remote_unit_active "case-weather-risk-precompute.timer"' in content
    assert 'systemctl is-active --quiet $unit' in content


def test_deploy_script_no_longer_swallows_systemctl_failures():
    content = _load_deploy_script()

    assert 'case-weather && systemctl restart case-weather && systemctl status --no-pager case-weather || true' not in content
    assert 'case-weather-dispatch.timer && systemctl status --no-pager case-weather-dispatch.timer || true' not in content
    assert 'case-weather-risk-precompute.timer && systemctl status --no-pager case-weather-risk-precompute.timer || true' not in content


def test_deploy_script_pins_duchang_cache_to_free_tier_budget():
    content = _load_deploy_script()

    assert 'WEATHER_SYNC_LOCATIONS=都昌县' in content
    assert 'QWEATHER_CANONICAL_LOCATION=116.20,29.27' in content
    assert 'QWEATHER_MONTHLY_REQUEST_LIMIT=40000' in content
    assert "'cache 30min 2min'" in content
    assert 'START="/bin/bash $PROJECT_DIR/scripts/weather_cache_sync.sh"' in content


def test_deploy_script_sets_precompute_python_path():
    content = _load_deploy_script()

    assert 'Environment=VENV_PY=$VENV_DIR/bin/python' in content


def test_deploy_script_uses_shared_database_backup_resolver():
    content = _load_deploy_script()

    assert "bash scripts/backup.sh --if-present" in content
    assert "PROJECT_DIR='$PROJECT_DIR'" in content
    assert "ENV_FILE='$PROJECT_DIR/.env'" in content
    assert "cp -a instance/health_weather.db" not in content
    assert "redis-server sqlite3" in content


def test_deploy_script_excludes_local_design_drafts():
    content = _load_transport_helper()

    assert "--exclude '.claude'" in content
    assert "--exclude '.superpowers'" in content
    assert "--exclude '.pytest_cache'" in content
    assert "--exclude '/scripts/node_modules/'" in content
    assert "--exclude 'backups'" in content
    assert "--exclude 'output'" in content
    assert "--exclude 'tmp'" in content
    assert "--exclude 'blueprints/tools 2.py'" in content


def test_deploy_script_excludes_root_analysis_dir():
    content = _load_transport_helper()
    flag = "--exclude=/analysis/"

    assert content.count(flag) == 1
    assert "--exclude '/analysis/'" not in content

    rsync_starts = [idx for idx in range(len(content)) if content.startswith("rsync -avz", idx)]
    assert len(rsync_starts) == 1
    for start in rsync_starts:
        end = content.find("$PROJECT_DIR/", start)
        assert end != -1
        assert flag in content[start:end]


def test_deploy_script_requires_https_public_base_url():
    content = _load_deploy_script()

    assert 'verify_deployment_boundary' in content
    assert 'initialize_deploy_security' in content
    assert 'http://$SERVER:5000' not in content


def test_precompute_script_respects_deploy_venv_dir():
    content = _load_precompute_script()

    assert '${DEPLOY_VENV_DIR:+$DEPLOY_VENV_DIR/bin/python}' in content
    assert 'VENV_PY="${VENV_PY:-python3}"' in content
