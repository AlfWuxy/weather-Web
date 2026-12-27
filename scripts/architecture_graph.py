"""生成模块、页面和运维入口的依赖图，供架构测试和 DOT 导出共用。"""
import argparse
import ast
import json
import os
import re
import shlex
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ('blueprints', 'core', 'services', 'utils')
TOOLING = ('scripts', 'migrations', 'tests')


# 当前本地入口使用直接命令、文件存在性检查或 printf 管道；远程命令参数不作本地调用。
_SHELL_CALL = re.compile(r'''
    (?: \[ \s+ ! \s+ -e \s+ (?:"\$\w+"|[.\w-]+) \s+ \] \s+ \|\| \s+
      | printf \s+ '%s' \s+ "\$\w+" \s+ \| \s+ )?
    (?: exec \s+ (?:"\$VENV_PY"|\$VENV_PY|(?P<quote>['"]?)python(?:3(?:\.\d+)?)?(?P=quote))
        \s+ -m \s+ (?P<module>[\w.]+)
      | source \s+ "\$SCRIPT_DIR/(?P<library>[\w-]+\.sh)"
      | python3 \s+ (?:-B \s+)? (?:"\$SCRIPT_DIR/(?P<sibling>[\w-]+\.py)"|(?P<relative>scripts/[\w-]+\.py)) )
    (?=\s|$)
''', re.VERBOSE)
_HEREDOC = re.compile(r"""(?<!\S)(<<-?)[ \t]*(['"]?)([A-Za-z_]\w*)\2[ \t]*(?:#[^\n]*)?$""")


def _shell_commands(source):
    """按完整引号、续行和仓内使用的 heredoc 边界读取命令，不解释或执行脚本。"""
    pending = ''
    delimiter = None
    strip_tabs = False
    for line in source.splitlines(keepends=True):
        if delimiter:
            marker = line.rstrip('\r\n')
            if (marker.lstrip('\t') if strip_tabs else marker) == delimiter:
                delimiter = None
            continue
        pending += line
        try:
            words = shlex.split(pending.rstrip('\r\n'), comments=True)
        except ValueError:
            continue  # 跨行引号与末尾续行符的下一行仍属于本条命令。
        heredoc = _HEREDOC.search(line)
        if words and heredoc:
            operator, _, label = heredoc.groups()
            if words[-1] == operator + label or words[-2:] == [operator, label]:
                delimiter, strip_tabs = label, operator == '<<-'
        yield pending.lstrip(' \t')
        pending = ''


def _shell_dependencies(root, modules):
    sources = {}
    for directory, pattern in (('scripts', '*.sh'), ('.githooks', '*')):
        folder = root / directory
        if folder.is_symlink():
            continue
        for path in folder.glob(pattern):
            if path.is_symlink() or not path.is_file():
                continue
            with path.open('rb') as stream:
                if directory == '.githooks':
                    header = stream.readline(100).rstrip(b'\r\n')
                    if header not in (b'#!/bin/sh', b'#!/bin/bash', b'#!/usr/bin/env bash'):
                        continue
                sources[path.relative_to(root)] = stream.read().decode('utf-8')

    # 命令中的文件名只与已发现的仓内文件匹配，不按脚本参数访问文件系统。
    known = {
        path.relative_to(root): name for name, path in modules.items()
        if path.parent == root / 'scripts' and not path.is_symlink()
    }
    known.update({path: path.as_posix() for path in sources})
    graph = {}
    for path, source in sources.items():
        targets = graph[path.as_posix()] = set()
        for command in _shell_commands(source):
            call = _SHELL_CALL.match(command)
            if not call:
                continue
            if call['module']:
                if call['module'] in modules:
                    targets.add(call['module'])
                continue
            target = Path(call['relative']) if call['relative'] else path.parent / (call['library'] or call['sibling'])
            if target in known:
                targets.add(known[target])
    return graph


# 只识别 CommonJS 字面量，不解释构建器或动态路径。
_JS_REQUIRE = r"""(?:(?:const|let|var)\s+(?P<binding>[\w$]+|\{[\w$,\s:]*\})\s*=\s*)?
    require\(\s*(?P<quote>['"])(?P<specifier>[^'"\\\r\n]+)(?P=quote)\s*\)"""
_MINIPROGRAM_REQUIRE = re.compile(r'^[ \t]*' + _JS_REQUIRE, re.M | re.X)
_JS_PART = r"""(?:'[\w./-]+'|"[\w./-]+")"""
# 先消费完整注释和空白，再解析声明；后者失败时不回溯到注释内部。
_NODE_PREFIX = re.compile(r"""(?:\s+|//[^\n]*|/\*[\s\S]*?\*/|(?:'use strict'|"use strict")\s*;)*""")
_NODE_HEADER = re.compile(rf"""
    (?: {_JS_REQUIRE}
      | (?P<root>const\s+root\s*=\s*path\.(?:join|resolve)\(\s*__dirname\s*,\s*(?:'\.\.'|"\.\.")\s*\))
      | const\s+[\w$]+\s*=\s*(?P<json>JSON\.parse\(\s*)?(?P<reader>fs\.readFileSync|readFileSync)
        \(\s*path\.join\(\s*(?P<base>__dirname|root)(?P<parts>(?:\s*,\s*{_JS_PART})+)\s*\)
        \s*,\s*(?:'utf8'|"utf8")\s*\)(?(json)\s*\))
    )[ \t]*(?:;|(?=\r?\n|\Z))
""", re.X)


