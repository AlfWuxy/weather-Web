"""公开入口的名称、能力与用户身份应一致。测试不发出实际求助或推送。"""


def test_home_and_status_share_plain_language_limits(client):
    home = client.get('/').get_data(as_text=True)
    status = client.get('/status')
    assert status.status_code == 200
    body = status.get_data(as_text=True)
    assert '宜老天气通是一个研究原型' in home and '宜老天气通是一个研究原型' in body
    assert 'href="/status"' in home and 'href="/transparency#privacy"' in body
    assert 'href="/action"' in body and 'href="/risk"' in body
    assert '求助被记下，不代表家人已经收到' in body
    assert '填写事后记录不会发出求助' in body
    assert '游客体验只用示例资料，不会发送真实提醒' in body
    assert '请另行核对当地官方预警' in body


def test_short_code_and_large_text_open_separate_pages(client):
    home = client.get('/').get_data(as_text=True)
    entry = client.get('/entry').get_data(as_text=True)
    assert 'href="/elder">家人给了短码？输入短码' in home
    assert '老人自用 · 大字版' in home
    assert 'data-entry-key="elder" href="/elder"' in entry
    assert 'data-entry-key="elder-mode" href="/elder-mode"' in entry
    assert '打开大字版' in entry and '输入短码' in entry
    assert '社区工作台要管理员开通' in entry
    assert '体验家庭照护' in entry and '示例资料' in entry


def test_public_login_and_sign_up_explain_who_is_registering(client, db_session):
    login = client.get('/login').get_data(as_text=True)
    sign_up = client.get('/register').get_data(as_text=True)
    assert '共用设备上请不要勾选' in login and '记住我（30 天）' in login
    assert '没开通消息推送' in login and '自己发给家人' in login
    assert '5 分钟完成' not in login
    assert '还没验证，请用用户名登录' in login and 'aria-describedby="loginPhoneHint"' in login
    assert '不填也能注册' in sign_up and 'aria-describedby="registerPhoneHint"' in sign_up
    assert '基本情况' in sign_up and '自己的年龄和性别' in sign_up
    assert '征得本人同意' in sign_up and '家人档案' in sign_up


def test_family_explanation_and_official_account_avoid_inferred_results(client, db_session):
    landing = client.get('/wxoa?from=unverified-source&article=unverified-title')
    assert landing.status_code == 200
    body = landing.get_data(as_text=True)
    assert 'unverified-source' not in body and 'unverified-title' not in body
    assert '自动微信提醒要等推送通道和账号都设置好' in body
    assert '不做医疗诊断或治疗建议' in body
    assert 'href="/about/trust-network"' in body
    assert 'badge bg-light">公众号入口' in body
    assert 'btn-outline-primary" href="/about/trust-network"' in body
    about = client.get('/about/trust-network').get_data(as_text=True)
    assert '不知道该不该信' in about
    assert '目前还不能证明家人转告让老人做得更好' in about
    assert '你的论文' not in about and '更可能成功' not in about


def test_transparency_explains_preview_and_unshared_answers(client):
    body = client.get('/transparency').get_data(as_text=True)
    assert 'id="privacy"' in body and 'href="#privacy"' in body
    assert '风险等级预览' in body and '不会更改提醒时间和推送内容' in body
    assert '填写事后记录不会发出求助' in body
    assert '取消分享不等于删除历史记录' in body
    assert '勾选后家属才可以在照护详情里看到回答' in body


def test_guest_confirmation_is_clearly_separate_from_real_help(client):
    assert client.get('/guest').status_code == 302
    guest = client.get('/experience/checkin')
    assert guest.status_code == 200
    body = guest.get_data(as_text=True)
    assert '这里不能向家人求助' in body
    assert '不会发送真实提醒' in body
    assert '体验确认记录' in body
    assert 'href="/experience/checkin" data-nav-key="action"' in body


def test_formal_website_points_to_wechat_instead_of_requesting_a_code(app, client):
    app.config['WECHAT_FORMAL_RUNTIME'] = True
    app.config['WEB_PRIVATE_FEATURES_ENABLED'] = False
    home = client.get('/').get_data(as_text=True)
    assert '查看怎么在微信里确认和求助' in home
    assert '家人给了短码？输入短码' not in home
    for path in ('/status', '/entry'):
        response = client.get(path)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert '宜老平安' in body and '网页不读取短码' in body
        assert '查看小程序操作说明' in body
        assert '输入短码' not in body


def test_anonymous_menu_has_only_one_weather_risk_link(client):
    body = client.get('/').get_data(as_text=True)
    drawer = body.split('id="appNavDrawer"', 1)[1].split('<main', 1)[0]
    assert drawer.count('href="/risk"') == 1
    assert 'href="/community-risk"' not in drawer
    assert 'href="/risk" data-nav-key="community-risk"' in drawer
    assert '今天的天气风险' in drawer
