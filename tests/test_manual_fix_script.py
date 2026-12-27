# -*- coding: utf-8 -*-
"""手动安全修复脚本回归测试。"""

from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT_DIR / "scripts" / "complete_manual_fixes.sh"


def test_maintenance_entry_selects_release_contracts(tmp_path, monkeypatch):
    # 用真实脚本和测试文件组装不含 Git 与环境模板的发布目录，只收集用例。
    release = tmp_path / "release"
    files = ("pytest.ini", "scripts/test_fixes.py", "tests/test_comprehensive_fixes.py",
             "tests/test_security_fixes.py", "tests/test_resource_security.py", "tests/geocode_response.py")
    for name in files:
        target = release / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT_DIR / name, target)
    with (release / "tests/test_comprehensive_fixes.py").open("a", encoding="utf-8") as stream:
        stream.write("\n@pytest.mark.manual\ndef test_maintenance_manual(): pass\n"
                     "@pytest.mark.network\ndef test_maintenance_network(): pass\n")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only -p no:cacheprovider")
    result = subprocess.run([sys.executable, "-B", str(release / "scripts/test_fixes.py")], cwd=tmp_path,
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    selected = {line for line in result.stdout.splitlines() if "::" in line}
    assert {
        "tests/test_comprehensive_fixes.py::test_validate_production_config_missing_secret_key",
        "tests/test_security_fixes.py::test_timezone_aware_utcnow",
        "tests/test_security_fixes.py::test_timezone_model_default",
        "tests/test_resource_security.py::test_oversize_body_rejected_before_auth_or_parsing",
    } <= selected
    assert not any(line.rsplit("::", 1)[-1] in {
        "test_public_environment_example_uses_placeholders", "test_maintenance_manual", "test_maintenance_network",
    } for line in selected)


def _classify_value(env_file, key):
    command = (
        f"source '{SCRIPT_PATH}'; "
        f"value=$(read_env_value '{key}' '{env_file}'); "
        "if is_placeholder_secret \"$value\"; then printf placeholder; else printf configured; fi"
    )
    return subprocess.run(
        ["bash", "-c", command], check=True, capture_output=True, text=True
    ).stdout


@pytest.mark.parametrize("key", ["SECRET_KEY", "PAIR_TOKEN_PEPPER"])
@pytest.mark.parametrize(
    "raw_value",
    [
        "",
        "your-secret-key-here",
        "'change-me-min-32-chars' # 旧示例",
        '\"example-secret\" # 旧示例',
        "YOUR_PLACEHOLDER_VALUE",
    ],
)
def test_manual_fix_script_detects_legacy_placeholders(tmp_path, key, raw_value):
    env_file = tmp_path / ".env"
    env_file.write_text(f"{key} = {raw_value}\n", encoding="utf-8")
    assert _classify_value(env_file, key) == "placeholder"


def test_manual_fix_script_accepts_quoted_real_value_with_comment(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        'SECRET_KEY="9f50c89b76e94f739918a54e7c47a6218ca55bc7" # production\n',
        encoding="utf-8",
    )
    assert _classify_value(env_file, "SECRET_KEY") == "configured"


def test_manual_fix_script_corrects_existing_env_permissions(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET_KEY=old\n")
    env_file.chmod(0o666)
    command = f"source '{SCRIPT_PATH}'; write_env_value SECRET_KEY replacement '{env_file}'"
    subprocess.run(["bash", "-c", command], check=True)
    assert env_file.stat().st_mode & 0o777 == 0o600


def test_manual_fix_script_replaces_and_deduplicates_secret_keys(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SECRET_KEY=first-real-value\n"
        "OTHER_SETTING=kept\n"
        "SECRET_KEY=change-me-min-32-chars\n",
        encoding="utf-8",
    )
    command = (
        f"source '{SCRIPT_PATH}'; "
        f"write_env_value SECRET_KEY generated-value '{env_file}'"
    )

    subprocess.run(["bash", "-c", command], check=True)

    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert lines.count("SECRET_KEY=generated-value") == 1
    assert sum(line.startswith("SECRET_KEY=") for line in lines) == 1
    assert "OTHER_SETTING=kept" in lines
    assert env_file.stat().st_mode & 0o777 == 0o600