def _js_file(base, parts, *, require=False):
    if any(Path(part).is_absolute() for part in parts):
        return None
    target = Path(os.path.normpath(base.joinpath(*parts)))
    if not target.parts or target.parts[0] == '..' or 'node_modules' in target.parts:
        return None
    if require and not target.suffix:
        target = target.with_suffix('.js')
    return target.as_posix()


def _node_dependencies(root, ui_files):
    sources = {}
    for directory, pattern in (('tests', 'test_*.js'), ('tests/helpers', '*.cjs'),
                               ('scripts', 'check_responsive_ui.cjs'), ('scripts/ui', '*.cjs')):
        folder = root / directory
        if folder.parent.is_symlink() or folder.is_symlink():
            continue
        for path in folder.glob(pattern):
            if not path.is_symlink() and path.is_file():
                sources[path.relative_to(root).as_posix()] = path
    known = set(sources) | set(ui_files)
    graph = {}
    for name, path in sources.items():
        base = Path(name).parent
        bases = {'__dirname': base}
        readers = set()
        has_path = False
        targets = graph[name] = set()
        source = path.read_text(encoding='utf-8')
        offset = 0
        # 仅收录连续的文件头声明，遇到其他 JS 语法即停止，不进入函数、示例字符串或注释。
        while match := _NODE_HEADER.match(source, _NODE_PREFIX.match(source, offset).end()):
            offset = match.end()
            target = None
            if specifier := match['specifier']:
                binding = (match['binding'] or '').strip()
                if specifier in ('path', 'node:path') and binding == 'path':
                    has_path = True
                elif specifier in ('fs', 'node:fs') and binding == 'fs':
                    readers.add('fs.readFileSync')
                elif specifier in ('fs', 'node:fs') and re.fullmatch(r'\{\s*readFileSync\s*\}', binding):
                    readers.add('readFileSync')
                elif specifier.startswith(('./', '../')):
                    target = _js_file(base, [specifier], require=True)
            elif match['root'] and has_path:
                bases['root'] = base.parent
            elif has_path and match['reader'] in readers and match['base'] in bases:
                parts = [part[1:-1] for part in re.findall(_JS_PART, match['parts'])]
                target = _js_file(bases[match['base']], parts)
            if target in known and (root / target).resolve() == (root / target).absolute():
                targets.add(target)
    return graph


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
    if not app_root.is_symlink() and not manifest.is_symlink() and manifest.is_file():
        entry = graph['miniprogram/app.json'] = {'miniprogram/app.js'}
        if (app_root / 'app.wxss').is_file():
            entry.add('miniprogram/app.wxss')
        for page in json.loads(manifest.read_text(encoding='utf-8'))['pages']:
            for extension in ('.js', '.wxml', '.json', '.wxss'):
                item = f'miniprogram/{page}{extension}'
                if extension in ('.js', '.wxml') or (root / item).is_file():
                    entry.add(item)
        for path in app_root.rglob('*.js'):
            if path.is_symlink() or 'node_modules' in path.relative_to(app_root).parts:
                continue
            relative = path.relative_to(root)
            dependencies = set()
            for match in _MINIPROGRAM_REQUIRE.finditer(path.read_text(encoding='utf-8')):
                specifier = match['specifier']
                if specifier.startswith(('./', '../')):
                    target = _js_file(relative.parent, [specifier], require=True)
                    if not target or (root / target).resolve() != (root / target).absolute():
                        raise ValueError(f'小程序包含仓外路径或不支持的本地引用：{relative.as_posix()}')
                    dependencies.add(target)
            graph[relative.as_posix()] = dependencies
    return graph


def _literal_runpy_targets(tree, modules):
    """只认模块级 import runpy 及仓内普通模块名；遇到同名绑定则跳过该文件。"""
    direct_imports = {
        item for statement in tree.body if isinstance(statement, ast.Import)
        for item in statement.names if item.name == 'runpy' and item.asname is None
    }
    if not direct_imports or 'runpy' in modules:
        return set()

    targets = set()
    for node in ast.walk(tree):
        if node in direct_imports:
            continue
        if isinstance(node, ast.alias):
            if (node.asname or node.name.partition('.')[0]) in {'runpy', '*'}:
                return set()
        elif getattr(node, 'name', None) == 'runpy' or getattr(node, 'rest', None) == 'runpy':
            return set()  # 定义、异常处理或模式匹配中的同名绑定。
        match node:
            case ast.arg(arg='runpy') | ast.Name(id='runpy', ctx=ast.Store() | ast.Del()):
                return set()
            case ast.Attribute(value=ast.Name(id='runpy'), attr='run_module', ctx=ast.Store() | ast.Del()):
                return set()
            case ast.Call(func=ast.Attribute(value=ast.Name(id='runpy'), attr='run_module'),
                          args=[ast.Constant(value=str(module)), *_]):
                if module in modules and modules[module].name != '__init__.py':
                    targets.add(module)
    return targets


