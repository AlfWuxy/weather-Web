from pathlib import PurePosixPath

import pytest

from scripts.check_repo import MAX_FILE_BYTES, check, git, invalid_subjects, is_local_artifact, routing_imports


@pytest.mark.parametrize("name", [
    ".env", ".env.wechat-release", "data/.env.backup", "docs/revised 2.md",
    ".claude/snapshot.md", ".secrets/settings.json", "storage/health_weather.db",
    "data/research/local.xlsx", "models/predictor.pkl", "outputs/verification.csv",
    "scripts/__pycache__/check.cpython-312.pyc", "static/.DS_Store",
])
def test_private_files_and_generated_outputs_are_rejected(name):
    assert is_local_artifact(PurePosixPath(name))


@pytest.mark.parametrize("name", [
    ".env.example", "docs/data/cooling_verification_ledger.csv",
    "data/models/final_single_model_ar1_profile.json", "static/vendor/leaflet/LICENSE",
    "docs/systemd/case-weather-cache.service", "scripts/backup.sh",
])
def test_product_inputs_and_templates_are_allowed(name):
    assert not is_local_artifact(PurePosixPath(name))


def test_routing_imports_respect_the_app_factory_boundary():
    allowed_service = "from flask import current_app\nfrom core.time_utils import utcnow"
    assert routing_imports(allowed_service) == []
    dependency = "def handler():\n    from blueprints.public import bp\nimport core.app, app"
    assert routing_imports(dependency) == [2, 3]


def test_commit_subjects_reject_missing_types_vagueness_and_excess_length():
    invalid = ["update", "fix: misc", "fix: " + "字" * 51]
    assert invalid_subjects(invalid + ["docs: 更新离线验证流程", "feat: 新增导出"]) == invalid


def test_check_reports_filename_without_printing_the_secret(tmp_path):
    git(tmp_path, "init", "-q")
    private_data = "BEGIN " + "PRIVATE KEY"
    (tmp_path / "reference.md").write_text(private_data, encoding="utf-8")
    with (tmp_path / "oversized.csv").open("wb") as stream:
        stream.truncate(MAX_FILE_BYTES + 1)
    git(tmp_path, "add", "reference.md", "oversized.csv")

    errors = check(tmp_path)
    assert len(errors) == 2
    assert any(error.startswith("reference.md ") for error in errors)
    assert any(error.startswith("oversized.csv ") for error in errors)
    assert all(private_data not in error for error in errors)
