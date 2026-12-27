"""约束运行模块的显式依赖，包括函数体内的延迟导入。"""
import ast
import sys

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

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


def test_dependency_reader_recognizes_only_explicit_runpy_targets(tmp_path):
    for name in ('target', 'other'):
        (tmp_path / f'{name}.py').touch()
    (tmp_path / 'entry.py').write_text(
        "import runpy\n"
        "import runpy\n"
        "def run(other, name):\n"
        "    runpy.run_module('target', run_name='__main__')\n"
        "    runpy.run_module(name)\n"
        "    runpy.run_module('outside_the_repo')\n"
        "    other.run_module('other')\n"
        "    runpy.run_path('other')\n"
    )
    (tmp_path / 'shadowed.py').write_text(
        "import runpy\n"
        "def run(runpy):\n"
        "    runpy.run_module('other')\n"
    )
    graph = dependency_graph(tmp_path)
    assert graph['entry'] == {'target'}
    assert not graph['shadowed']


def test_runtime_cycles(graph):
    assert not cycle_edges(graph)


def test_only_factory_outside_routes_imports_blueprints(graph):
    for origin, targets in graph.items():
        if origin == 'core.app' or origin.split('.')[0] == 'blueprints':
            continue
        assert not {t for t in targets if t.split('.')[0] == 'blueprints'}, origin


def test_upward_imports_match_reviewed_edges(graph):
    # 工厂装配服务，游客身份由体验服务恢复。
    # 两个工具入口分别共享审计落库和调用方事务，既有调用方依赖其导入路径。
    reviewed = {
        ('core.app', 'services'),
        ('core.guest', 'services.guest_experience'),
        ('utils.audit_log', 'core.audit'),
        ('utils.database', 'core.extensions'),
    }
    actual = {
        (source, target)
        for source, targets in graph.items()
        for target in targets
        if (source.partition('.')[0], target.partition('.')[0]) in {('core', 'services'), ('utils', 'core')}
    }
    assert not actual - reviewed, f'新增跨层依赖：{sorted(actual - reviewed)}'
    assert not reviewed - actual, f'可删除的历史例外：{sorted(reviewed - actual)}'


def test_only_weather_store_uses_minute_and_forecast_tables():
    # app.py 保留旧的模型导出。运行包中的读写必须共用键、有效期和事务边界。
    for directory in RUNTIME:
        for path in (ROOT / directory).rglob('*.py'):
            if path.relative_to(ROOT).as_posix() in {'core/db_models.py', 'core/weather_cache.py'}:
                continue
            tree = ast.parse(path.read_bytes())
            references = {node.name for node in ast.walk(tree) if isinstance(node, ast.alias)}
            references.update(node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute))
            assert not references.intersection({'WeatherCache', 'ForecastCache'}), path


def _is_pipeline(module):
    return module == 'services.pipelines' or module.startswith('services.pipelines.')


def test_request_services_do_not_boot_an_application(graph):
    for origin, targets in graph.items():
        if origin.startswith('services.') and not _is_pipeline(origin):
            assert not targets.intersection({'core.app', 'app'}), origin


def test_legacy_config_shares_the_application_defaults():
    import config
    from core import config as application
    from core import constants

    assert config.validate_production_config is application.validate_production_config
    assert config.CITY_LOCATION_MAP is constants.CITY_LOCATION_MAP
    assert config.COMMUNITY_COORDS_GCJ is constants.COMMUNITY_COORDS_GCJ


def _user_package_violations(graph):
    # 包入口组装各页面。页面之间只共享包内助手或下层服务，外部只调用包的公开接口。
    violations = set()
    for origin, targets in graph.items():
        if origin == 'services.user':
            continue
        for target in targets:
            if not target.startswith('services.user.'):
                continue
            if origin.startswith('services.user.') and target.startswith('services.user._'):
                continue
            violations.add((origin, target))
    return violations


def test_user_package_internals_are_private(graph):
    assert not _user_package_violations(graph)


