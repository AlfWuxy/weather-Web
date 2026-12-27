"""用 Git 文件清单检查仓库路径、疑似凭据和文件体积。"""
import argparse
from contextlib import ExitStack
import errno
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


MAX_BYTES = 10 * 1024 * 1024
FORBIDDEN_ROOTS = (".claude/", ".superpowers/", ".playwright-cli/", "output/", "backups/")
CREDENTIAL = re.compile(
    rb"AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}"
    rb"|BEGIN (?:RSA|OPENSSH|EC) PRIVATE KEY"
)


def file_problem(root, name):
    parts = name.split("/")
    env_parts = parts[:-1] if parts[-1] == ".env.example" else parts
    if (any(part == ".env" or part.startswith(".env.") for part in env_parts)
            or name.startswith(FORBIDDEN_ROOTS) or " 2." in name or name.endswith(".DS_Store")):
        return "禁止提交的路径"
    if any(part in ("", ".", "..") for part in parts):
        return "无法核验仓库内的常规文件"
    # 逐层用目录句柄打开，索引中的父目录即使被换成链接，也不会读到目标。
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as opened:
            parent = os.open(root, directory_flags)
            opened.callback(os.close, parent)
            for part in parts[:-1]:
                parent = os.open(part, directory_flags, dir_fd=parent)
                opened.callback(os.close, parent)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            opened.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "无法核验仓库内的常规文件"
            with open(fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            return "无法核验仓库内的常规文件"
        return "文件读取失败"

    if len(data) > MAX_BYTES:
        return "文件超过 10 MiB"
    if not name.startswith("tests/") and name != ".github/workflows/ci.yml" and CREDENTIAL.search(data):
        return "疑似凭据"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ci", required=True, action="store_true", help="执行仓库边界检查")
    parser.parse_args()
    try:
        raw_root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], stderr=subprocess.DEVNULL)
        root = Path(os.fsdecode(raw_root.removesuffix(b"\n")))
        if not root.is_absolute():
            print("Git 未返回有效的工作树根目录", file=sys.stderr)
            return 2
        root = root.resolve(strict=True)
        listing = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as error:
        print(f"Git 仓库文件枚举失败（退出码 {error.returncode}）", file=sys.stderr)
        return 2
    except (OSError, RuntimeError):
        print("无法运行 Git 或读取工作树目录", file=sys.stderr)
        return 2
    if not listing.endswith(b"\0"):
        print("Git 文件清单为空或不完整", file=sys.stderr)
        return 2

    names = sorted(set(listing[:-1].split(b"\0")))
    failed = False
    for raw_name in names:
        problem = file_problem(root, os.fsdecode(raw_name))
        if problem:
            # 文件名也可能含凭据或换行，日志只输出转义后的相对路径。
            name = os.fsdecode(CREDENTIAL.sub(b"[redacted]", raw_name))
            print(f"{problem} {name!r}", file=sys.stderr)
            failed = True
    if failed:
        return 1
    print(f"仓库边界检查通过，共 {len(names)} 个文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