def dependency_graph(root=ROOT, *, include_tooling=False, include_ui=False):
    files = list(root.glob('*.py'))
    for directory in RUNTIME + (TOOLING if include_tooling else ()):
        base = root / directory
        if base.is_symlink():
            continue
        # 安装前端工具不会把第三方 Python 文件带入图；os.walk 默认不跟随子目录链接。
        for folder, directories, names in os.walk(base):
            if 'node_modules' in directories:
                directories.remove('node_modules')
            files.extend(Path(folder) / name for name in names if name.endswith('.py'))
    files = [path for path in files if not path.is_symlink() and path.is_file()]
    modules = {}
    for path in files:
        name = '.'.join(path.relative_to(root).with_suffix('').parts)
        modules[name.removesuffix('.__init__')] = path

    graph = {name: set() for name in modules}
    # 无 __init__.py 的源码目录也是可导入的包，仅在代码显式导入时产生边。
    for path in files:
        for directory in path.relative_to(root).parents:
            if directory.parts:
                graph.setdefault('.'.join(directory.parts), set())

    for name, path in modules.items():
        package = name if path.name == '__init__.py' else name.rpartition('.')[0]
        # 默认 pytest 将无 __init__.py 的用例目录加入搜索路径，可从这里按点名导入。
        def local_module(target):
            if name.startswith('tests.') and package not in modules:
                sibling = f'{package}.{target}'
                if sibling in graph:
                    return sibling
            return target

        tree = ast.parse(path.read_bytes(), filename=str(path))
        graph[name].update(_literal_runpy_targets(tree, modules))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                graph[name].update(target for alias in node.names if (target := local_module(alias.name)) in graph)
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name('.' * node.level + (node.module or ''), package)
                if not node.level:
                    base = local_module(base)
                for alias in node.names:
                    child = f'{base}.{alias.name}'
                    # 包属性可能与子模块同名，静态图保留仓内子模块这条候选边。
                    if child in graph:
                        graph[name].add(child)
                    elif base in graph:
                        graph[name].add(base)
            elif include_ui and isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == 'render_template' and node.args and isinstance(node.args[0], ast.Constant):
                    graph[name].add(f'templates/{node.args[0].value}')
    if include_tooling and include_ui:
        graph.update(_shell_dependencies(root, modules))
    if include_ui:
        ui_files = _ui_file_dependencies(root)
        graph.update(ui_files)
        if include_tooling:
            graph.update(_node_dependencies(root, ui_files))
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
    if name in graph:
        return name
    if path.suffix == '.py':
        module = '.'.join(path.with_suffix('').parts).removesuffix('.__init__')
    else:
        module = '.'.join(path.parts)
    if module not in graph:
        return None
    source = _source_path(module)
    if name == source or (path / '__init__.py').as_posix() == source:
        return module
    return None


def _source_path(name):
    if '/' in name:
        return name
    # 普通包、模块文件的优先级高于同名命名空间目录，忽略建图时排除的链接。
    module = Path(*name.split('.'))
    for path in (module / '__init__.py', module.with_suffix('.py')):
        file = ROOT / path
        if not file.parent.is_symlink() and not file.is_symlink() and file.is_file():
            return path.as_posix()
    return module.as_posix()


def render_html(graph):
    """将静态依赖和命令行同源的最短距离写入可离线浏览的单文件。"""
    data = {
        name: {
            'path': _source_path(name),
            'dependencies': sorted(graph[name]),
            'callers': change_impact(graph, {name}),
        }
        for name in sorted(graph)
    }
    # 模块名与路径仅作数据使用，不能提前闭合承载 JSON 的 script。
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    template = Path(__file__).with_name('architecture_map.html').read_text(encoding='utf-8')
    return template.replace('__GRAPH_DATA__', payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--all', action='store_true', help='包含脚本、迁移和测试')
    parser.add_argument('--ui', action='store_true', help='加入视图、静态资源与小程序引用，配合 --all 加入本地 Shell 和 Node 验收入口')
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--impact', nargs='+', metavar='文件或模块', help='按距离查询 Python、页面、静态资源、本地 Shell 和 Node 验收脚本的调用方')
    output.add_argument('--dot', action='store_true', help='输出完整 Graphviz DOT 图')
    output.add_argument('--html', action='store_true', help='生成含运行模块、页面、工具与测试的离线交互地图')
    args = parser.parse_args()
    complete = args.html or bool(args.impact)
    graph = dependency_graph(include_tooling=args.all or complete, include_ui=args.ui or complete)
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
    elif args.html:
        print(render_html(graph))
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
