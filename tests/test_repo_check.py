import csv
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath
from shutil import copyfile

import pytest

from core.cooling_contract import LEDGER_HEADER, LEDGER_RELATIVE_PATH
from scripts.check_repo import (
    LEAFLET_DIST, LEAFLET_SHA256, MAX_FILE_BYTES, check, commit_message_errors, git, invalid_subjects,
    is_local_artifact,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def lint_repo(tmp_path):
    git(tmp_path, "init", "-q")
    for relative in [LEDGER_RELATIVE_PATH, *(LEAFLET_DIST / name for name in LEAFLET_SHA256)]:
        dest = tmp_path / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        copyfile(ROOT / relative, dest)
    git(tmp_path, "add", "-A")
    return tmp_path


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


@pytest.mark.parametrize(("path", "source", "message"), [
    ("utils/example.py", "from core import time_utils", "越层导入 core"),
    ("core/example.py", "from services import action_events", "越层导入 services"),
    ("services/example.py", "import blueprints.public", "越层导入 blueprints"),
    ("blueprints/example.py", "import app", "越层导入 app"),
    ("services/example.py", "from openmeteo_requests import Client", "禁止导入运行时依赖"),
    ("core/app.py", "from rpy2 import robjects", "禁止导入运行时依赖"),
    ("services/example.py", "subprocess.run(['/usr/bin/Rscript', 'check.R'])", "禁止调用 Rscript"),
    ("scripts/example.py", "subprocess.Popen(args=['Rscript', 'check.R'])", "禁止调用 Rscript"),
    ("scripts/example.sh", "echo check && exec Rscript check.R", "禁止调用 Rscript"),
    ("scripts/example.sh", 'configuration="/Users/example/config"', "含硬编码的本机用户路径"),
    ("scripts/example.py", r'configuration = r"C:\Users\example\config"', "含硬编码的本机用户路径"),
    ("miniprogram/example.wxss", '@import "/Users/example/local.wxss";', "含硬编码的本机用户路径"),
    ("services/example.py", "ActionEvent.query.filter_by(id=1).delete()", "禁止删除 ActionEvent"),
    ("services/example.py", "from core.db_models import ActionEvent as Event\n"
     "db.session.delete(Event.query.first())", "禁止删除 ActionEvent"),
    ("blueprints/example.py", '@bp.route("/action/event", methods=["PATCH"])\ndef update(): pass',
     "行动事件路由禁止"),
    ("blueprints/example.py", '@bp.delete(rule="/pairs/<int:pair_id>/events")\ndef delete(): pass',
     "行动事件路由禁止"),
    ("blueprints/example.py", "from core.db_models import Pair as Binding\n"
     "pairs = Binding.query.filter(Binding.is_test.is_(False))", "Pair.is_test 过滤须复用"),
    ("services/chronic_risk_service.py", "'{value}'.format_map(values)", "动态格式化 format_map"),
    ("scripts/example.py", "'{value}'.format(**values)", "动态格式化 format"),
])
def test_source_rules_reject_violations(lint_repo, path, source, message):
    file = lint_repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source + "\n", encoding="utf-8")
    git(lint_repo, "add", "--", path)
    errors = check(lint_repo)
    assert len(errors) == 1
    assert errors[0].startswith(path)
    assert message in errors[0]


def test_layer_assembly_format_exception_and_valid_metric_sources(lint_repo):
    sources = {
        "core/app.py": "from blueprints import public",
        "core/example.py": "from utils import parse_date\nreference = 'Rscript'",
        "services/chronic_risk_service.py": "'{count}'.format(**values)",
        "blueprints/example.py": '@bp.route("/action", methods=["POST"])\ndef action(): pass',
        "core/metric_explanations.py": (
            f'spec = {{"source_file": "core/example.py; {LEDGER_RELATIVE_PATH} / analysis/offline.R"}}'
        ),
    }
    for path, source in sources.items():
        file = lint_repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source + "\n", encoding="utf-8")
    git(lint_repo, "add", "-A")
    assert not check(lint_repo)


def test_forbidden_requirements_are_normalized(lint_repo):
    names = ["rpy2", "CLIMADA", "ushahidi", "pygeoapi", "openmeteo-requests", "openmeteo_requests"]
    (lint_repo / "requirements.txt").write_text(
        "# rpy2==1.0\nrequests==2.0\n" + "\n".join(f"{name}[extra]>=1" for name in names),
        encoding="utf-8",
    )
    git(lint_repo, "add", "requirements.txt")
    assert check(lint_repo) == [
        f"requirements.txt:{line} 禁止引入运行时依赖 {name}" for line, name in enumerate(names, 3)
    ]


def test_metric_sources_reject_missing_files_for_both_delimiters(lint_repo):
    file = lint_repo / "core/metric_explanations.py"
    file.parent.mkdir()
    file.write_text(
        f'spec = {{"source_file": "{LEDGER_RELATIVE_PATH}; docs/missing.md / scripts/missing.py"}}\n',
        encoding="utf-8",
    )
    git(lint_repo, "add", "core/metric_explanations.py")
    errors = check(lint_repo)
    assert len(errors) == 2
    assert all("无效的 source_file 路径" in error for error in errors)


