#!/usr/bin/env python3
"""从既有维护命令运行 CI 使用的安全行为契约。"""
import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    return subprocess.run([
        sys.executable, '-m', 'pytest', '-q',
        'tests/test_comprehensive_fixes.py',
        'tests/test_security_fixes.py::test_timezone_aware_utcnow',
        'tests/test_security_fixes.py::test_timezone_model_default',
        'tests/test_resource_security.py::test_oversize_body_rejected_before_auth_or_parsing',
    ], cwd=root).returncode


if __name__ == '__main__':
    raise SystemExit(main())