def test_user_package_rejects_bypasses_and_sibling_page_imports(tmp_path):
    package = tmp_path / 'services' / 'user'
    package.mkdir(parents=True)
    (package.parent / '__init__.py').touch()
    (package / '__init__.py').write_text('from .assessment_service import health_assessment')
    (package / '_common.py').touch()
    (package / 'assessment_service.py').touch()
    (package / 'profile_service.py').write_text('from . import _common, assessment_service')
    (tmp_path / 'app.py').write_text(
        'from services.user import health_assessment, profile_service\n'
        'def delayed():\n    import services.user._common\n'
    )
    assert _user_package_violations(dependency_graph(tmp_path)) == {
        ('app', 'services.user._common'),
        ('app', 'services.user.profile_service'),
        ('services.user.profile_service', 'services.user.assessment_service'),
    }


def test_legacy_user_service_exports_the_same_callable_objects():
    from services import user, user_service

    assert user_service.__all__ is user.__all__
    assert all(getattr(user_service, name) is getattr(user, name) for name in user.__all__)


@pytest.mark.source_checkout
def test_versioned_python_directories_have_an_architectural_role():
    import subprocess

    # CI 与开发工作树检查已纳入版本管理的代码，跳过本机虚拟环境与构建缓存。
    files = subprocess.check_output(['git', 'ls-files', '-z', '--', '*.py'], cwd=ROOT)
    directories = {file.split('/', 1)[0] for file in files.decode().split('\0') if '/' in file}
    assert directories <= set(RUNTIME + TOOLING), directories - set(RUNTIME + TOOLING)


def _offline_dependency_violations(graph):
    violations = set()
    for origin, targets in graph.items():
        if origin.partition('.')[0] in TOOLING:
            continue
        online = not _is_pipeline(origin)
        for target in targets:
            if target.partition('.')[0] in TOOLING or (online and _is_pipeline(target)):
                violations.add((origin, target))
    return violations


@pytest.fixture(scope='module')
def tooling_graph():
    return dependency_graph(include_tooling=True)


def test_runtime_modules_do_not_import_tools_or_offline_jobs(tooling_graph):
    assert not _offline_dependency_violations(tooling_graph)


def _cross_test_imports(graph, root=ROOT):
    test_modules = {
        '.'.join(path.relative_to(root).with_suffix('').parts)
        for pattern in ('test_*.py', '*_test.py')
        for path in (root / 'tests').rglob(pattern)
    }
    return {
        (source, target) for source, targets in graph.items() if source.startswith('tests.')
        for target in targets & test_modules if source != target
    }


def test_shared_helpers_do_not_depend_on_collected_test_modules(tooling_graph):
    # 共享夹具和工具独立于具体用例，避免收集顺序影响测试。
    assert not _cross_test_imports(tooling_graph)


def test_cross_test_imports_include_pytest_sibling_modules(tmp_path):
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_a.py').write_text('import b_test\nfrom helper import helper\n')
    (tests / 'test_support').mkdir()
    (tests / 'test_support' / '__init__.py').write_text('value = 1')
    (tests / 'b_test.py').write_text('from tests.test_a import f\nfrom tests.test_support import value\n')
    (tests / 'helper.py').write_text('def helper():\n    from test_a import f\n')
    graph = dependency_graph(tmp_path, include_tooling=True)
    assert graph['tests.test_a'] == {'tests.b_test', 'tests.helper'}
    assert _cross_test_imports(graph, tmp_path) == {
        ('tests.test_a', 'tests.b_test'), ('tests.b_test', 'tests.test_a'),
        ('tests.helper', 'tests.test_a'),
    }


@pytest.mark.parametrize('statement', ['from helpers import formatter as fmt', 'import helpers.formatter as fmt'])
def test_pytest_resolves_sibling_namespace_modules_only_in_test_directories(tmp_path, statement):
    for directory in (tmp_path / 'tests', tmp_path / 'services' / 'pipelines'):
        (directory / 'helpers').mkdir(parents=True)
        (directory / 'helpers' / 'formatter.py').touch()
        (directory / 'test_entry.py').write_text(statement)
    (tmp_path / 'services' / '__init__.py').touch()
    graph = dependency_graph(tmp_path, include_tooling=True)
    assert graph['tests.test_entry'] == {'tests.helpers.formatter'}
    assert graph['services.pipelines.test_entry'] == set()


