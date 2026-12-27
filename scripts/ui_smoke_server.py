#!/usr/bin/env python3
"""一条命令在临时空库上运行真实浏览器回归，结束后关闭站点并删除合成数据。"""
from datetime import timedelta
from importlib import import_module
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / 'scripts/check_responsive_ui.cjs'
ROLES = ('user', 'caregiver', 'community', 'admin')


def browser_settings():
    keys = ('PLAYWRIGHT_BROWSERS_PATH', 'UI_QA_ENGINES')
    settings = {key: os.environ[key] for key in keys if key in os.environ}
    if 'PLAYWRIGHT_BROWSERS_PATH' not in settings:
        cache = (Path.home() / 'Library/Caches' if sys.platform == 'darwin'
                 else Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')))
        settings['PLAYWRIGHT_BROWSERS_PATH'] = str(cache / 'ms-playwright')
    return settings


def isolate(state, database, violations, node):
    # 只保留寻找本机程序和语言环境所需的设置。应用配置、代理、密钥均不继承。
    system = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TZ') if key in os.environ}
    os.environ.clear()
    os.environ.update(system, HOME=str(state), TMPDIR=str(state), XDG_CACHE_HOME=str(state / 'cache'),
                      XDG_CONFIG_HOME=str(state / 'config'), MPLCONFIGDIR=str(state / 'matplotlib'))
    os.chdir(state)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    browser_env = os.environ.copy()
    os.environ.update(
        DATABASE_URI=f'sqlite:///{database}', SECRET_KEY=secrets.token_hex(32),
        PAIR_TOKEN_PEPPER=secrets.token_hex(32), DEBUG='true', DEMO_MODE='0',
        FEATURE_ELDER_MODE='1', FEATURE_HEAT_EXPOSURE_GIS='1', QWEATHER_AUTH_MODE='disabled',
        RATE_LIMIT_STORAGE_URI='memory://', RATE_LIMIT_LOGIN='120 per minute',
    )
    protected = tuple((ROOT / name).resolve() for name in ('data', 'static/data/gis', 'storage', 'instance', 'backups'))

    def deny(reason):
        # 即使业务逻辑捕获异常并回退，本轮检查也必须报告触及边界的原因。
        violations.add(reason)
        raise OSError(reason)

    def guard(event, args):
        if event in ('socket.connect', 'socket.sendto', 'socket.sendmsg'):
            deny('界面检查禁止应用连接其他服务')
        if event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr'):
            if args[0] not in ('127.0.0.1', 'localhost', '::1'):
                deny('界面检查禁止外部域名解析')
        if event == 'socket.bind' and args[1] != ('127.0.0.1', 0):
            deny('界面检查只允许在本机分配临时端口')
        if event == 'sqlite3.connect' and Path(args[0]).resolve() != database:
            deny('界面检查只允许连接本轮临时数据库')
        if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
            source = Path(os.fsdecode(args[0]))
            target = source.resolve()
            if any(name == '.env' or name.startswith('.env.') for name in (source.name, target.name)) or any(
                    target.is_relative_to(directory) for directory in protected):
                deny('界面检查禁止读取实际配置或业务数据目录')
            if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                if target != Path(os.devnull) and not target.is_relative_to(state):
                    deny('界面检查只可写入本轮临时目录')
        if event in ('subprocess.Popen', 'os.posix_spawn', 'os.exec'):
            executable, command = args[:2]
            allowed = (threading.current_thread() is threading.main_thread()
                       and os.fsdecode(executable) == node and isinstance(command, (tuple, list))
                       and len(command) == 3 and list(command[:2]) == [node, str(CHECKS)]
                       and str(command[2]).startswith('http://127.0.0.1:'))
            if not allowed:
                deny('界面检查只允许启动指定的本机 Node 回归脚本')
        if event in ('os.system', 'os.spawn', 'os.fork', 'os.forkpty'):
            deny('界面检查禁止启动其他程序')

    sys.addaudithook(guard)
    return browser_env


def dashboard_reading_sample(_sender, template, context, **_extra):
    """只给明确选择布局样本的合成账号填充本次渲染，不写入天气源、预警或缓存。"""
    from flask import request
    from flask_login import current_user

    if (template.name != 'user_dashboard.html' or request.endpoint != 'user.user_dashboard'
            or request.args.get('ui_qa_forecast') != '1' or getattr(current_user, 'username', None) != 'qa_user'):
        return
    from core.time_utils import today_local
    from services.forecast_cards import build_forecast_cards

    start = today_local()
    days = [{'date': (start + timedelta(days=offset)).isoformat(), 'condition': '合成预报样本',
             'temperature_min': 20, 'temperature_max': 28, 'humidity': 60} for offset in range(7)]
    scores = [{'date': day['date'], 'composite_exposure': {'score': 52}, 'probability_high_visits': 45,
               'predictability': {'score': 60}} for day in days]
    context['forecast_days'] = build_forecast_cards(days, scores, start)
    context['alerts'] = [{'alert_type': '合成预警', 'alert_level': '样本', 'location': '合成社区',
                          'alert_date_local': start.isoformat(), 'is_high': False,
                          'description': '合成预警详情，用于核对家人阅读较长提醒时的字号和换行。'}]


def fixture_app(database, password):
    # NumPy 1.26 在首次导入 testing 时探测处理器指令集。界面测试不需要运行系统命令。
    run = subprocess.run

    def without_cpu_probe(*args, **kwargs):
        if args == ('lscpu',) and kwargs == {'capture_output': True, 'text': True}:
            raise FileNotFoundError('lscpu')
        return run(*args, **kwargs)

    with patch('subprocess.run', without_cpu_probe):
        import_module('numpy.testing')

    # dotenv 会查找仓库 .env；urllib3 在导入时会试绑 ::1 自查 IPv6。
    with patch('dotenv.load_dotenv', return_value=False), patch('socket.has_ipv6', False):
        from core.app import create_app
        app = create_app()

    from flask import before_render_template, request, send_from_directory
    from blueprints import public
    from core.db_models import Community, CoolingResource, FamilyMember, MedicalRecord, Pair, User
    from core.extensions import db
    from core.time_utils import utcnow
    from core.weather import register_weather_fetcher
    from services import cooling_candidate_catalog
    from services.heat_risk_grid import CELLS_GEOJSON_FILENAME

    @app.before_request
    def synthetic_gis_download():
        # 原生下载可能绕开页面拦截。回环站点只提供浏览器检查写进临时目录的合成文件。
        if request.endpoint == 'static' and request.view_args.get('filename') == CELLS_GEOJSON_FILENAME:
            return send_from_directory(database.parent, 'qa-gis-cells.geojson', mimetype='application/geo+json',
                                       download_name=Path(CELLS_GEOJSON_FILENAME).name)

    # 公开资源页沿用真实加载器，三个外部目录在本轮均为空。
    empty_catalog = database.parent / 'empty-catalog.json'
    public.PUBLIC_COOLING_CANDIDATE_PATH = empty_catalog
    cooling_candidate_catalog.GIS_INVENTORY_PATH = empty_catalog
    cooling_candidate_catalog.GIS_RESOURCES_PATH = empty_catalog
    with app.app_context():
        assert Path(db.engine.url.database).resolve() == database
        register_weather_fetcher(None)
        db.create_all()
        community = '界面检查社区'
        db.session.add(Community(name=community, population=100))
        db.session.add(CoolingResource(community_code=community, name='合成避暑点',
                                       resource_type='社区服务中心', is_active=True))
        db.session.add(MedicalRecord(visit_time=utcnow(), disease_category='合成分类', community=community))
        for role in ROLES:
            user = User(username=f'qa_{role}', role=role, community=community,
                        authorized_community=community if role == 'community' else None)
            user.set_password(password)
            db.session.add(user)
            db.session.flush()
            if role in ('user', 'caregiver'):
                member = FamilyMember(user_id=user.id, name='合成家人', relation='父母', age=70)
                db.session.add(member)
                db.session.flush()
                if role == 'caregiver':
                    db.session.add(Pair(id=1, caregiver_id=user.id, member_id=member.id, community_code=community,
                                        location_query='116.20,29.27', elder_code='qa_elder', short_code='123456'))
        db.session.commit()
    before_render_template.connect(dashboard_reading_sample, sender=app)
    return app


def run_checks(node, app, browser_env):
    from werkzeug.serving import make_server

    with make_server('127.0.0.1', 0, app, threaded=True) as server:
        origin = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_BASE_URL'] = origin
        worker = threading.Thread(target=server.serve_forever, name='ui-wsgi', daemon=True)
        worker.start()
        try:
            with subprocess.Popen([node, str(CHECKS), origin], cwd=ROOT, env=browser_env) as runner:
                try:
                    return runner.wait(timeout=900)
                finally:
                    if runner.poll() is None:
                        runner.terminate()
                        try:
                            runner.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            runner.kill()
        finally:
            server.shutdown()
            worker.join()


def main():
    node = shutil.which('node')
    if not node:
        raise SystemExit('请安装 Node.js 后再运行界面检查')
    settings = browser_settings()
    password = secrets.token_urlsafe(24)
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    # 该场景特意留空天气源和外部密钥，对应的可见缺数提示由浏览器断言。
    for name in ('core.app', 'core.weather', 'services.api_service', 'services.user.dashboard_service'):
        logging.getLogger(name).setLevel(logging.ERROR)
    violations = set()
    with tempfile.TemporaryDirectory(prefix='yilao-ui-') as temporary:
        state = Path(temporary).resolve()
        database = state / 'fixture.sqlite'
        browser_env = isolate(state, database, violations, node)
        browser_env.update(settings, UI_QA_PASSWORD=password)
        try:
            app = fixture_app(database, password)
            try:
                status = run_checks(node, app, browser_env)
                if violations:
                    print('\n'.join(sorted(violations)), file=sys.stderr)
                    return 1
                return status
            finally:
                from core.extensions import db
                with app.app_context():
                    db.engine.dispose()
        finally:
            os.chdir(ROOT)


if __name__ == '__main__':
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
