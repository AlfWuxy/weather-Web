#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仓库边界、架构分层、安全与契约静态检查工具（零三方依赖）。"""
from __future__ import annotations

import ast
import csv
import hashlib
import json
import py_compile
import re
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 禁止提交进产品主仓库的路径规则（参考 .gitignore 与仓库边界要求）
FORBIDDEN_TRACKED_PATTERNS = re.compile(
    r"(^\.env($|\.)"
    r"|^\.claude/"
    r"|^\.superpowers/"
    r"|^\.playwright-cli/"
    r"|^\.learnings/"
    r"|^\.worktrees/"
    r"|^output/"
    r"|^outputs/"
    r"|^backups/"
    r"|^tmp/"
    r"|^analysis/"
    r"|^_to_delete/"
    r"| 2\."
    r"|\.DS_Store$"
    r"|^BUG_FIX_PROMPT\.md$"
    r"|\.(docx|xlsx)$"
    r"|^models/.*\.pkl$"
    r"|^scripts/download_backup\.sh$"
    r"|^docs/(algorithm-audit|product-growth|product|security|reviews|reports|status)/)"
)

SECRET_PATTERN = re.compile(
    r"(AKIA[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|BEGIN (?:RSA|OPENSSH|EC) PRIVATE KEY)"
)
LOCAL_ABS_PATH_PATTERN = re.compile(r"(/Users/|C:\\\\Users\\\\|C:\\Users\\)")
PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_CARD_PATTERN = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

MAX_TRACKED_FILE_BYTES = 10 * 1024 * 1024

CODE_PREFIXES = ("app.py", "config.py", "core/", "blueprints/", "services/", "utils/", "scripts/")
RUNTIME_CODE_PREFIXES = ("app.py", "config.py", "core/", "blueprints/", "services/", "utils/")
SECRET_CODE_EXTENSIONS = (".py", ".sh", ".js", ".html", ".json", ".yml", ".yaml")

FORBIDDEN_OSS_PACKAGES = frozenset({
    "rpy2",
    "climada",
    "ushahidi",
    "pygeoapi",
    "openmeteo-requests",
    "openmeteo_requests",
})
FORBIDDEN_OSS_IMPORTS = frozenset({
    "rpy2",
    "climada",
    "ushahidi",
    "pygeoapi",
    "openmeteo_requests",
})

COOLING_LEDGER_HEADER = [
    "verified_at",
    "resource_id",
    "resource_type",
    "township",
    "method",
    "open_during_alert",
    "alert_open_note_code",
    "ac",
    "water",
    "seats",
    "toilet",
    "step_free",
    "shade",
    "transport_need",
    "result_code",
    "notes_code",
]
COOLING_LEDGER_ENUMS = {
    "method": frozenset({"phone", "onsite", "official_doc"}),
    "open_during_alert": frozenset({"yes", "no", "unknown", "conditional"}),
    "alert_open_note_code": frozenset({"", "same_hours", "extended", "closed_on_alert", "staff_dependent"}),
    "transport_need": frozenset({"walkable", "bus", "ride_needed", "unknown"}),
    "result_code": frozenset({"verified", "unverified", "closed", "relocated"}),
    "notes_code": frozenset({"ok", "no_answer", "wrong_number", "hours_changed", "relocated", "refused"}),
}

LEAFLET_SHA256 = {
    "static/vendor/leaflet/dist/leaflet.css": "337bfca5cabd03b39815b2700febe2b3b7edf55921c59cd49f88ecb328212303",
    "static/vendor/leaflet/dist/leaflet.js": "85d455b4522415f6badc42a0e7d17c919d100347d6b8958bd0dc738fdecd6d50",
}

COMMIT_HEADER_RE = re.compile(
    r"^(feat|fix|refactor|docs|style|chore|test|ci|perf|build)(\([a-zA-Z0-9._/-]+\))?: (.+)$"
)
VAGUE_COMMIT_SUBJECTS = frozenset({"update", "test", "misc", "wip", "fix", "tmp", "changes"})


