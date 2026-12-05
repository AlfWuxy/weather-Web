from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from core.cooling_contract import LEDGER_CHOICES, LEDGER_HEADER, LEDGER_RELATIVE_PATH, has_private_numbers


MAX_FILE_BYTES = 10 * 1024 * 1024
LOCAL_DIRECTORIES = frozenset({
    ".aws", ".claude", ".learnings", ".playwright-cli", ".pytest_cache",
    ".ruff_cache", ".secrets", ".superpowers", ".venv", ".vscode",
    ".worktrees", "__pycache__", "backups", "instance", "node_modules", "venv",
})
LOCAL_ROOTS = frozenset({"analysis", "output", "outputs", "tmp", "_to_delete"})
LOCAL_SUFFIXES = frozenset({".db", ".key", ".pem", ".pyc", ".sqlite", ".sqlite3"})
SECRET_PATTERN = (
    r"(AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}"
    r"|BEGIN ((RSA|OPENSSH|EC|DSA) )?PRIVATE KEY)"
)
COMMIT_SUBJECT = re.compile(r"(feat|fix|docs|style|refactor|chore): \S.{0,49}")
VAGUE_SUBJECTS = frozenset({"update", "test", "misc"})
LAYER_ORDER = {name: rank for rank, name in enumerate(("utils", "core", "services", "blueprints", "app"))}
SOURCE_DIRS = LAYER_ORDER.keys() | {
    "scripts", "migrations", "templates", "static", "miniprogram", ".githooks", ".github",
}
SOURCE_SUFFIXES = frozenset({
    ".py", ".sh", ".bat", ".js", ".html", ".css", ".wxml", ".wxss", ".json", ".yml", ".yaml",
})
LOCAL_USER_PATH = re.compile(r"/Users/|[A-Z]:\\+Users\\+", re.I)
FORBIDDEN_DEPENDENCIES = frozenset({"rpy2", "climada", "ushahidi", "pygeoapi", "openmeteo-requests"})
REQUIREMENT_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*")
RSCRIPT_COMMAND = re.compile(
    r"""(?:^|[;&|])\s*(?:(?:exec|command|env)\s+)*["']?(?:[^\s"';&|]*[/\\])?Rscript(?:\.exe)?(?=$|[\s"';&|])""",
    re.M | re.I,
)
PROCESS_CALLS = frozenset({"run", "Popen", "call", "check_call", "check_output", "system", "popen"})
ACTION_ROUTE = re.compile(
    r"(?:^|/)(?:action(?:[-_]events?)?|action-log|elder-mode|pairs/[^/]+/events)(?:/|$)",
)
MUTATING_METHODS = frozenset({"DELETE", "PUT", "PATCH"})
LEAFLET_DIST = Path("static/vendor/leaflet/dist")
LEAFLET_SHA256 = {
    "leaflet.css": "337bfca5cabd03b39815b2700febe2b3b7edf55921c59cd49f88ecb328212303",
    "leaflet.js": "85d455b4522415f6badc42a0e7d17c919d100347d6b8958bd0dc738fdecd6d50",
}


def git(
    root: Path, *args: str, allowed: tuple[int, ...] = (0,), stdin: bytes | None = None,
) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True)
    if result.returncode not in allowed:
        raise RuntimeError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def git_paths(output: bytes) -> list[PurePosixPath]:
    return [PurePosixPath(part.decode("utf-8", "surrogateescape"))
            for part in output.split(b"\0") if part]


def is_local_artifact(path: PurePosixPath) -> bool:
    if path == PurePosixPath(".env.example"):
        return False
    return (
        path.parts[0] in LOCAL_ROOTS
        or bool(LOCAL_DIRECTORIES.intersection(path.parts[:-1]))
        or path.name == ".env"
        or path.name.startswith(".env.")
        or path.name in {".DS_Store", "Thumbs.db"}
        or path.suffix.lower() in LOCAL_SUFFIXES
        or " 2." in path.name
        or (path.parts[0] == "models" and path.suffix.lower() == ".pkl")
        or (path.parts[:2] == ("data", "research") and path.suffix.lower() == ".xlsx")
    )


def normalized_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.lower())


def imported_modules(node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, ast.Import):
        return tuple(alias.name.split(".")[0] for alias in node.names)
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        return (node.module.split(".")[0],)
    return ()


def literal_string(node: ast.AST | None) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def references_model(node: ast.AST, names: set[str]) -> bool:
    return any(
        (isinstance(part, ast.Name) and part.id in names)
        or (isinstance(part, ast.Attribute) and part.attr in names)
        for part in ast.walk(node)
    )


