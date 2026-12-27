"""同步入口共用安全传输边界；进程失败测试见test_deployment_security。"""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_sync_requires_existing_boundary_before_upload():
    content = (ROOT / "scripts/sync.sh").read_text()
    assert content.index("verify_deployment_boundary") < content.index("upload_files")
    assert content.count("verify_deployment_boundary") == 2
    assert "source \"$SCRIPT_DIR/deployment_security.sh\"" in content


def test_shared_transport_keeps_failures_and_private_files_excluded():
    content = (ROOT / "scripts/deployment_security.sh").read_text()
    assert "set -euo pipefail" in content
    assert "StrictHostKeyChecking=yes" in content
    assert "--exclude=/analysis/" in content
    assert "--exclude '.env*'" in content
    assert "send \"yes" not in content


@pytest.mark.parametrize("mode", ["local", "upload"])
def test_upload_filters_development_files_and_keeps_runtime_assets(tmp_path, mode):
    source, destination = tmp_path / "source", tmp_path / "release"
    destination.mkdir()
    target_only = destination / "existing-file"
    target_only.write_text("keep", encoding="utf-8")
    kept = {"app.py", "scripts/check_responsive_ui.cjs", "static/js/site.js", "static/vendor/icons/font.woff2",
            "templates/page.html", "services/analysis/rules.py", ".coveragerc", "static/htmlcov/product.css",
            "build/architecture-assets/manifest.json", "build/runtime/site.js", "static/build/architecture/site.css"}
    excluded = {".mypy_cache/3.12/module.json", "services/.mypy_cache/3.12/module.json",
                ".ruff_cache/version/check", "utils/.ruff_cache/version/check", ".pytest_cache/report",
                "htmlcov/index.html", ".coverage", ".coverage.worker", "scripts/node_modules/runtime/index.js",
                "analysis/artifact.csv", "instance/private.db", ".env.example", "build/architecture/index.html",
                "build/architecture/runtime.dot", "build/architecture/all.dot", "build/architecture/routes.txt"}
    for name in kept | excluded:
        fixture = source / name
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text("synthetic", encoding="utf-8")
    # 执行部署使用的 upload_files，只把远端目的地替换成本地临时目录；所有过滤由真实 rsync 执行。
    command = r'''
        source "$1"
        if [[ "$4" == local ]]; then
            rsync_release "$2/" "$3/"
            exit
        fi
        LOCAL_DIR="$2" PROJECT_DIR="$3" SERVER=offline.invalid DEPLOY_LOGIN=fixture SSH_RSYNC=/bin/false
        rsync() {
            local args=("$@")
            local last=$(( ${#args[@]} - 1 ))
            [[ ${args[last]} == "$DEPLOY_LOGIN@$SERVER:$PROJECT_DIR/" ]] || return 1
            args[last]="$PROJECT_DIR/"
            command rsync "${args[@]}"
        }
        upload_files
    '''
    subprocess.run(["bash", "-c", command, "test", str(ROOT / "scripts/deployment_security.sh"),
                    str(source), str(destination), mode], check=True, capture_output=True, text=True, timeout=20)
    transferred = {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()}
    assert transferred == kept | {target_only.name}
    assert target_only.read_text(encoding="utf-8") == "keep"