def _git_files(root: Path, include_untracked: bool = False) -> list[str]:
    """返回仓库内文件列表；无 git 元数据时回退目录遍历。"""
    if (root / ".git").exists():
        cmd = ["git", "-C", str(root), "ls-files"]
        if include_untracked:
            cmd.extend(["--cached", "--others", "--exclude-standard"])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return sorted(set(line for line in proc.stdout.splitlines() if line))

    files: list[str] = []
    skip_dirs = {".git", "venv", ".venv", "__pycache__", ".pytest_cache", ".worktrees", ".claude", "node_modules"}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in skip_dirs for part in path.relative_to(root).parts):
            continue
        files.append(rel)
    return sorted(files)


def _iter_python_files(root: Path, prefixes: tuple[str, ...]) -> list[Path]:
    """收集指定前缀下存在的 Python 文件（含新建未暂存文件）。"""
    result: list[Path] = []
    for rel in _git_files(root, include_untracked=True):
        if not rel.endswith(".py"):
            continue
        if rel in prefixes or any(rel.startswith(p) for p in prefixes if p.endswith("/")):
            full = root / rel
            if full.is_file():
                result.append(full)
    return result


def check_forbidden_tracked_files(root: Path = PROJECT_ROOT) -> list[str]:
    """检查是否存在禁止进入主仓库的已跟踪文件。"""
    errors: list[str] = []
    for rel in _git_files(root, include_untracked=False):
        if rel == ".env.example":
            continue
        if FORBIDDEN_TRACKED_PATTERNS.search(rel):
            errors.append(f"禁止跟踪的文件: {rel}")
    return errors


def check_secrets_and_private_ops(root: Path = PROJECT_ROOT) -> list[str]:
    """检查已跟踪及待提交源码中是否泄露密钥、私钥或本机绝对路径。"""
    errors: list[str] = []
    excluded_exact = {
        ".github/workflows/ci.yml",
        "scripts/repo_lint.py",
        "data/models/final_single_model_ar1_profile.json",
    }
    candidates = set(_git_files(root, include_untracked=False))
    for rel in _git_files(root, include_untracked=True):
        if any(rel == p or rel.startswith(p) for p in (*CODE_PREFIXES, "templates/", "static/", "miniprogram/")):
            candidates.add(rel)

    for rel in sorted(candidates):
        if rel in excluded_exact or rel.startswith(("tests/", "vendor/")):
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        for lineno, line in enumerate(text.splitlines(), start=1):
            if SECRET_PATTERN.search(line):
                errors.append(f"疑似真实密钥或私钥: {rel}:{lineno}")
            if rel.endswith(SECRET_CODE_EXTENSIONS) and LOCAL_ABS_PATH_PATTERN.search(line):
                errors.append(f"禁止硬编码本机用户路径: {rel}:{lineno}")
    return errors


def check_file_sizes(root: Path = PROJECT_ROOT, max_bytes: int = MAX_TRACKED_FILE_BYTES) -> list[str]:
    """检查已跟踪文件大小不超过 10 MB。"""
    errors: list[str] = []
    for rel in _git_files(root, include_untracked=False):
        path = root / rel
        if path.is_file():
            size = path.stat().st_size
            if size > max_bytes:
                errors.append(f"文件超过 {max_bytes} bytes: {rel} ({size})")
    return errors


