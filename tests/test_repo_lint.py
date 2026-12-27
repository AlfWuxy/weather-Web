"""在临时 Git 仓库验证本地与 CI 共用的边界检查。"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

from scripts.repo_lint import file_problem


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "repo_lint.py"
SAMPLE = b"ghp_" + b"X" * 20
LIMIT = 10 * 1024 * 1024


def write(root, name, data=b"example"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def lint(root):
    return subprocess.run([sys.executable, "-B", str(SCRIPT), "--ci"], cwd=root,
                          capture_output=True, text=True, timeout=15)


def test_cli_checks_worktree_or_reports_missing_git(tmp_path, monkeypatch):
    # 发布机可没有 Git，仓库 CI 在 pytest 前会独立执行同一条真实命令。
    if shutil.which("git") is None:
        result = lint(tmp_path)
        assert result.returncode == 2
        assert result.stderr.strip() == "无法运行 Git 或读取工作树目录"
        return
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    write(tmp_path, ".gitignore", b".env.local\nprivate-cache/\n")
    example = write(tmp_path, ".env.example")
    subprocess.run(["git", "add", "--", ".env.example"], cwd=tmp_path, check=True)
    write(tmp_path, ".env.local", SAMPLE)
    nested = write(tmp_path, "docs/.env.example")
    write(tmp_path, "docs/output/含空格\n的文件.md")
    write(tmp_path, "tests/fixture.py", SAMPLE)
    write(tmp_path, ".github/workflows/ci.yml", SAMPLE)
    result = lint(tmp_path / "docs")
    assert result.returncode == 0, result.stderr
    assert "共 6 个文件" in result.stdout

    # 同一仓库中同时检查被强制跟踪的忽略文件、工作区修改和未跟踪文件。
    subprocess.run(["git", "add", "--force", "--", ".env.local"], cwd=tmp_path, check=True)
    example.write_bytes(b"PRIVATE-CONTEXT " + SAMPLE + b" \n")
    raw_diff = subprocess.run(["git", "diff", "--check"], cwd=tmp_path, capture_output=True)
    assert raw_diff.returncode != 0 and b"PRIVATE-CONTEXT" in raw_diff.stdout + raw_diff.stderr
    nested.write_bytes(SAMPLE)
    private_file = write(tmp_path, "private-cache/file.txt", SAMPLE)
    (tmp_path / "public-link").symlink_to(private_file)
    tracked_file = write(tmp_path, "versioned/file.txt")
    subprocess.run(["git", "add", "--", "versioned/file.txt"], cwd=tmp_path, check=True)
    tracked_file.unlink()
    tracked_file.parent.rmdir()
    tracked_file.parent.symlink_to(private_file.parent, target_is_directory=True)
    write(tmp_path, "sub/.env")
    write(tmp_path, "src/副本\n 2.py")
    write(tmp_path, f"src/{SAMPLE.decode()}.bin", b"\x00PRIVATE-CONTEXT " + SAMPLE)
    with write(tmp_path, "tests/large.bin").open("wb") as stream:
        stream.truncate(LIMIT + 1)
    result = lint(tmp_path)
    assert result.returncode == 1
    assert not result.stdout
    assert set(result.stderr.splitlines()) == {
        "禁止提交的路径 '.env.local'", "禁止提交的路径 'sub/.env'", "禁止提交的路径 'src/副本\\n 2.py'",
        "疑似凭据 '.env.example'", "疑似凭据 'docs/.env.example'", "疑似凭据 'src/[redacted].bin'",
        "无法核验仓库内的常规文件 'public-link'", "无法核验仓库内的常规文件 'versioned'",
        "无法核验仓库内的常规文件 'versioned/file.txt'",
        "文件超过 10 MiB 'tests/large.bin'",
    }


def test_all_forbidden_paths(tmp_path):
    names = [".env", ".env.example.local", "sub/.env.prod", ".env.local/.env.example",
             ".claude/trace", ".superpowers/draft", ".playwright-cli/trace", "output/.env.example",
             "backups/archive", "doc/file 2.py", "doc/.DS_Store"]
    for name in names:
        write(tmp_path, name)
        assert file_problem(tmp_path, name) == "禁止提交的路径"


def test_credential_signatures_in_binary_and_text_files(tmp_path):
    samples = [b"AKIA" + b"2" * 16, b"sk-" + b"ab_-" * 5,
               *(b"gh" + bytes([letter]) + b"_" + b"x" * 20 for letter in b"pousr"),
               *(b"BEGIN " + kind + b" PRIVATE KEY" for kind in (b"RSA", b"OPENSSH", b"EC"))]
    for sample in samples:
        write(tmp_path, "payload.bin", b"\x00 " + sample)
        assert file_problem(tmp_path, "payload.bin") == "疑似凭据"
    for name in (".env.example", "docs/.env.example"):
        write(tmp_path, name)
        assert file_problem(tmp_path, name) is None
        write(tmp_path, name, SAMPLE)
        assert file_problem(tmp_path, name) == "疑似凭据"


def test_size_missing_and_outside_files(tmp_path, tmp_path_factory):
    path = write(tmp_path, "limit.bin")
    with path.open("rb+") as stream:
        stream.truncate(LIMIT)
        assert file_problem(tmp_path, path.name) is None
        stream.truncate(LIMIT + 1)
        assert file_problem(tmp_path, path.name) == "文件超过 10 MiB"
    assert file_problem(tmp_path, "missing.txt") == "文件读取失败"
    outside = write(tmp_path_factory.mktemp("outside"), "private", SAMPLE)
    (tmp_path / "external").symlink_to(outside)
    assert file_problem(tmp_path, "external") == "无法核验仓库内的常规文件"


def test_ci_diff_preserves_arguments_and_status_without_logging_lines(tmp_path, monkeypatch):
    workflow = (SCRIPT.parents[1] / ".github/workflows/ci.yml").read_text()
    step = workflow.split("      - name: 检查变更与仓库边界\n", 1)[1].split("      - name:", 1)[0]
    command = step.split("        run: |\n", 1)[1]
    git = write(tmp_path, "bin/git", b'#!/bin/sh\nprintf "%s\\n" "$@" > git-args\n'
                b'echo PRIVATE-CONTEXT\necho PRIVATE-ERROR >&2\nexit "$DIFF_STATUS"\n')
    python = write(tmp_path, "bin/python3", b'#!/bin/sh\nprintf "%s\\n" "$@" > lint-args\n')
    git.chmod(0o700)
    python.chmod(0o700)
    monkeypatch.setenv("PATH", str(git.parent))
    monkeypatch.setenv("GITHUB_BASE_REF", "fixture")
    lint_args = tmp_path / "lint-args"
    for event, expected_args in (
        ("pull_request", ["diff", "--check", "origin/fixture...HEAD"]),
        ("push", ["show", "--check", "--oneline", "--no-renames", "HEAD"]),
    ):
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
        for status in (0, 23):
            monkeypatch.setenv("DIFF_STATUS", str(status))
            lint_args.unlink(missing_ok=True)
            result = subprocess.run(["/bin/bash", "-e", "-o", "pipefail", "-c", command],
                                    cwd=tmp_path, capture_output=True, text=True, timeout=10)
            assert result.returncode == status
            assert (tmp_path / "git-args").read_text().splitlines() == expected_args
            assert not result.stdout
            if status:
                assert "git diff --check" in result.stderr and "PRIVATE" not in result.stderr
                assert not lint_args.exists()
            else:
                assert not result.stderr
                assert lint_args.read_text().splitlines() == ["scripts/repo_lint.py", "--ci"]


def test_git_errors_do_not_print_tool_output(tmp_path, monkeypatch):
    # 坏掉的 Git 可能已输出半份清单或敏感上下文，这些内容不能出现在诊断中。
    fake_git = write(tmp_path, "bin/git", b'#!/bin/sh\nif [ "$1" = rev-parse ]; then pwd; exit 0; fi\n'
                     b'echo PRIVATE-CONTEXT >&2\nexit 23\n')
    fake_git.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_git.parent))
    result = lint(tmp_path)
    assert result.returncode == 2
    assert result.stderr.strip() == "Git 仓库文件枚举失败（退出码 23）"
    fake_git.write_bytes(b'#!/bin/sh\nif [ "$1" = rev-parse ]; then pwd; else printf PRIVATE-CONTEXT; fi\n')
    result = lint(tmp_path)
    assert result.returncode == 2
    assert result.stderr.strip() == "Git 文件清单为空或不完整"
    fake_git.write_bytes(b"#!/bin/sh\nprintf PRIVATE-CONTEXT\n")
    result = lint(tmp_path)
    assert result.returncode == 2
    assert result.stderr.strip() == "Git 未返回有效的工作树根目录"
    fake_git.unlink()
    result = lint(tmp_path)
    assert result.returncode == 2
    assert result.stderr.strip() == "无法运行 Git 或读取工作树目录"
