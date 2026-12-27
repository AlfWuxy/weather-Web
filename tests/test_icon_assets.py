"""校验静态图标名称及浏览器会实际请求的字体文件。"""
from pathlib import Path
import re
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parents[1]
STYLESHEET = '/static/vendor/bootstrap-icons/bootstrap-icons.css'


def test_local_icon_fonts_are_served(client):
    assert STYLESHEET in client.get('/').get_data(as_text=True)
    with client.get(STYLESHEET) as response:
        assert response.status_code == 200
        stylesheet = response.get_data(as_text=True)
    fonts = re.findall(r'url\(["\']?([^"\')]+)', stylesheet)
    assert fonts
    for font in fonts:
        path = urljoin(STYLESHEET, font)
        assert path.startswith('/static/vendor/bootstrap-icons/fonts/')
        with client.get(path) as response:
            assert response.status_code == 200
            assert response.get_data()[:4] in (b'wOF2', b'wOFF')


def test_literal_icon_classes_have_glyphs():
    css = (ROOT / STYLESHEET.lstrip('/')).read_text(encoding='utf-8')
    provided = set(re.findall(r'\.(bi-[\w-]+)::before', css))
    # 模板或脚本按数据构造的图标名由页面验收，这里检查静态名称。
    missing = {}
    for folder, pattern in (('templates', '*.html'), ('static/js', '*.js')):
        for path in (ROOT / folder).rglob(pattern):
            names = set(re.findall(r'(?<![\w-])(bi-[\w-]+)(?![\w{\-$])', path.read_text(encoding='utf-8')))
            if names - provided:
                missing[str(path.relative_to(ROOT))] = sorted(names - provided)
    assert not missing


def test_navigation_and_role_choices_do_not_depend_on_external_icons(client):
    body = client.get('/entry').get_data(as_text=True)
    assert 'aria-label="打开菜单"' in body
    assert '<span class="yl-menu-label">菜单</span>' in body
    assert 'cdn.jsdelivr.net/npm/bootstrap-icons' not in body
    assert 'btn btn-primary w-100" data-entry-key="care"' in body
    assert 'btn btn-outline-primary w-100" data-entry-key="community"' in body
