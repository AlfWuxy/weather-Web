"""离线架构地图与命令行共用同一份依赖和影响范围。"""
import json
import subprocess
import sys
from pathlib import Path

from scripts import architecture_graph
from scripts.architecture_graph import ROOT, change_impact, dependency_graph, render_html


def _read_map(html):
    prefix = '<script id="graph-data" type="application/json">'
    assert html.count(prefix) == 1
    return json.loads(html.split(prefix, 1)[1].split('</script>', 1)[0])


def test_html_keeps_names_as_data_and_uses_the_same_cycle_safe_layers():
    label = 'static/角落</script><script>invalid()</script>.js'
    graph = {'view': {label, 'tests.test_graph'}, label: {'view'}, 'tests.test_graph': {label}}
    html = render_html(graph)
    assert label not in html
    data = _read_map(html)
    assert set(data) == set(graph)
    for key, node in data.items():
        assert node['dependencies'] == sorted(graph[key])
        assert node['callers'] == change_impact(graph, {key})


def test_export_connects_production_pages_and_checks_without_git_or_a_server(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / 'scripts/architecture_graph.py'), '--html'],
        cwd=tmp_path, capture_output=True, check=True, encoding='utf-8',
    )
    graph = dependency_graph(include_tooling=True, include_ui=True)
    data = _read_map(result.stdout)
    assert list(data) == sorted(graph)
    for name, path in (
        ('services.care_activity', 'services/care_activity.py'),
        ('blueprints.api', 'blueprints/api/__init__.py'),
        ('services.pipelines', 'services/pipelines'),
        ('templates/community_risk.html', 'templates/community_risk.html'),
        ('tests/test_heat_adjust.js', 'tests/test_heat_adjust.js'),
    ):
        assert data[name]['path'] == path
        assert not Path(path).is_absolute()
        assert data[name]['callers'] == change_impact(graph, {name})
    assert 'tests/test_heat_adjust.js' in data['static/js/heat-adjust.js']['callers'][0]
    assert str(ROOT) not in result.stdout


def test_identically_named_namespace_directory_does_not_hide_python_source(tmp_path, monkeypatch):
    # project/job.py 比同名但没有 __init__ 的目录优先。
    (tmp_path / 'project/job').mkdir(parents=True)
    (tmp_path / 'project/job.py').touch()
    monkeypatch.setattr(architecture_graph, 'ROOT', tmp_path)
    node = _read_map(render_html({'project.job': set()}))['project.job']
    assert node['path'] == 'project/job.py'

    (tmp_path / 'project/job/__init__.py').symlink_to(tmp_path / 'project/job.py')
    graph = {'project.job': set()}
    assert _read_map(render_html(graph))['project.job']['path'] == 'project/job.py'
    assert architecture_graph._graph_node('project/job/__init__.py', graph) is None
    assert architecture_graph._graph_node('project/job.py', graph) == 'project.job'