def test_only_offline_callers_can_import_pipeline_jobs(tmp_path):
    package = 'services.pipelines'
    training = 'services.pipelines.train_binary_model'
    script = 'scripts.backtest_forecast'
    online = ('services.ml_prediction_service', 'blueprints.api.prediction', 'core.weather', 'utils.parsers', 'app')
    online_imports = 'from services import pipelines\nfrom services.pipelines import train_binary_model'
    sources = dict.fromkeys(online, online_imports)
    sources.update({
        package + '.__init__': 'from . import train_binary_model',
        training: 'import services.pipelines\nfrom scripts import backtest_forecast',
        script: 'import services.pipelines.train_binary_model',
    })
    for name, source in sources.items():
        path = tmp_path.joinpath(*name.split('.')).with_suffix('.py')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    graph = dependency_graph(tmp_path, include_tooling=True)
    invalid = {(origin, target) for origin in online for target in (package, training)}
    assert _offline_dependency_violations(graph) == invalid | {(training, script)}


def test_offline_guard_recognizes_namespace_packages_without_initializers(tmp_path):
    sources = {
        'services/__init__.py': '',
        'services/pipelines/job.py': '',
        'services/online.py': 'from services import pipelines as jobs\nfrom services import weather\n',
        'services/other.py': 'import services.pipelines as jobs\nimport scripts\nfrom scripts import gis as maps\n',
        'services/weather.py': 'import external_provider.weather\nimport services.missing\n',
        'scripts/gis/maintenance.py': 'from services.pipelines import job\n',
    }
    for name, source in sources.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    graph = dependency_graph(tmp_path, include_tooling=True)

    assert graph['services.online'] == {'services.pipelines', 'services.weather'}
    assert graph['services.other'] == {'services.pipelines', 'scripts', 'scripts.gis'}
    assert graph['services.weather'] == set()
    assert not {'external_provider', 'external_provider.weather', 'services.missing'} & graph.keys()
    assert graph['scripts.gis.maintenance'] == {'services.pipelines.job'}
    assert 'scripts' not in dependency_graph(tmp_path)
    assert _offline_dependency_violations(graph) == {
        ('services.online', 'services.pipelines'), ('services.other', 'services.pipelines'),
        ('services.other', 'scripts'), ('services.other', 'scripts.gis'),
    }
    # 导入命名空间本身不会执行其下的作业。
    assert graph['services.pipelines'] == set()
    assert change_impact(graph, {'services.pipelines'}) == [['services.online', 'services.other']]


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
    result = subprocess.run(command + [
        'blueprints/api/__init__.py', 'templates/partials/heat_adjust.html', 'services/pipelines', 'services.pipelines',
    ], cwd=ROOT, check=True, capture_output=True, text=True)
    assert 'services.pipelines' in result.stdout.splitlines()[0]
    assert 'blueprints.api' in result.stdout
    assert 'core.app' in result.stdout
    assert 'templates/risk.html' in result.stdout
    for missing in ('services/not_a_real_module.py', 'services/pipelines/__init__.py'):
        assert subprocess.run(command + [missing], cwd=ROOT, capture_output=True).returncode == 2


def test_shell_wrappers_and_entrypoint_tests_reach_the_executed_modules():
    graph = dependency_graph(include_tooling=True, include_ui=True)
    assert graph['scripts/weather_sync.sh'] == {'services.pipelines.sync_weather_data'}
    assert graph['scripts/weather_cache_sync.sh'] == {'services.pipelines.sync_weather_cache'}
    assert graph['scripts/dispatch_alerts.sh'] == {'services.pipelines.dispatch_alerts'}
    assert graph['scripts/community_risk_precompute.sh'] == {'services.pipelines.precompute_community_risk'}
    assert 'services.pipelines.import_data' in graph['tests.test_import_weather_preservation']
    assert 'app' in graph['tests.test_app_entrypoint']


