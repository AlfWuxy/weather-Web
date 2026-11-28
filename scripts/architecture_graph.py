"""从源文件读取项目内的显式 Python 导入，供架构测试和 DOT 导出共用。"""
import argparse
import ast
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ('blueprints', 'core', 'services', 'utils')
TOOLING = ('scripts', 'migrations', 'tests')


def dependency_graph(root=ROOT, *, include_tooling=False):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--all', action='store_true', help='包含脚本、迁移和测试')
    parser.add_argument('--dot', action='store_true', help='输出完整 Graphviz DOT 图')
    args = parser.parse_args()
    graph = dependency_graph(include_tooling=args.all)
    if args.dot:
        print('digraph imports {')
        for origin in sorted(graph):
            print(f'  "{origin}";')
            for target in sorted(graph[origin]):
                print(f'  "{origin}" -> "{target}";')
        print('}')
    else:
        print(f'{len(graph)} 个模块，{sum(map(len, graph.values()))} 条导入边')
        for origin, target in sorted(cycle_edges(graph)):
            print(f'循环依赖  {origin} -> {target}')


if __name__ == '__main__':
    main()
