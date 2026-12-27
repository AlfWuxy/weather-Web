#!/usr/bin/env python3
"""从既有维护命令运行 CI 使用的安全行为契约。"""
import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    return subprocess.run([
        # 发布目录没有 .git 和 .env.example，源码专用契约由检出环境的默认 CI 执行。
        sys.executable, '-m', 'pytest', '-q', '-m', 'not manual and not network and not source_checkout',
        'tests/test_comprehensive_fixes.py',
        'tests/test_security_fixes.py::test_timezone_aware_utcnow',
        'tests/test_security_fixes.py::test_timezone_model_default',
        'tests/test_resource_security.py::test_oversize_body_rejected_before_auth_or_parsing',
    ], cwd=root).returncode


if __name__ == '__main__':
    raise SystemExit(main())
