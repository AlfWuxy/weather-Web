"""中文网页错误页不改变接口契约，也不在出错地址上附带账号或链接内容。"""

import pytest


def test_unknown_html_page_has_safe_return_links(client):
    response = client.get(
        '/missing-page?token=private-example',
        headers={'Accept': 'text/html,application/xhtml+xml,*/*;q=0.8'},
    )
    body = response.get_data(as_text=True)
    assert response.status_code == 404
    assert '找不到这个页面' in body
    assert 'href="/risk"' in body and 'href="/"' in body
    assert 'private-example' not in body and 'missing-page' not in body
    assert 'no-store' in response.headers['Cache-Control']
    assert response.headers['Referrer-Policy'] == 'no-referrer'


@pytest.mark.parametrize(('path', 'accept'), [
    ('/api/missing', 'text/html'),
    ('/mp/api/v1/missing', 'text/html'),
    ('/static/missing.css', 'text/html'),
    ('/data/unavailable', 'text/html'),
    ('/missing.geojson', 'text/html'),
    ('/missing', 'application/json'),
    ('/missing', 'application/json,text/html;q=0.2'),
    ('/missing', 'text/html;q=0,*/*'),
    ('/missing', '*/*'),
])
def test_non_page_requests_keep_original_error(client, path, accept):
    response = client.get(path, headers={'Accept': accept})
    assert response.status_code == 404
    assert '找不到这个页面' not in response.get_data(as_text=True)