def mutating_action_route(decorator: ast.AST) -> bool:
    if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
        return False
    args = {arg.arg: arg.value for arg in decorator.keywords}
    path = decorator.args[0] if decorator.args else args.get("rule")
    if not ACTION_ROUTE.search(literal_string(path)):
        return False
    if decorator.func.attr.upper() in MUTATING_METHODS:
        return True
    methods = args.get("methods")
    return decorator.func.attr == "route" and isinstance(methods, (ast.List, ast.Tuple, ast.Set)) and any(
        literal_string(method).upper() in MUTATING_METHODS for method in methods.elts
    )


def invokes_rscript(call: ast.Call) -> bool:
    command = call.args[0] if call.args else next(
        (keyword.value for keyword in call.keywords if keyword.arg in {"args", "command"}),
        None,
    )
    parts = command.elts if isinstance(command, (ast.List, ast.Tuple)) else [command]
    return any(RSCRIPT_COMMAND.search(literal_string(part)) for part in parts)


def check_python(root: Path, relative: PurePosixPath, source: str) -> list[str]:
    tree = ast.parse(source, filename=str(relative))
    nodes = list(ast.walk(tree))
    errors = []
    layer = LAYER_ORDER.get(relative.parts[0], LAYER_ORDER.get(relative.stem))
    factory = relative.as_posix() == "core/app.py"
    models = {"ActionEvent": {"ActionEvent"}, "Pair": {"Pair"}}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module == "core.db_models":
            for alias in node.names:
                if alias.name in models and alias.asname:
                    models[alias.name].add(alias.asname)
    for node in nodes:
        for module in imported_modules(node):
            if normalized_package(module) in FORBIDDEN_DEPENDENCIES:
                errors.append(f"{relative}:{node.lineno} 禁止导入运行时依赖 {module}")
            if layer is not None and not factory and LAYER_ORDER.get(module, -1) > layer:
                errors.append(f"{relative}:{node.lineno} 越层导入 {module}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(mutating_action_route(decorator) for decorator in node.decorator_list):
                errors.append(f"{relative}:{node.lineno} 行动事件路由禁止 DELETE/PUT/PATCH")
        if (relative.parts[0] == "blueprints" and isinstance(node, ast.Attribute)
                and node.attr == "is_test" and references_model(node.value, models["Pair"])):
            errors.append(f"{relative}:{node.lineno} Pair.is_test 过滤须复用 active_analysis_pair_ids")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        method = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if method in PROCESS_CALLS and invokes_rscript(node):
            errors.append(f"{relative}:{node.lineno} 禁止调用 Rscript")
        if method == "delete" and references_model(node, models["ActionEvent"]):
            errors.append(f"{relative}:{node.lineno} 禁止删除 ActionEvent")
        if isinstance(func, ast.Attribute) and (method == "format_map" or (
            method == "format" and relative.as_posix() != "services/chronic_risk_service.py"
            and any(keyword.arg is None for keyword in node.keywords)
        )):
            errors.append(f"{relative}:{node.lineno} 禁止模板动态格式化 {method}")
    if relative.as_posix() == "core/metric_explanations.py":
        errors.extend(check_metric_sources(root, nodes))
    return errors


def check_metric_sources(root: Path, nodes: list[ast.AST]) -> list[str]:
    errors = []
    for node in nodes:
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if literal_string(key) != "source_file":
                continue
            for part in re.split(r";|\s+/\s+", literal_string(value)):
                source = PurePosixPath(part.strip())
                if source.parts[:1] == ("analysis",) and ".." not in source.parts:
                    continue
                if source.is_absolute() or ".." in source.parts or not (root / source).is_file():
                    errors.append(f"core/metric_explanations.py:{value.lineno} 无效的 source_file 路径")
    return errors


def check_requirements(file: Path) -> list[str]:
    errors = []
    for lineno, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
        name = REQUIREMENT_NAME.match(line.lstrip())
        if name and normalized_package(name[0]) in FORBIDDEN_DEPENDENCIES:
            errors.append(f"requirements.txt:{lineno} 禁止引入运行时依赖 {name[0]}")
    return errors


def check_cooling_ledger(root: Path) -> list[str]:
    errors = []
    ledger = root / LEDGER_RELATIVE_PATH
    if not ledger.is_file():
        return [f"缺少 {LEDGER_RELATIVE_PATH}"]
    try:
        with ledger.open(encoding="utf-8", newline="") as stream:
            rows = csv.DictReader(stream, strict=True)
            if rows.fieldnames != LEDGER_HEADER:
                return [f"{LEDGER_RELATIVE_PATH} 表头与核验契约不符"]
            for row in rows:
                location = f"{LEDGER_RELATIVE_PATH}:{rows.line_num}"
                if None in row or None in row.values():
                    errors.append(f"{location} 列数与表头不符")
                    continue
                errors.extend(
                    f"{location} {field} 超出封闭码范围"
                    for field, choices in LEDGER_CHOICES.items() if row[field].strip() not in choices
                )
                if has_private_numbers(row.values()):
                    errors.append(f"{location} 含疑似手机号或身份证号")
    except (csv.Error, UnicodeError):
        errors.append(f"{LEDGER_RELATIVE_PATH} CSV 格式错误")
    return errors


def check_leaflet(root: Path) -> list[str]:
    errors = []
    for name, expected in LEAFLET_SHA256.items():
        path = LEAFLET_DIST / name
        file = root / path
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != expected:
            errors.append(f"{path} 缺失或 SHA-256 不符")
    return errors


def invalid_subjects(subjects: list[str]) -> list[str]:
    return [
        subject for subject in subjects
        if not COMMIT_SUBJECT.fullmatch(subject)
        or subject.split(": ", 1)[1].strip().casefold() in VAGUE_SUBJECTS
    ]


def commit_subject_errors(subjects: list[str]) -> list[str]:
    return [f"提交标题需使用项目格式：{subject}" for subject in invalid_subjects(subjects)]


def commit_message_errors(root: Path, message: Path) -> list[str]:
    merge_head = git(root, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
    if Path(merge_head.decode().strip()).is_file():
        return []
    cleaned = git(root, "stripspace", "--strip-comments", stdin=message.read_bytes()).decode()
    paragraph = cleaned.partition("\n\n")[0]
    return commit_subject_errors([" ".join(paragraph.splitlines())])


def check(root: Path, commit_range: str | None = None) -> list[str]:
    errors = []
    tracked = sorted(set(git_paths(git(root, "ls-files", "-z", "--cached"))))
    for relative in tracked:
        if is_local_artifact(relative):
            errors.append(f"{relative} 属于本地或私有文件")
            continue
        file = root / relative
        if not file.is_file():
            continue
        size = file.stat().st_size
        if size > MAX_FILE_BYTES:
            errors.append(f"{relative} 超过 10 MiB（{size} bytes）")
        if relative.as_posix() == "requirements.txt":
            errors.extend(check_requirements(file))
        is_source = relative.parts[0] in SOURCE_DIRS or relative.as_posix() in {"app.py", "config.py"}
        shell = relative.suffix in {".sh", ".bat"} or relative.parts[0] == ".githooks"
        if (is_source and relative.parts[:2] != ("static", "vendor")
                and (shell or relative.suffix in SOURCE_SUFFIXES)):
            source = file.read_text(encoding="utf-8")
            if relative.as_posix() != "scripts/check_repo.py" and LOCAL_USER_PATH.search(source):
                errors.append(f"{relative} 含硬编码的本机用户路径")
            if shell and RSCRIPT_COMMAND.search(source):
                errors.append(f"{relative} 禁止调用 Rscript")
            if relative.suffix == ".py":
                errors.extend(check_python(root, relative, source))

    # 只输出文件名，避免将疑似密钥写入 CI 日志。
    hits = git(
        root, "grep", "-I", "-l", "-z", "-E", SECRET_PATTERN, "--", ".",
        ":(exclude)scripts/check_repo.py", allowed=(0, 1),
    )
    errors.extend(f"{file} 含疑似密钥或私钥" for file in git_paths(hits))
    errors.extend(check_cooling_ledger(root))
    errors.extend(check_leaflet(root))
    if commit_range:
        subjects = git(root, "log", "--no-merges", "--format=%s", commit_range).decode().splitlines()
        errors.extend(commit_subject_errors(subjects))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    subjects = parser.add_mutually_exclusive_group()
    subjects.add_argument("--commit-range", help="检查此范围内的非合并提交标题")
    subjects.add_argument("--commit-msg-file", type=Path, help="只检查本地提交标题")
    args = parser.parse_args()
    if args.commit_msg_file:
        errors = commit_message_errors(ROOT, args.commit_msg_file)
    else:
        errors = check(ROOT, args.commit_range)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
