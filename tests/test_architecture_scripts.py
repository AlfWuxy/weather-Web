"""只从仓内 Shell 命令的静态引用追踪运维依赖。"""
import shlex
import subprocess
import sys

from scripts.architecture_graph import ROOT, change_impact, dependency_graph


def test_shell_graph_recognizes_commands_without_running_them(tmp_path):
    scripts = tmp_path / 'scripts'
    hooks = tmp_path / '.githooks'
    services = tmp_path / 'services'
    for directory in (scripts, hooks, services):
        directory.mkdir()
    for name in ('direct.py', 'conditional.py', 'pipe.py', 'relative.py', 'unused.py'):
        (scripts / name).write_text('raise AssertionError("不应执行脚本")')
    (services / 'worker.py').write_text('')
    (scripts / 'library.sh').write_text('python3 "$SCRIPT_DIR/direct.py"')
    (scripts / 'plain.sh').write_text('exec python3 -m services.worker "$@"')
    (hooks / 'pre-push').write_text('#!/bin/sh\npython3 scripts/relative.py\n')
    marker = tmp_path / 'executed'
    (scripts / 'entry.sh').write_text(f'#!/bin/bash\ntouch {shlex.quote(str(marker))}\n' + '''
source "$SCRIPT_DIR/library.sh"
python3 -B "$SCRIPT_DIR/direct.py" argument
[ ! -e "$ENV_FILE" ] || python3 "$SCRIPT_DIR/conditional.py"
printf '%s' "$value" | python3 "$SCRIPT_DIR/pipe.py"
python3 scripts/relative.py
exec "$VENV_PY" -m services.worker "$@"
''')
    (scripts / 'noise.sh').write_text('''#!/bin/bash
# python3 "$SCRIPT_DIR/unused.py"
echo 'source "$SCRIPT_DIR/library.sh"'
echo "example
python3 scripts/unused.py
"
remote_exec "python3 scripts/unused.py"
cat <<'EXAMPLE'
python3 "$SCRIPT_DIR/unused.py"
EXAMPLE
ssh example << REMOTE
\tREMOTE
python3 scripts/unused.py
REMOTE
python3 '/outside/unused.py'
python3 '$SCRIPT_DIR/unused.py'
python3 "$SCRIPT_DIR/unused.py extra"
python3 "$SCRIPT_DIR/unused.py"suffix
python3 "$SCRIPT_DIR/$name.py"
python3 "$SCRIPT_DIR/../scripts/unused.py"
python3 scripts/missing.py
source "$SCRIPT_DIR/linked.sh"
exec "python3 extra" -m services.worker
''')
    (tmp_path / 'external.sh').write_text('python3 scripts/unused.py')
    (scripts / 'linked.sh').symlink_to(tmp_path / 'external.sh')
    (scripts / 'comments.sh').write_text(
        '# 仅注释以反斜杠结尾 \\\npython3 scripts/direct.py\n'
        'echo "<<EXAMPLE"\ncat <<- "BODY"\npython3 scripts/unused.py\n\tBODY\n'
        'python3 scripts/relative.py\n'
    )
    graph = dependency_graph(tmp_path, include_tooling=True, include_ui=True)
    assert graph['scripts/entry.sh'] == {
        'scripts/library.sh', 'scripts.direct', 'scripts.conditional', 'scripts.pipe',
        'scripts.relative', 'services.worker',
    }
    assert graph['scripts/library.sh'] == {'scripts.direct'}
    assert graph['scripts/plain.sh'] == {'services.worker'}
    assert graph['.githooks/pre-push'] == {'scripts.relative'}
    assert graph['scripts/noise.sh'] == set()
    assert graph['scripts/comments.sh'] == {'scripts.direct', 'scripts.relative'}
    assert 'scripts/linked.sh' not in graph
    assert not marker.exists()
    assert 'scripts/entry.sh' not in dependency_graph(tmp_path, include_tooling=True)
    assert '.githooks/pre-push' not in dependency_graph(tmp_path, include_ui=True)


def test_maintenance_scripts_connect_to_their_real_commands():
    graph = dependency_graph(include_tooling=True, include_ui=True)
    assert {'scripts.sqlite_path', 'scripts.backup_privacy'} <= graph['scripts/backup.sh']
    assert {'scripts.secure_environment', 'scripts.deployment_security'} <= graph['scripts/deployment_security.sh']
    assert {'scripts/deployment_security.sh', 'scripts.secure_environment'} <= graph['scripts/deploy.sh']
    assert 'scripts/deployment_security.sh' in graph['scripts/sync.sh']
    assert 'scripts.secure_environment' in graph['scripts/quick_fix.sh']
    assert {'scripts.secure_environment', 'scripts.test_fixes'} <= graph['scripts/complete_manual_fixes.sh']
    assert '.githooks/pre-push' in graph
    layers = change_impact(graph, {'scripts.secure_environment'})
    assert 'scripts/deployment_security.sh' in layers[0]
    assert 'scripts/sync.sh' in layers[1]


def test_impact_cli_finds_backup_through_the_database_resolver():
    result = subprocess.run(
        [sys.executable, 'scripts/architecture_graph.py', '--impact', 'core/database_paths.py'],
        cwd=ROOT, check=True, capture_output=True, text=True,
    )
    levels = result.stdout.splitlines()
    assert 'scripts.sqlite_path' in levels[1]
    assert 'scripts/backup.sh' in levels[2]
