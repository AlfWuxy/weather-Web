"""约束运行模块的显式依赖，包括函数体内的延迟导入。"""
import pytest

from scripts.architecture_graph import cycle_edges, dependency_graph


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
