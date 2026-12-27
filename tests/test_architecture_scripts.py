"""从仓内静态引用追踪运维和界面验收入口。"""
import shlex
import subprocess
import sys

import pytest

from scripts.architecture_graph import ROOT, change_impact, cycle_edges, dependency_graph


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


def test_node_entries_reach_real_files():
    graph = dependency_graph(include_tooling=True, include_ui=True)
    entries = {path.relative_to(ROOT).as_posix()
               for directory, pattern in (('tests', 'test_*.js'), ('tests/helpers', '*.cjs'), ('scripts/ui', '*.cjs'))
               for path in (ROOT / directory).glob(pattern) if not path.is_symlink()}
    assert entries <= graph.keys()
    runner = 'scripts/check_responsive_ui.cjs'
    scenarios = {entry for entry in entries if entry.startswith('scripts/ui/')}
    assert scenarios and runner in graph
    for scenario in scenarios:
        assert any(runner in layer for layer in change_impact(graph, {scenario})), scenario
    assert not any(source in scenarios for source, _ in cycle_edges(graph))
    binding_callers = change_impact(graph, {'miniprogram/utils/binding.js'})
    assert 'tests/helpers/miniprogram.cjs' in binding_callers[0]
    assert {
        'tests/test_miniprogram_weather.js', 'tests/test_miniprogram_elders_paging.js',
        'tests/test_miniprogram_token_lifecycle.js',
    } <= set(binding_callers[1])
    assert 'tests/test_heat_adjust.js' in change_impact(graph, {'static/js/heat-adjust.js'})[0]
    assert 'static/js/clipboard.js' in graph['tests/test_clipboard.js']
    assert {'templates/pair_management.html', 'templates/action_checkin.html'} <= graph['tests/test_pair_feedback.js']
    for entry in ('templates/heat_exposure_gis.html', 'templates/heat_risk_workbench.html',
                  'tests/test_heat_risk_workbench_frontend.js', 'tests/test_client_diagnostics.js'):
        assert 'static/js/heat-grid-geometry.js' in graph[entry]
    for entry in ('templates/heat_risk_workbench.html', 'tests/test_heat_risk_workbench_frontend.js',
                  'tests/test_client_diagnostics.js'):
        assert 'static/js/heat-risk-grid.js' in graph[entry]
    assert 'static/js/heat-risk-workbench.js' in graph['tests/test_heat_risk_workbench_frontend.js']
    assert {'static/js/metric-explanations.js', 'static/js/heat-exposure-gis.js',
            'static/js/heat-risk-workbench.js'} <= graph['tests/test_client_diagnostics.js']


def test_node_graph_ignores_dynamic_paths_and_unselected_directories(tmp_path):
    files = {
        'scripts/check_responsive_ui.cjs': """'use strict';
            /* const fake = require('./ui/noise.cjs'); */
            const { check } = require('./ui/view.cjs');
            const linked = require('./ui/linked.cjs');
            const other = require('./node_modules/noise.cjs');
            const escaped = require('../../noise.cjs');
            const variable = './ui/noise.cjs';
            require(variable);
        """,
        'scripts/ui/view.cjs': "throw Error('架构扫描不应执行此文件');",
        'scripts/ui/noise.cjs': '',
        'scripts/node_modules/noise.cjs': '',
        'scripts/node_modules/third_party/tool.py': 'not valid Python!',
        'untracked/external.txt': 'not valid Python!',
        'tests/helpers/support.cjs': '',
        'tests/test_view.js': """const fs = require('node:fs');
            const path = require('node:path');
            const helper = require('./helpers/support.cjs');
            const root = path.resolve(__dirname, '..');
            const page = fs.readFileSync(path.join(root, 'templates', 'page.html'), 'utf8');
            const script = fs.readFileSync(path.join(__dirname, '../static/js/page.js'), 'utf8');
            const linked = fs.readFileSync(path.join(root, 'static/js/linked.js'), 'utf8');
            const dynamic = fs.readFileSync(path.join(root, 'static/js', name), 'utf8');
        """,
        'tests/test_noise.js': """const imitation = "require('./helpers/support.cjs')";
            // require('./helpers/support.cjs');
        """,
        'templates/page.html': '',
        'static/js/page.js': '',
    }
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(source)
    (tmp_path / 'scripts/dependency.py').symlink_to(tmp_path / 'untracked/external.txt')
    (tmp_path / 'scripts/ui/linked.cjs').symlink_to(tmp_path / 'scripts/ui/noise.cjs')
    (tmp_path / 'static/js/linked.js').symlink_to(tmp_path / 'static/js/page.js')
    graph = dependency_graph(tmp_path, include_ui=True, include_tooling=True)
    assert graph['scripts/check_responsive_ui.cjs'] == {'scripts/ui/view.cjs'}
    assert graph['tests/test_view.js'] == {'tests/helpers/support.cjs', 'templates/page.html', 'static/js/page.js'}
    assert graph['tests/test_noise.js'] == set()
    assert {'scripts/ui/linked.cjs', 'scripts/node_modules/noise.cjs', 'scripts.dependency'}.isdisjoint(graph)
    assert 'tests/test_view.js' not in dependency_graph(tmp_path, include_ui=True)
    assert 'tests/test_view.js' not in dependency_graph(tmp_path, include_tooling=True)


def test_miniprogram_require_outside_checkout_is_rejected(tmp_path):
    app = tmp_path / 'miniprogram'
    app.mkdir()
    (app / 'app.json').write_text('{"pages": []}')
    (app / 'app.js').write_text("const external = require('../../outside');")
    with pytest.raises(ValueError, match='miniprogram/app.js'):
        dependency_graph(tmp_path, include_ui=True)