# 纯计算只依赖数值库和明确列出的同层计算。不能放行整个标准库中的数据库、网络和进程模块。
CALCULATION_DEPENDENCIES = {
    'utils.statistics': set(),
    'core.community_levels': set(),
    'core.health_assessment': set(),
    'core.weather_values': set(),
    'services.alert_accuracy': {'services.alert_evaluation', 'services.analysis_statistics'},
    'services.alert_evaluation': {'services.analysis_statistics'},
    'services.analysis_statistics': {'utils.statistics'},
    'services.community_history': set(),
    'services.daily_weather_forecast': {'core.weather_values'},
    'services.community_ranking': {'core.community_levels', 'services.community_history'},
    'services.community_risk_inputs': set(),
    'services.dlnm_priors': set(),
    'services.exposure_analysis': {'services.analysis_statistics'},
    'services.forecast_summary': set(),
    'services.ml_personal_risk': set(),
    'services.personal_risk_levels': set(),
    'services.precipitation_nowcast': {'core.weather_values'},
    'services.weather_alerts': set(),
}


# 仅检查源码里的显式依赖和直接调用，不推断反射或运行时对象类型。
NUMERIC_IMPORTS = {
    '__future__': {'annotations'},
    'bisect': {'bisect_right'},
    'collections.abc': {'Sequence'},
    'dataclasses': {'dataclass'},
    'datetime': {'date', 'datetime', 'time', 'timedelta'},
    'typing': {'Literal', 'NamedTuple', 'TypedDict'},
    'statistics': {'mean', 'pstdev'},
    'utils.parsers': {'parse_finite_number'},
    'numpy': {'array', 'clip', 'count_nonzero', 'dot', 'isfinite', 'mean', 'median', 'std'},
}


def _calculation_violations(source, dependencies):
    tree = ast.parse(source)
    allowed = set(NUMERIC_IMPORTS) | {'math'} | dependencies
    imports = {item.asname or item.name: item.name for node in ast.walk(tree)
               if isinstance(node, ast.Import) for item in node.names}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            # 项目工具只放行具名纯函数，整包导入会把其他解析器带过边界。
            if all(item.name in allowed and item.name != 'utils.parsers' for item in node.names):
                continue
        elif isinstance(node, ast.ImportFrom):
            members = NUMERIC_IMPORTS.get(node.module)
            if not node.level and node.module in allowed and (
                members is None or all(item.name in members for item in node.names)
            ):
                continue
        elif isinstance(node, ast.Attribute):
            module = imports.get(node.value.id) if isinstance(node.value, ast.Name) else None
            if node.attr != 'tofile' and (module not in NUMERIC_IMPORTS or node.attr in NUMERIC_IMPORTS[module]):
                continue
        elif not isinstance(node, ast.Name) or node.id not in {'open', '__import__', 'input'}:
            continue
        yield node.lineno, ast.unparse(node)


def test_calculation_modules_are_type_checked():
    config = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    checked = set(config['tool']['mypy']['files'])
    required = {name.replace('.', '/') + '.py' for name in CALCULATION_DEPENDENCIES}
    assert required <= checked


@pytest.mark.parametrize('module', CALCULATION_DEPENDENCIES)
def test_numeric_and_weather_rules_do_not_import_runtime_infrastructure(module):
    path = ROOT.joinpath(*module.split('.')).with_suffix('.py')
    assert not list(_calculation_violations(path.read_bytes(), CALCULATION_DEPENDENCIES[module]))


@pytest.mark.parametrize('source', [
    'def query():\n    import sqlite3',
    'from . import weather_service',
    'from services.community_history import percentile_ranks',
    'from dataclasses import sys',
    'from statistics import sys',
    'from numpy import genfromtxt as load',
    'from utils.parsers import parse_float',
    'import utils.parsers\nutils.parsers.parse_float(1)',
    'import utils.parsers as inputs\ninputs.parse_float(1)',
    'import numpy as n\nn.savez("data")',
    'open("data")',
    '__import__("flask")',
    'import numpy as n\nn.load("data")',
])
def test_calculations_reject_io_and_undeclared_dependencies(source):
    assert list(_calculation_violations(source, set()))


def test_calculations_accept_numeric_imports_and_aliases():
    source = 'import numpy as n\nfrom numpy import mean as average\naverage(n.array([1, 2]))'
    assert not list(_calculation_violations(source, set()))
