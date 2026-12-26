# -*- coding: utf-8 -*-
"""
Pytest 配置文件 - 测试隔离与环境设置

解决测试数据库路径问题：
- 确保测试使用临时数据库，避免污染生产数据
- 在导入 app 之前设置环境变量
"""
import pytest


@pytest.fixture(autouse=True)
def setup_test_environment(monkeypatch, tmp_path, request):
    """同一用例中的 Flask 实例共享临时库，用例结束时恢复进程环境。"""
    temp_db_path = tmp_path / 'health_weather.db'
    test_env = {
        'DATABASE_URI': f'sqlite:///{temp_db_path}',
        'SECRET_KEY': 'test-secret-key-for-pytest',
        'DEBUG': 'true',
        'QWEATHER_AUTH_MODE': 'api_key',
        'QWEATHER_KEY': '',  # 测试中禁用外部 API
        'QWEATHER_JWT_KID': '',
        'QWEATHER_JWT_PROJECT_ID': '',
        'QWEATHER_JWT_PRIVATE_KEY_PATH': '',
        'AMAP_KEY': '',
        'AMAP_JS_API_KEY': '',
        'AMAP_WEB_SERVICE_KEY': '',
        'SILICONFLOW_API_KEY': '',
        'DEMO_MODE': '1',  # 启用演示模式，使用 mock 数据
        'FEATURE_HEAT_EXPOSURE_GIS': '1',
        # 测试必须隔离生产 Redis 限流状态，避免远端 .env 影响登录/API 用例。
        'RATE_LIMIT_STORAGE_URI': 'memory://',
        'REDIS_URL': '',
        'WEATHER_CACHE_REDIS_URL': '',
        'SENTRY_DSN': '',
    }

    # 只有明确选择 network 的供应商诊断使用本机认证。
    network = request.node.get_closest_marker('network') is not None
    for key, value in test_env.items():
        if network and (key.startswith('QWEATHER_') or key == 'DEMO_MODE'):
            continue
        monkeypatch.setenv(key, value)


@pytest.fixture
def make_test_app(monkeypatch, request):
    """为每个临时 SQLite 应用登记独立的引擎清理。"""
    monkeypatch.setenv('PAIR_TOKEN_PEPPER', 'database-bootstrap-test-pair-pepper')
    monkeypatch.setenv('QWEATHER_API_BASE', '')
    monkeypatch.setenv('DEFAULT_ADMIN_USERNAME', '')
    monkeypatch.setenv('DEFAULT_ADMIN_PASSWORD', '')

    from core.app import create_app
    from core.extensions import db

    def make(database_path):
        monkeypatch.setenv('DATABASE_URI', f'sqlite:///{database_path.as_posix()}')
        app = create_app()
        with app.app_context():
            request.addfinalizer(db.engine.dispose)
        return app

    return make


@pytest.fixture(scope='function')
def app():
    """
    提供 Flask app 实例（每个测试函数独立）

    依赖 setup_test_environment 确保环境变量已设置
    """
    # 延迟导入，确保环境变量已设置
    from core.app import create_app

    app = create_app()
    app.config['TESTING'] = True

    # 确保使用内存存储（避免速率限制干扰测试）
    app.config['RATE_LIMIT_STORAGE_URI'] = 'memory://'
    app.config['RATELIMIT_STORAGE_URI'] = 'memory://'

    yield app

    # 统一释放数据库连接，避免 ResourceWarning: unclosed database
    from core.extensions import db
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture(scope='function')
def client(app):
    """提供测试客户端"""
    return app.test_client()


@pytest.fixture(scope='function')
def db_session(app):
    """
    提供数据库会话（每个测试后自动回滚）

    用法:
        def test_example(db_session):
            user = User(username='test')
            db_session.add(user)
            db_session.commit()
    """
    from core.extensions import db

    with app.app_context():
        # 创建所有表
        db.create_all()

        yield db.session

        # 测试结束后清理
        db.session.remove()
        db.drop_all()


@pytest.fixture(scope='function')
def authenticated_client(client, db_session):
    """
    提供已登录的测试客户端

    用法:
        def test_protected_route(authenticated_client):
            response = authenticated_client.get('/user/dashboard')
            assert response.status_code == 200
    """
    from core.db_models import User

    # 创建测试用户
    user = User(username='testuser', role='user')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()

    # 登录
    csrf_token = 'test-csrf-token'
    with client.session_transaction() as session:
        session['_csrf_token'] = csrf_token
    client.post('/login', data={
        'username': 'testuser',
        'password': 'testpass',
        'csrf_token': csrf_token
    }, follow_redirects=True)

    yield client

    # 登出
    client.post('/logout', data={'csrf_token': csrf_token}, follow_redirects=False)


@pytest.fixture(scope='function')
def admin_client(client, db_session):
    """提供已登录的管理员测试客户端"""
    from core.db_models import User

    admin = User(username='adminuser', role='admin')
    admin.set_password('testpass')
    db_session.add(admin)
    db_session.commit()

    csrf_token = 'test-csrf-token'
    with client.session_transaction() as session:
        session['_csrf_token'] = csrf_token
    client.post('/login', data={
        'username': 'adminuser',
        'password': 'testpass',
        'csrf_token': csrf_token
    }, follow_redirects=True)

    yield client

    client.post('/logout', data={'csrf_token': csrf_token}, follow_redirects=False)


@pytest.fixture
def isolated_redis_client(tmp_path):
    import shutil
    import subprocess
    import time

    binary = shutil.which('redis-server')
    if binary is None:
        pytest.skip('未安装 redis-server，真实 Redis 原子脚本需在有该工具的环境执行')
    redis = pytest.importorskip('redis')
    # 仅启动本用例专用进程，不读取宿主配置，也不监听 TCP 或写入持久化文件。
    socket_path = str(tmp_path / 'redis.sock')
    process = subprocess.Popen([
        binary, '--port', '0', '--save', '', '--appendonly', 'no',
        '--unixsocket', socket_path, '--unixsocketperm', '700',
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    client = redis.Redis(unix_socket_path=socket_path, decode_responses=True, socket_timeout=1)
    try:
        for _ in range(100):
            try:
                if client.ping():
                    break
            except redis.RedisError:
                time.sleep(0.02)
        else:
            pytest.fail('测试专用 Redis 未就绪')
        yield client
    finally:
        client.close()
        process.terminate()
        process.wait(timeout=5)
