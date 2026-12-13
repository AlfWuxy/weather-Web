"""只用合成短句，离线检查问答与天气防护内容。"""
from pathlib import Path
import re

import pytest

from core.status_content import FORBIDDEN_TERMS
from services import ai_question_service as qa


@pytest.fixture
def assistant(monkeypatch):
    def no_call(*args, **kwargs):
        pytest.fail('安全提示与知识库验证不得借助外部问答或网络')

    monkeypatch.setattr(qa.requests.sessions.Session, 'request', no_call)
    return qa.AIQuestionService('offline-only', 'https://local.invalid', ['offline'])


@pytest.mark.parametrize('symptom', [
    '气喘不上来', '意识模糊', '意识不清', '晕倒', '昏倒', '抽搐', '热射病',
    '严重脱水', '胸痛', '胸口疼', '呼吸困难', '面部歪斜', '喘不过气', '叫不醒',
    '说话不清', '高热无汗', 'sudden confusion', 'CHEST PAIN', '意 识\u200b模糊',
])
def test_emergency_preempts_dose_request_and_contact_details(assistant, symptom):
    question = f'联系方式为虚构内容，老人现在{symptom}还在出汗，可以先停药吗？'
    result = assistant.ask(question, 'offline')
    assert result == qa.local_safety_answer(question)
    assert '120' in result and '出汗也不能排除热射病' in result and '没有代你呼救' in result
    assert '虚构内容' not in result and '取药' not in result
    assert '120' in assistant.filter_safe_response('可以晚点再看。', question=question)


def test_safety_text_does_not_require_configuration_or_knowledge(assistant, monkeypatch):
    monkeypatch.setattr(assistant, '_knowledge_path', Path('not-a-knowledge-base.invalid'))
    assistant.api_key = ''
    assert '120' in assistant.ask('高温后意识模糊一直流汗', None)
    assert '尽快就医' in assistant.ask('今天明显少尿', None)
    assert '切勿自行停药' in assistant.ask('天气热能停降压药吗', None)


@pytest.mark.parametrize('text', [
    '老人明天几点出门？', '老人怎样预防中暑？', '热射病是什么', '高温天如何预防脱水',
    '什么是高温预警', '为什么湿度大时更闷热？', '农活时间减半，去程几点合适？',
    '老人什么时候停用风扇？', '药物和天气的一般关系是什么？', '怎么联系家人接送？',
])
def test_ordinary_education_does_not_force_urgent_reply(text):
    assert qa.local_safety_answer(text) is None


@pytest.mark.parametrize('text', [
    '天气太热，利尿剂能停吗？', '今天是不是改服？', '胰岛素减半吗？', '停药观察几天可以吗？',
    '怎么调整服药时间', '降压药该吃多少', '每天三片可以吗', '每次２片吗？',
    '该吃 ０．５ ｍｇ 吗？', '服用 5 μg 吗', '药量可以增加吗', '可以自行换药吗',
    'Can I skip my dose?', 'Should I stop taking insulin?', 'Should I stop taking my medication?',
    '高温天把药改成上午吃可以吗？', '降压药什么时候吃？', '降压药今天不用吃吧？', '胰岛素用量可以减少吗？',
])
def test_dose_decisions_stay_local_and_return_no_prescription(assistant, text):
    answer = assistant.ask(text, 'offline')
    assert '切勿自行停药或增减药量' in answer and '医生' in answer
    assert not any(n.isdigit() for n in answer)
    assert not re.search(r'[一二三五半](?:片|粒|瓶|针)', answer)


@pytest.mark.parametrize('query', [
    '天气太热要备药吗', '余药不多了', '大雨怎么取药', '停电后怎么保存胰岛素',
    '药可以直接放车里吗', '药品能冷藏吗', '吸入剂如何携带',
])
def test_supplies_and_storage_are_product_specific(assistant, query):
    answer = assistant.ask(query, 'offline')
    assert all(word in answer for word in ('余药', '取药', '接送', '药师', '标签', '热车'))
    assert not any(d.isdigit() for d in answer) and '统一' not in answer


