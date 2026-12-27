"""在 Windows 原生 cmd 下运行发布的批处理，所有被调用的应用命令只记录参数。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv


LAUNCHER = Path(__file__).with_name("start.bat")
PIP = ("pip", "--isolated", "--disable-pip-version-check", "install")
PROBE = (*PIP, "--dry-run", "--no-index", "-r", "requirements.txt")
INSTALL = (*PIP, "-r", "requirements.txt")
DATABASE = ("flask", "--app", "app", "init-db", "--if-new")
APP = ("app",)

# 三个替身都记录当时的工作目录、解释器和参数，并按用例指定的结果退出。
RECORDER = r'''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with open(os.environ["START_TRACE"], "a", encoding="utf-8") as trace:
    trace.write(json.dumps([os.getcwd(), sys.prefix, COMMAND, *args]) + "\n")
if COMMAND == "pip" and "--dry-run" in args:
    sys.exit(Path(sys.prefix) != Path(os.environ["START_READY"]))
sys.exit(COMMAND == os.environ["START_FAIL"])
'''


def make_project(root):
    project = root / "宜老 天气通"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(LAUNCHER, scripts / "start.bat")
    (project / "requirements.txt").write_text("--no-index\n", encoding="utf-8")
    for name in ("pip", "flask"):
        package = project / name
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "__main__.py").write_text(f"COMMAND = {name!r}\n" + RECORDER, encoding="utf-8")
    (project / "app.py").write_text("COMMAND = 'app'\n" + RECORDER, encoding="utf-8")
    active, local = root / "当前 Python", project / ".venv"
    for prefix in (active, local):
        venv.EnvBuilder(with_pip=False).create(prefix)
    return project, active, local


def check_case(project, label, path_python, ready, fail, steps):
    trace = project.parent / "commands.jsonl"
    trace.write_text("", encoding="utf-8")
    system32 = Path(os.environ["SYSTEMROOT"]) / "System32"
    search_path = [str(system32)]
    if path_python:
        search_path.insert(0, str(path_python / "Scripts"))
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT") if key in os.environ}
    env.update(
        PATH=os.pathsep.join(search_path), PYTHONPATH=str(project), PYTHONDONTWRITEBYTECODE="1",
        TEMP=str(project.parent), TMP=str(project.parent), START_TRACE=str(trace),
        START_READY=str(ready or ""), START_FAIL=fail,
    )
    # 从项目外启动，要求批处理自己处理带空格的中文路径。回车交给末尾的 pause。
    result = subprocess.run(
        [str(system32 / "cmd.exe"), "/d", "/c", "call", str(project / "scripts" / "start.bat")],
        cwd=project.parent, env=env, input=b"\r\n", stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=30,
    )
    recorded = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    actual = [(Path(cwd), Path(prefix), *command) for cwd, prefix, *command in recorded]
    expected = [(project, prefix, *command) for prefix, command in steps]
    if result.returncode != int(bool(fail)) or actual != expected:
        raise AssertionError(
            f"{label} 退出码 {result.returncode}\n预期 {expected!r}\n实际 {actual!r}\n"
            + result.stdout.decode("utf-8", errors="replace")
        )
    print(f"通过 {label}")


def main():
    if sys.platform != "win32":
        raise SystemExit("此项检查需要 Windows 原生 cmd.exe。")
    with tempfile.TemporaryDirectory(prefix="weather-start-") as directory:
        project, active, local = make_project(Path(directory).resolve())
        check_case(project, "当前环境已就绪", active, active, "",
                   [(active, PROBE), (active, DATABASE), (active, APP)])
        check_case(project, "PATH 缺少 Python 时使用已有虚拟环境", None, local, "",
                   [(local, PROBE), (local, DATABASE), (local, APP)])
        check_case(project, "当前环境缺包时直接使用已就绪的项目环境", active, local, "",
                   [(active, PROBE), (local, PROBE), (local, DATABASE), (local, APP)])
        repair = [(active, PROBE), (local, PROBE), (local, INSTALL)]
        check_case(project, "在项目环境补装后启动", active, None, "",
                   [*repair, (local, DATABASE), (local, APP)])
        check_case(project, "补装失败即停止", active, None, "pip", repair)
        check_case(project, "建库失败即停止", active, active, "flask",
                   [(active, PROBE), (active, DATABASE)])
        check_case(project, "应用启动失败返回错误", active, active, "app",
                   [(active, PROBE), (active, DATABASE), (active, APP)])


if __name__ == "__main__":
    main()
