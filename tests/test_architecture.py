"""约束运行模块的显式依赖，包括函数体内的延迟导入。"""
import pytest

from scripts.architecture_graph import ROOT, RUNTIME, TOOLING, change_impact, cycle_edges, dependency_graph


@pytest.fixture(scope='module')
def graph():
    return dependency_graph()


def test_dependency_reader_resolves_package_and_deferred_imports(tmp_path):
    package = tmp_path / 'services'
    package.mkdir()
    (package / '__init__.py').write_text('')
    (package / 'a.py').write_text('def load():\n    from . import b\n')
    (package / 'b.py').write_text('from services.a import load\nimport json\n')
    graph = dependency_graph(tmp_path)
    assert graph == {'services': set(), 'services.a': {'services.b'}, 'services.b': {'services.a'}}
    assert cycle_edges(graph) == {('services.a', 'services.b'), ('services.b', 'services.a')}


def test_runtime_cycles(graph):
    assert not cycle_edges(graph)


def test_only_factory_outside_routes_imports_blueprints(graph):
    for origin, targets in graph.items():
        if origin == 'core.app' or origin.split('.')[0] == 'blueprints':
            continue
        assert not {t for t in targets if t.split('.')[0] == 'blueprints'}, origin


def test_request_services_do_not_boot_an_application(graph):
    for origin, targets in graph.items():
        if origin.startswith('services.') and not origin.startswith('services.pipelines.'):
            assert not targets.intersection({'core.app', 'app'}), origin


def test_legacy_config_shares_the_application_defaults():
    import config
    from core import config as application
    from core import constants

    assert config.validate_production_config is application.validate_production_config
    assert config.CITY_LOCATION_MAP is constants.CITY_LOCATION_MAP
    assert config.COMMUNITY_COORDS_GCJ is constants.COMMUNITY_COORDS_GCJ


def test_user_package_internals_are_private(graph):
    for origin, targets in graph.items():
        if origin.startswith('services.user.') or origin == 'services.user':
            continue
        assert not any(name.startswith('services.user._') for name in targets), origin


def test_legacy_user_service_exports_the_same_callable_objects():
    from services import user, user_service

    assert user_service.__all__ is user.__all__
    assert all(getattr(user_service, name) is getattr(user, name) for name in user.__all__)


def test_versioned_python_directories_have_an_architectural_role():
    import subprocess

    # CI 与开发工作树检查已纳入版本管理的代码，跳过本机虚拟环境与构建缓存。
    files = subprocess.check_output(['git', 'ls-files', '-z', '--', '*.py'], cwd=ROOT)
    directories = {file.split('/', 1)[0] for file in files.decode().split('\0') if '/' in file}
    assert directories <= set(RUNTIME + TOOLING), directories - set(RUNTIME + TOOLING)


def test_runtime_modules_do_not_import_tools_or_tests():
    for origin, targets in dependency_graph(include_tooling=True).items():
        if origin.split('.')[0] not in TOOLING:
            assert not {target for target in targets if target.split('.')[0] in TOOLING}, origin


def test_ui_graph_connects_real_entry_points_and_resolves_all_files():
    graph = dependency_graph(include_ui=True)
    assert 'templates/analysis_heatmap.html' in graph['blueprints.analysis_exposure']
    assert {'templates/base.html', 'templates/partials/heat_adjust.html',
            'static/js/heat-adjust.js'} <= graph['templates/risk.html']
    assert 'static/js/clipboard.js' in graph['templates/base.html']
    assert 'miniprogram/pages/settings/index.wxml' in graph['miniprogram/app.json']
    assert 'miniprogram/utils/binding.js' in graph['miniprogram/pages/settings/index.js']
    assert 'miniprogram/config.js' in graph['miniprogram/utils/request.js']
    missing = [name for name in graph if '/' in name and not (ROOT / name).is_file()]
    assert not missing, missing


def test_change_impact_groups_callers_at_their_nearest_distance():
    graph = {'a': {'b'}, 'b': {'a'}, 'entry': {'b', 'a'}, 'other': set(), 'test': {'entry'}}
    assert change_impact(graph, {'a'}) == [['b', 'entry'], ['test']]
    assert change_impact(graph, {'a', 'b'}) == [['entry'], ['test']]
    assert change_impact(graph, {'other'}) == []


def test_impact_cli_resolves_python_and_frontend_paths_and_rejects_typos():
    import subprocess
    import sys

    command = [sys.executable, 'scripts/architecture_graph.py', '--impact']
    result = subprocess.run(command + ['blueprints/api/__init__.py', 'templates/partials/heat_adjust.html'],
                            cwd=ROOT, check=True, capture_output=True, text=True)
    assert 'blueprints.api' in result.stdout
    assert 'core.app' in result.stdout
    assert 'templates/risk.html' in result.stdout
    missing = subprocess.run(command + ['services/not_a_real_module.py'], cwd=ROOT, capture_output=True)
    assert missing.returncode == 2
