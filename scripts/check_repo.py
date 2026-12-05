from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath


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


def git(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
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


def routing_imports(source: str) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            modules = (node.module or "",)
        else:
            continue
        if any(module.split(".")[0] in {"app", "blueprints"} for module in modules):
            lines.append(node.lineno)
    return sorted(lines)


def invalid_subjects(subjects: list[str]) -> list[str]:
    return [
        subject for subject in subjects
        if not COMMIT_SUBJECT.fullmatch(subject)
        or subject.split(": ", 1)[1].strip().casefold() in VAGUE_SUBJECTS
    ]


def check(root: Path, commit_range: str | None = None) -> list[str]:
    errors = []
    tracked = sorted(set(git_paths(git(root, "ls-files", "-z", "--cached"))))
    for relative in tracked:
        if is_local_artifact(relative):
            errors.append(f"{relative} 属于本地或私有文件")
            continue
        check_imports = (
            relative != PurePosixPath("core/app.py")
            and relative.parts[0] in {"core", "services", "utils"}
        )
        file = root / relative
        if not file.is_file():
            continue
        size = file.stat().st_size
        if size > MAX_FILE_BYTES:
            errors.append(f"{relative} 超过 10 MiB（{size} bytes）")
        if check_imports and relative.suffix == ".py":
            for line in routing_imports(file.read_text(encoding="utf-8")):
                errors.append(f"{relative}:{line} 依赖 Web 路由层")

    # 只输出文件名，避免将疑似密钥写入 CI 日志。
    hits = git(
        root, "grep", "-I", "-l", "-z", "-E", SECRET_PATTERN, "--", ".",
        ":(exclude)tests/**", ":(exclude)scripts/check_repo.py", allowed=(0, 1),
    )
    errors.extend(f"{file} 含疑似密钥或私钥" for file in git_paths(hits))
    if commit_range:
        subjects = git(root, "log", "--no-merges", "--format=%s", commit_range).decode().splitlines()
        errors.extend(f"提交标题需使用项目格式：{subject}" for subject in invalid_subjects(subjects))
    return errors


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--commit-range", help="仅检查此范围内的非合并提交标题")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    errors = check(root, args.commit_range)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
