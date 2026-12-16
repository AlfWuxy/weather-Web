"""生成模块导入和前端文件依赖图，供架构测试和 DOT 导出共用。"""
import argparse
import ast
import json
import re
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ('blueprints', 'core', 'services', 'utils')
TOOLING = ('scripts', 'migrations', 'tests')


def _ui_file_dependencies(root):
    from jinja2 import Environment, meta, nodes

    graph = {}
    environment = Environment()
    for path in sorted((root / 'templates').rglob('*.html')):
        tree = environment.parse(path.read_text(encoding='utf-8'))
        dependencies = {f'templates/{name}' for name in meta.find_referenced_templates(tree) if name}
        for call in tree.find_all(nodes.Call):
            if not isinstance(call.node, nodes.Name) or call.node.name != 'url_for' or not call.args:
                continue
            endpoint = call.args[0]
            if isinstance(endpoint, nodes.Const) and endpoint.value == 'static':
                dependencies.update(
                    f'static/{arg.value.value}' for arg in call.kwargs
                    if arg.key == 'filename' and isinstance(arg.value, nodes.Const)
                )
        graph[path.relative_to(root).as_posix()] = dependencies

    for path in (root / 'static').rglob('*'):
        if path.is_file():
            graph.setdefault(path.relative_to(root).as_posix(), set())

    app_root = root / 'miniprogram'
    manifest = app_root / 'app.json'
    if manifest.is_file():
        entry = graph['miniprogram/app.json'] = {'miniprogram/app.js'}
        if (app_root / 'app.wxss').is_file():
            entry.add('miniprogram/app.wxss')
        for page in json.loads(manifest.read_text(encoding='utf-8'))['pages']:
            for extension in ('.js', '.wxml', '.json', '.wxss'):
                item = f'miniprogram/{page}{extension}'
                if extension in ('.js', '.wxml') or (root / item).is_file():
                    entry.add(item)
        # 当前小程序使用 CommonJS 字面量引用，无构建器或别名映射。
        require = re.compile(r"""^\s*(?:(?:const|let|var)\s+[^\n=]+?\s*=\s*)?require\(\s*['"](\.[^'"]+)['"]\s*\)""", re.M)
        for path in app_root.rglob('*.js'):
            dependencies = set()
            for specifier in require.findall(path.read_text(encoding='utf-8')):
                target = (path.parent / specifier).resolve()
                if not target.suffix:
                    target = target.with_suffix('.js')
                dependencies.add(target.relative_to(root).as_posix())
            graph[path.relative_to(root).as_posix()] = dependencies
    return graph


def dependency_graph(root=ROOT, *, include_tooling=False, include_ui=False):
    files = list(root.glob('*.py'))
    for directory in RUNTIME + (TOOLING if include_tooling else ()):
        files.extend((root / directory).rglob('*.py'))
    modules = {}
    for path in files:
        name = '.'.join(path.relative_to(root).with_suffix('').parts)
        modules[name.removesuffix('.__init__')] = path

    graph = {name: set() for name in modules}
    for name, path in modules.items():
        package = name if path.name == '__init__.py' else name.rpartition('.')[0]
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                graph[name].update(alias.name for alias in node.names if alias.name in modules)
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name('.' * node.level + (node.module or ''), package)
                for alias in node.names:
                    child = f'{base}.{alias.name}'
                    if child in modules:
                        graph[name].add(child)
                    elif base in modules:
                        graph[name].add(base)
            elif include_ui and isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == 'render_template' and node.args and isinstance(node.args[0], ast.Constant):
                    graph[name].add(f'templates/{node.args[0].value}')
    if include_tooling and include_ui:
        # 包装脚本以 exec 替换当前进程。仅追踪明确写出的仓内 Python 模块。
        command = re.compile(r"""^\s*exec\s+(?:"[^"\n]+"|'[^'\n]+'|[^\s]+)\s+-m\s+([\w.]+)(?=\s|$)""", re.M)
        for path in (root / 'scripts').glob('*.sh'):
            targets = command.findall(path.read_text(encoding='utf-8'))
            graph[path.relative_to(root).as_posix()] = set(targets).intersection(modules)
    if include_ui:
        graph.update(_ui_file_dependencies(root))
        for target in set().union(*graph.values()):
            graph.setdefault(target, set())
    return graph


def cycle_edges(graph):
    """一条导入边属于环，当且仅当目标可经其他边回到起点。"""
    result = set()
    for origin, dependencies in graph.items():
        reached = set()
        pending = list(dependencies)
        while pending:
            node = pending.pop()
            if node in reached:
                continue
            reached.add(node)
            if origin in graph[node]:
                result.add((node, origin))
            pending.extend(graph[node] - reached)
    return result


def change_impact(graph, changed):
    """追踪所有显式反向依赖，按最短距离分层，多个起点和循环只计一次。"""
    reverse = {name: set() for name in graph}
    for caller, dependencies in graph.items():
        for dependency in dependencies:
            reverse[dependency].add(caller)
    reached = set(changed)
    level = reached
    layers = []
    while level:
        callers = {caller for item in level for caller in reverse[item]} - reached
        if callers:
            layers.append(sorted(callers))
        reached.update(callers)
        level = callers
    return layers


def _graph_node(value, graph):
    path = Path(value)
    if path.is_absolute():
        try:
            path = path.relative_to(ROOT)
        except ValueError:
            return None
    name = path.as_posix()
    if path.suffix == '.py':
        name = '.'.join(path.with_suffix('').parts).removesuffix('.__init__')
    return name if name in graph else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--all', action='store_true', help='包含脚本、迁移和测试')
    parser.add_argument('--ui', action='store_true', help='加入视图、Jinja、静态资源与小程序引用')
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--impact', nargs='+', metavar='文件或模块', help='按距离查询可解析的 Python、页面、静态引用和 Shell 模块入口')
    output.add_argument('--dot', action='store_true', help='输出完整 Graphviz DOT 图')
    args = parser.parse_args()
    graph = dependency_graph(include_tooling=args.all or bool(args.impact), include_ui=args.ui or bool(args.impact))
    if args.impact:
        nodes = set()
        for value in args.impact:
            name = _graph_node(value, graph)
            if name is None:
                parser.error(f'依赖图中没有该文件或模块：{value}')
            nodes.add(name)
        print('改动   ' + '、'.join(sorted(nodes)))
        layers = change_impact(graph, nodes)
        if not layers:
            print('图中无显式调用方')
        for distance, callers in enumerate(layers, 1):
            print(f'上游 {distance} 层  ' + '、'.join(callers))
    elif args.dot:
        print('digraph imports {')
        for origin in sorted(graph):
            print(f'  "{origin}";')
            for target in sorted(graph[origin]):
                print(f'  "{origin}" -> "{target}";')
        print('}')
    else:
        label = '个节点' if args.ui else '个模块'
        edges = '条依赖边' if args.ui else '条导入边'
        print(f'{len(graph)} {label}，{sum(map(len, graph.values()))} {edges}')
        for origin, target in sorted(cycle_edges(graph)):
            print(f'循环依赖  {origin} -> {target}')


if __name__ == '__main__':
    main()