def test_cooling_ledger_checks_shape_codes_and_private_numbers(lint_repo):
    ledger = lint_repo / LEDGER_RELATIVE_PATH
    valid_row = dict.fromkeys(LEDGER_HEADER, "")
    valid_row.update(method="phone", result_code="verified", notes_code="ok")
    with ledger.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, LEDGER_HEADER)
        writer.writeheader()
        writer.writerow(valid_row)
    assert check(lint_repo) == []

    phone = "13" + "0" * 9
    citizen_id = "0" * 17 + "X"
    with ledger.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, LEDGER_HEADER)
        writer.writerow({**valid_row, "open_during_alert": "maybe"})
        writer.writerow({**valid_row, "ac": "yes"})
        for value in (phone, citizen_id):
            writer.writerow({**valid_row, "township": value})
        csv.writer(stream).writerow(["too", "short"])
    errors = check(lint_repo)
    assert len(errors) == 5
    assert sum("超出封闭码范围" in error for error in errors) == 2
    assert sum("含疑似手机号或身份证号" in error for error in errors) == 2
    assert "列数与表头不符" in errors[-1]
    assert all(phone not in error and citizen_id not in error for error in errors)

    ledger.write_text(",".join(reversed(LEDGER_HEADER)) + "\n", encoding="utf-8")
    assert check(lint_repo) == [f"{LEDGER_RELATIVE_PATH} 表头与核验契约不符"]
    ledger.unlink()
    assert check(lint_repo) == [f"缺少 {LEDGER_RELATIVE_PATH}"]


@pytest.mark.parametrize("name", sorted(LEAFLET_SHA256))
def test_leaflet_digest_and_missing_asset(lint_repo, name):
    relative = LEAFLET_DIST / name
    file = lint_repo / relative
    file.write_bytes(b"changed asset")
    assert check(lint_repo) == [f"{relative} 缺失或 SHA-256 不符"]
    file.unlink()
    assert check(lint_repo) == [f"{relative} 缺失或 SHA-256 不符"]


def test_commit_subjects_reject_missing_types_vagueness_and_excess_length():
    invalid = ["update", "fix: misc", "fix: " + "字" * 51]
    assert invalid_subjects(invalid + ["docs: 更新离线验证流程", "feat: 新增导出"]) == invalid


@pytest.mark.parametrize(("subject", "expected"), [
    ("fix: update", 1), ("fix: tighten metadata", 0),
    ("fix:\nmetadata", 0), ("fix: " + "x" * 49 + "\nwrap", 1),
])
def test_commit_msg_hook_uses_shared_subject_check(tmp_path, subject, expected):
    message = tmp_path / "message"
    message.write_text(f"\n# 提交说明\n{subject}\n", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(ROOT / ".githooks/commit-msg"), str(message)],
        cwd=ROOT, env={**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True, check=False,
    )
    assert result.returncode == expected


def test_commit_message_skip_matches_actual_merge_state(lint_repo):
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    git(lint_repo, *identity, "commit", "-qm", "fix: base")
    git(lint_repo, "switch", "-qc", "merge-topic")
    git(lint_repo, *identity, "commit", "-qm", "fix: branch change", "--allow-empty")
    git(lint_repo, "switch", "-q", "-")
    message = lint_repo / "message"
    message.write_text("Merge branch 'merge-topic'\n", encoding="utf-8")

    assert commit_message_errors(lint_repo, message)
    git(lint_repo, *identity, "merge", "--no-ff", "--no-commit", "merge-topic")
    assert not commit_message_errors(lint_repo, message)


def test_commit_range_applies_the_same_subject_rules(lint_repo):
    git(lint_repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fix: update")
    assert check(lint_repo, "HEAD") == ["提交标题需使用项目格式：fix: update"]


@pytest.mark.parametrize("branch, expected", [("main", 1), ("master", 1), ("codex/fix/example", 0)])
def test_local_pre_push_hook_protects_default_branches(branch, expected):
    hook = ROOT / ".githooks/pre-push"
    result = subprocess.run(
        ["sh", str(hook)],
        input=f"refs/heads/work local refs/heads/{branch} remote\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected


def test_check_reports_filename_without_printing_the_secret(lint_repo):
    private_data = "BEGIN " + "PRIVATE KEY"
    (lint_repo / "tests").mkdir()
    (lint_repo / "tests/reference.md").write_text(private_data, encoding="utf-8")
    with (lint_repo / "oversized.csv").open("wb") as stream:
        stream.truncate(MAX_FILE_BYTES + 1)
    git(lint_repo, "add", "tests/reference.md", "oversized.csv")

    errors = check(lint_repo)
    assert len(errors) == 2
    assert any(error.startswith("tests/reference.md ") for error in errors)
    assert any(error.startswith("oversized.csv ") for error in errors)
    assert all(private_data not in error for error in errors)