def check_syntax(root: Path = PROJECT_ROOT) -> list[str]:
    """检查 Python 源码编译语法与 Shell 脚本语法。"""
    errors: list[str] = []
    for py_file in _iter_python_files(root, CODE_PREFIXES):
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            rel = py_file.relative_to(root).as_posix()
            errors.append(f"Python 语法错误 ({rel}): {exc.msg}")

    shell_files: list[Path] = []
    scripts_dir = root / "scripts"
    if scripts_dir.is_dir():
        shell_files.extend(sorted(scripts_dir.glob("*.sh")))
    hooks_dir = root / ".githooks"
    if hooks_dir.is_dir():
        shell_files.extend(sorted(p for p in hooks_dir.iterdir() if p.is_file()))

    for sh_file in shell_files:
        proc = subprocess.run(["bash", "-n", str(sh_file)], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            rel = sh_file.relative_to(root).as_posix()
            errors.append(f"Shell 语法错误 ({rel}): {proc.stderr.strip()}")
    return errors


def _imported_roots(tree: ast.AST) -> set[str]:
    """提取 AST 中导入的顶层模块名。"""
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def check_layer_boundaries(root: Path = PROJECT_ROOT) -> list[str]:
    """强制执行模块分层依赖边界：utils <- core <- services <- blueprints <- app。"""
    errors: list[str] = []
    forbidden_by_layer = {
        "utils": frozenset({"blueprints", "services", "app"}),
        "core": frozenset({"blueprints", "services", "app"}),
        "services": frozenset({"blueprints", "app"}),
        "blueprints": frozenset({"app"}),
    }
    for py_file in _iter_python_files(root, ("utils/", "core/", "services/", "blueprints/")):
        rel = py_file.relative_to(root).as_posix()
        layer = rel.split("/", 1)[0]
        if rel == "core/app.py":
            # 应用工厂负责装配蓝图与扩展钩子，允许导入 blueprints/services
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            errors.append(f"AST 解析失败 ({rel}): {exc}")
            continue
        bad = sorted(_imported_roots(tree) & forbidden_by_layer[layer])
        if bad:
            errors.append(f"越层导入 ({rel}): 禁止导入 {', '.join(bad)}")
    return errors


def check_open_source_boundaries(root: Path = PROJECT_ROOT) -> list[str]:
    """确保生产依赖和在线代码不引入 R/CLIMADA/Ushahidi/pygeoapi/Open-Meteo SDK。"""
    errors: list[str] = []
    req_path = root / "requirements.txt"
    if req_path.is_file():
        for lineno, raw in enumerate(req_path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            pkg = re.split(r"[=<>!~\[\s;]", line, maxsplit=1)[0].lower()
            if pkg in FORBIDDEN_OSS_PACKAGES:
                errors.append(f"requirements.txt 禁止引入运行时依赖 {pkg} (line {lineno})")

    for py_file in _iter_python_files(root, RUNTIME_CODE_PREFIXES):
        rel = py_file.relative_to(root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue
        bad_mods = sorted(_imported_roots(tree) & FORBIDDEN_OSS_IMPORTS)
        if bad_mods:
            errors.append(f"运行时代码禁止导入外部重型依赖 ({rel}): {', '.join(bad_mods)}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                val = node.value.strip()
                if val == "Rscript" or val.startswith("Rscript "):
                    errors.append(f"运行时代码禁止调用 Rscript ({rel}:{getattr(node, 'lineno', 0)})")
    return errors


def _expr_contains_name(node: ast.AST, target: str) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == target:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr == target:
            return True
    return False


def check_action_event_append_only(root: Path = PROJECT_ROOT) -> list[str]:
    """保护 ActionEvent 表 append-only 约束：禁止删除调用或 HTTP DELETE/PUT/PATCH 路由。"""
    errors: list[str] = []
    for py_file in _iter_python_files(root, ("core/", "blueprints/", "services/", "utils/")):
        rel = py_file.relative_to(root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "delete" and _expr_contains_name(node.func.value, "ActionEvent"):
                    errors.append(f"禁止批量删除 ActionEvent ({rel}:{node.lineno})")
                if node.func.attr == "delete" and any(
                    _expr_contains_name(arg, "ActionEvent") for arg in node.args
                ):
                    errors.append(f"禁止删除 ActionEvent ({rel}:{node.lineno})")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "route":
                        route_path = ""
                        if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                            route_path = dec.args[0].value
                        if "action" in route_path and ("action_events" in route_path or "/action" in route_path):
                            for kw in dec.keywords:
                                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                                    methods = {
                                        elt.value.upper()
                                        for elt in kw.value.elts
                                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                    }
                                    bad_methods = sorted(methods & {"DELETE", "PUT", "PATCH"})
                                    if bad_methods:
                                        errors.append(
                                            f"ActionEvent 路由禁止写删方法 {bad_methods} ({rel}:{dec.lineno})"
                                        )
    return errors


def check_cooling_ledger_csv(root: Path = PROJECT_ROOT) -> list[str]:
    """校验避暑资源核验台账 CSV 的表头、封闭码与零 PII 约束。"""
    errors: list[str] = []
    ledger = root / "docs" / "data" / "cooling_verification_ledger.csv"
    if not ledger.is_file():
        return errors

    with ledger.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        return ["cooling_verification_ledger.csv 不能为空"]
    if rows[0] != COOLING_LEDGER_HEADER:
        errors.append(f"cooling_verification_ledger.csv 表头不匹配: {rows[0]}")
        return errors

    for idx, row in enumerate(rows[1:], start=2):
        if len(row) != len(COOLING_LEDGER_HEADER):
            errors.append(f"cooling_verification_ledger.csv 第 {idx} 行列数异常: {len(row)}")
            continue
        record = dict(zip(COOLING_LEDGER_HEADER, row))
        for col, allowed in COOLING_LEDGER_ENUMS.items():
            val = (record.get(col) or "").strip()
            if val not in allowed:
                errors.append(f"cooling_verification_ledger.csv 第 {idx} 行 {col}={val!r} 非允许封闭码")
        joined = ",".join(row)
        if PHONE_PATTERN.search(joined) or ID_CARD_PATTERN.search(joined):
            errors.append(f"cooling_verification_ledger.csv 第 {idx} 行疑似包含手机号或身份证号")
    return errors


def check_miniprogram_contracts(root: Path = PROJECT_ROOT) -> list[str]:
    """校验小程序配置安全域名及页面/tabBar 注册完整性。"""
    errors: list[str] = []
    config_js = root / "miniprogram" / "config.js"
    if config_js.is_file():
        text = config_js.read_text(encoding="utf-8")
        match = re.search(r"PROD_API_BASE_URL\s*=\s*['\"]([^'\"]*)['\"]", text)
        if not match:
            errors.append("miniprogram/config.js 缺少 PROD_API_BASE_URL 定义")
        else:
            url = match.group(1).strip()
            if not url.startswith("https://"):
                errors.append(f"miniprogram/config.js PROD_API_BASE_URL 必须为 HTTPS: {url!r}")
            if any(bad in url.lower() for bad in ("example.com", "your-domain", "localhost", "127.0.0.1")):
                errors.append(f"miniprogram/config.js PROD_API_BASE_URL 含占位或本地地址: {url!r}")

    app_json = root / "miniprogram" / "app.json"
    if app_json.is_file():
        try:
            payload = json.loads(app_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return [f"miniprogram/app.json JSON 解析失败: {exc}"]
        pages = payload.get("pages") or []
        if "pages/pending/index" not in pages:
            errors.append("miniprogram/app.json pages 缺少 pages/pending/index")
        tab_list = (payload.get("tabBar") or {}).get("list") or []
        tab_paths = {item.get("pagePath") for item in tab_list if isinstance(item, dict)}
        if "pages/pending/index" not in tab_paths:
            errors.append("miniprogram/app.json tabBar.list 缺少 pages/pending/index")
        for page in pages:
            for ext in (".js", ".wxml", ".json"):
                target = root / "miniprogram" / f"{page}{ext}"
                if not target.is_file():
                    errors.append(f"miniprogram 页面缺少文件: miniprogram/{page}{ext}")
    return errors


def check_leaflet_vendor_hashes(root: Path = PROJECT_ROOT) -> list[str]:
    """校验本地固定 Leaflet 静态文件的 SHA-256 指纹。"""
    errors: list[str] = []
    for rel, expected in LEAFLET_SHA256.items():
        path = root / rel
        if not path.is_file():
            errors.append(f"缺少本地 Leaflet 文件: {rel}")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            errors.append(f"Leaflet 文件哈希不匹配 ({rel}): 期望 {expected}, 实际 {actual}")
    return errors


def check_metric_source_files(root: Path = PROJECT_ROOT) -> list[str]:
    """校验 core/metric_explanations.py 中引用的源码与文档路径真实存在。"""
    errors: list[str] = []
    metric_file = root / "core" / "metric_explanations.py"
    if not metric_file.is_file():
        return errors

    checked_prefixes = CODE_PREFIXES + ("static/", "templates/", "models/", "docs/", "scripts/")
    tree = ast.parse(metric_file.read_text(encoding="utf-8"), filename="core/metric_explanations.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key_node, val_node in zip(node.keys, node.values):
                if (
                    isinstance(key_node, ast.Constant)
                    and key_node.value == "source_file"
                    and isinstance(val_node, ast.Constant)
                    and isinstance(val_node.value, str)
                ):
                    for part in re.split(r";|\s+/\s+", val_node.value):
                        candidate = part.strip()
                        if any(candidate.startswith(pfx) for pfx in checked_prefixes):
                            if not (root / candidate).exists():
                                errors.append(f"metric_explanations.py source_file 路径不存在: {candidate}")
    return errors


STRICT_DOCSTRING_BLUEPRINTS = (
    "analysis.py",
    "admin.py",
    "api.py",
    "health.py",
    "status.py",
    "tools.py",
)
LEGACY_FORMAT_ALLOWLIST = frozenset({"services/chronic_risk_service.py"})


def check_route_docstrings_and_filters(root: Path = PROJECT_ROOT) -> list[str]:
    """检查核心蓝图路由 docstring 完整性，并禁止蓝图私自过滤 Pair.is_test。"""
    errors: list[str] = []
    bp_dir = root / "blueprints"
    if not bp_dir.is_dir():
        return errors

    for py_file in sorted(bp_dir.glob("*.py")):
        rel = py_file.relative_to(root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if py_file.name in STRICT_DOCSTRING_BLUEPRINTS and isinstance(node, ast.FunctionDef):
                has_route = any(
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "route"
                    for dec in node.decorator_list
                )
                if has_route and not ast.get_docstring(node):
                    errors.append(f"核心蓝图路由缺少 docstring: {rel}:{node.lineno}:{node.name}")
            # 禁止在 blueprints 层手写 Pair.is_test 过滤，统一复用 services/action_events.py。
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "is_test"
                and _expr_contains_name(node.value, "Pair")
            ):
                errors.append(
                    f"禁止在蓝图直接过滤 Pair.is_test，请复用 active_analysis_pair_ids ({rel}:{node.lineno})"
                )
    return errors


def check_unsafe_string_formatting(root: Path = PROJECT_ROOT) -> list[str]:
    """限制高风险动态模板插值（.format_map 与非白名单 .format(**kwargs)）。"""
    errors: list[str] = []
    for py_file in _iter_python_files(root, ("core/", "blueprints/", "services/", "utils/", "scripts/")):
        rel = py_file.relative_to(root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr == "format_map":
                errors.append(f"禁止使用不安全的 .format_map() 模板插值 ({rel}:{node.lineno})")
            elif node.func.attr == "format" and rel not in LEGACY_FORMAT_ALLOWLIST:
                if any(kw.arg is None for kw in node.keywords):
                    errors.append(f"禁止在非白名单模块使用 .format(**kwargs) ({rel}:{node.lineno})")
    return errors


def check_commit_message(message: str) -> list[str]:
    """校验提交标题格式（Conventional Commits）并拒绝模糊标题。"""
    lines = [line.strip() for line in message.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        return ["提交说明不能为空"]
    subject = lines[0]
    if subject.startswith(("Merge ", "Revert ", "fixup!", "squash!")):
        return []
    match = COMMIT_HEADER_RE.match(subject)
    if not match:
        return [f"提交标题必须使用 <type>: <summary>（feat/fix/refactor/docs/style/chore/test/ci）: {subject!r}"]
    summary = match.group(3).strip().lower()
    if summary in VAGUE_COMMIT_SUBJECTS or len(summary) < 2:
        return [f"禁止模糊提交标题: {subject!r}"]
    return []


def run_ci_checks(root: Path = PROJECT_ROOT) -> list[str]:
    """执行全部仓库静态与契约检查并返回错误列表。"""
    checks = (
        check_forbidden_tracked_files,
        check_secrets_and_private_ops,
        check_file_sizes,
        check_syntax,
        check_layer_boundaries,
        check_open_source_boundaries,
        check_action_event_append_only,
        check_cooling_ledger_csv,
        check_miniprogram_contracts,
        check_leaflet_vendor_hashes,
        check_metric_source_files,
        check_route_docstrings_and_filters,
        check_unsafe_string_formatting,
    )
    errors: list[str] = []
    for fn in checks:
        errors.extend(fn(root))
    return errors


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--commit-msg-file" in args:
        idx = args.index("--commit-msg-file")
        if idx + 1 >= len(args):
            print("缺少 --commit-msg-file 参数", file=sys.stderr)
            return 2
        msg_path = Path(args[idx + 1])
        errors = check_commit_message(msg_path.read_text(encoding="utf-8"))
        if errors:
            for err in errors:
                print(err, file=sys.stderr)
            return 1
        return 0

    errors = run_ci_checks(PROJECT_ROOT)
    if errors:
        for err in errors:
            print(f"[repo_lint] {err}", file=sys.stderr)
        return 1
    print("repo_lint: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