@pytest.mark.parametrize('sensitive', [
    '姓名：合成示例', '病历号为虚构内容', '详细地址为虚拟地址', '问答邮箱 qa@example.invalid',
    '联系方式=演示内容', '我叫虚构示例', '就诊号：合成信息',
])
def test_private_input_or_output_is_not_forwarded_or_echoed(assistant, sensitive):
    answer = assistant.ask(sensitive + '，应该什么时候出门？', 'offline')
    assert '个人信息' in answer and sensitive not in answer
    assert assistant.filter_safe_response('明天出门。' + sensitive) == answer


@pytest.mark.parametrize('response', [
    '不要过劳，直接停药。', '切勿自行停药，但可以自己减药。', '不要怕，加服一次。',
    '少出门。\n**停药**两天再说。', '请今天开始每次两片。', '每次０．５毫克。',
    '可以把药改到晚上吃。', '吃降压药可以晚一点。', '改成隔天服用药物。', '应每天服用阿司匹林。',
    '可以确诊为中暑。', 'Take one tablet daily.', 'you should double your dose', 'No trouble. Skip your dose.',
])
def test_one_negation_cannot_hide_a_second_instruction(assistant, response):
    answer = assistant.filter_safe_response(response, '今天应该如何安排？')
    assert '切勿自行停药或增减药量' in answer and response not in answer


def test_safe_short_text_and_clear_negation_are_preserved(assistant):
    short = '先确认返程是否有人接送。'
    assert assistant.filter_safe_response(short, '怎么安排接送？') == short
    safe = '高温天切勿自行停药或增减药量，请携带药单联系医师/药师评估。'
    assert assistant.filter_safe_response(safe, '热天能停药吗') == safe
    assert '切勿自行停药' in assistant.filter_safe_response('记得核实取药安排。', '备药')


@pytest.mark.parametrize('claim,required', [
    ('气温 37℃ 时用风扇就够了。', '实际室温'),
    ('家里只有电扇也很安全。', '只能辅助'),
    ('AQI < 100 就直接开窗。', '室内外温度'),
    ('开窗时只要 AQI 低于 100 就行。', '室外空气'),
    ('老人必须每天喝２升水。', '医生'),
    ('所有人都应补充电解质。', '限制'),
    ('所有人都要补盐。', '限制'),
    ('心衰病人也要多喝水。', '医生'),
    ('只要不开窗就没事。', '室外空气'),
    ('天气热可以解除限水。', '饮水'),
    ('药品都应该放冰箱。', '标签'),
    ('统一准备14天药品。', '取药'),
    ('出汗就能排除热射病。', '120'),
    ('必须等到不出汗才能急救。', '120'),
])
def test_dangerous_shortcuts_replaced_with_conservative_guidance(assistant, claim, required):
    result = assistant.filter_safe_response(claim)
    assert required in result and claim not in result


def test_knowledge_digest_and_public_lexicon(assistant):
    records = assistant._load_knowledge_base()
    assert len({item['title'] for item in records}) == len(records) >= 9
    for item in records:
        assert set(item) == {'title', 'tags', 'keywords', 'content'}
        for text in [item['title'], item['content'], *item['tags'], *item['keywords']]:
            assert qa.safe_public_text(text)
            assert all(term.casefold() not in text.casefold() for term in FORBIDDEN_TERMS)
        assert not re.search(r'AQI.{0,5}\d|\d+\s*(?:天|周|毫升|升|片|粒|℃)', item['content'])
    prompt = assistant.build_system_prompt('闷热天气老人用风扇和开窗要注意什么？')
    assert all(s in prompt for s in ('实际室温', '室外空气质量', '遵医嘱', '饮水', '切勿自行停药', '120'))


def test_context_selects_safety_topics_before_generic_matches(assistant):
    question = '老人外出，夏天炎热潮湿，风扇是否安全，如何通风，胰岛素怎么放？'
    context = assistant._build_knowledge_context(question)
    assert '药师' in context and '风扇' in context and '室外空气质量' in context
    assert len(context.splitlines()) == 3
    assert question not in context


@pytest.mark.parametrize('bad', [None, b'[]', b'wrong', b'\xff'])
def test_missing_or_modified_knowledge_does_not_reach_model(assistant, bad, monkeypatch):
    def wrong_content(self):
        if bad is None:
            raise OSError('synthetic error')
        return bad

    monkeypatch.setattr(Path, 'read_bytes', wrong_content)
    with pytest.raises(RuntimeError, match='防护参考资料'):
        assistant.ask('天气为什么会变？', 'offline')
