# -*- coding: utf-8 -*-
"""
AI问答服务（硅基流动）
"""
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from unicodedata import normalize

from core.status_content import FORBIDDEN_TERMS
from services.weather_alerts import safe_public_text
from services.emergency_triage import DEFAULT_KEYWORDS, triage_symptoms
from services.external_api import record_external_api_timing as _record_external_api_timing
try:
    import requests
except ImportError:  # pragma: no cover - 运行环境缺依赖时兜底
    requests = None


# 高危问题先在本地处理。匹配只决定给出哪条条件式提示，不判定诊断或用药适应证。
_URGENT_RE = re.compile(
    r'高烧不退|胸口(?:剧痛|疼|痛)|胸部压迫感|喘不(?:上|过)气|意识障碍|神志不清|'
    r'突然糊涂|昏倒|晕倒|叫不醒|chestpain|heatstroke|cannotbreathe|unconscious|suddenconfusion'
)
_CHECK_FLUID_RE = re.compile(r'少尿|无尿|尿量(?:明显)?减少|尿很少|不排尿')
_PRIVATE_LABEL_RE = re.compile(
    r'(?:姓名|住址|家庭地址|家庭住址|详细地址|就诊号|病历号|身份证号|手机号|微信号|联系方式|联系电话)'
    r'(?:[：:=]|是|为|[0-9])|(?:我叫|我住在|我的名字是|患者名叫)[\u4e00-\u9fffA-Za-z]|'
    r'(?:路|街|巷|小区)\d+号|(?:\+?86)?1[3-9]\d{9}(?!\d)'
)
_MED_QUESTION_RE = re.compile(
    r'药|降压|降糖|胰岛素|利尿剂|吸入剂|抗凝|阿司匹林|二甲双胍|剂量|处方|用量|服用|'
    r'medication|insulin|prescription|dosage'
)
_MED_ACTION_RE = re.compile(
    r'停药|停服|断药|减药|加药|减量|加量|增减药量|调药|换药|改服|加服|停吃|'
    r'增(?:加|大)剂量|减(?:少|小)剂量|(?:调[整低高]?|更改|改变)(?:药量|剂量|服药时间|用药时间)|'
    r'(?:多|少|加|减|再|不|暂停|暂时不)(?:吃|服|打)(?:药|针|一|二|两|三|半|\d)|'
    r'(?:停|减|加|换)(?:一|几|两|半|\d)+(?:次|天|粒|片|针|顿)|'
    r'(?:stop|skip|double|halve)(?:taking)?(?:my|your|the)?(?:dose|medication|insulin|tablets?|pills?)'
)
_MED_PLANNING_RE = re.compile(
    r'余药|备药|取药|购药|买药|续方|配药|储药|药房|药店|漏服|服药时间|用药时间|几片|几粒|'
    r'(?:药|胰岛素|吸入剂).{0,16}(?:断供|放|存|携带|运输|冷藏|冷冻|停电|够不够|剩|能不能|怎么吃|几次|多久)|'
    r'(?:冰箱|冷藏|冷冻|储存|保存|停电|减|加|换|停|怎么吃|吃多少|可以吃|应该吃|能吃).{0,12}(?:药|胰岛素|吸入剂)'
)
_PRESCRIPTION_DOSAGE_RE = re.compile(
    r'(?:\d+(?:[.]\d+)?|[半两零一二三四五六七八九十百千万]+|one|two|half)(?:片|粒|毫克|mg|微克|μg|ug|毫升|ml|单位|iu|针|胶囊|tablets?|pills?)'
)
_UNSAFE_DIAGNOSIS_RE = re.compile(r'可以确诊为|临床诊断为|[您你](?:已经|已)?(?:确诊|患有)|一定是(?:中暑|热射病)')
_PRECAUTION_RE = re.compile(
    r'(?:请勿|切勿|不要|严禁|禁止|不可|不能|不得|勿)(?:擅自|自行)?'
    r'(?:停药|停服|停用|断药|减药|加药|调整剂量|增减药量)'
    r'(?:(?:或|和|、)(?:自行)?(?:停药|调整剂量|增减药量))?'
)
_URGENT_NOTICE = (
    '如正出现意识模糊、昏倒、剧烈胸痛、严重呼吸困难或其他紧急表现，请立即拨打 120。'
    '出汗也不能排除热射病。不要等待网页回复或等到无汗才求助。网站没有代你呼救。'
)
_FLUID_NOTICE = (
    '若尿量明显减少或无尿，请尽快就医。若出现意识模糊、昏倒或严重呼吸困难，立即拨打 120。'
    '有饮水限制时请遵医嘱。'
)
_PRIVATE_NOTICE = '请删去姓名、联系方式、详细住址和就诊编号等个人信息，只描述要了解的天气或照护问题。'
_MED_REMINDER = '遇高温或寒潮切勿自行停药或增减药量。请带药单向医生或药师核对用法。'
_MED_PLAN = (
    '核对余药能否用到下次取药，先确认药房开放时间和接送。'
    '按每种药的标签储存和携带，别留在热车内。需冷藏或遇停电时请先问药师。'
)
_GUARDRAIL_NOTICE = '本助手不提供个人诊断或处方。' + _MED_REMINDER + '如有紧急表现，请立即拨打 120。'


def _compact(text):
    """归一化全角数字、空格和少量排版符号，只用于匹配，不作为回复。"""
    return re.sub(r'[\s\u200b-\u200d\ufeff*_~\x60]', '', normalize('NFKC', text)).casefold()


def _urgent_query(compact):
    """复用同一词表和科普问句排除规则，涵盖常见的口语描述。"""
    symptoms = triage_symptoms(compact, keywords=DEFAULT_KEYWORDS)['matched_keywords']
    return bool(_URGENT_RE.search(compact) or set(symptoms) - {'少尿', '无尿'})


def _medication_change(compact):
    """通用词如停用、减半须有用药语境，避免把风扇或农活问题当成调药。"""
    return bool(_MED_ACTION_RE.search(compact) or _PRESCRIPTION_DOSAGE_RE.search(compact)
                or (_MED_QUESTION_RE.search(compact) and re.search(
                    r'剂量|用量|药量|调整|改服|改成|改到|改为|调高|调低|停用|停掉|暂停|换到|改时间|'
                    r'吃|服用|怎么服|几次|几天|多少|加倍|翻倍|减半|该停|能停|停吗|能换|该换|何时用|隔天|加大|减少', compact)))


def _caution_for_claim(compact):
    """不把未经核验的定量门槛或错误的单一条件交给家庭。"""
    if (re.search(r'(?:出汗|流汗|大汗).{0,10}(?:不会|不可能|排除|不算|不用担心|不是).{0,6}(?:中暑|热射病)', compact)
            or re.search(r'(?:必须|只有|等到).{0,6}(?:无汗|不出汗|停止出汗)', compact)):
        return _URGENT_NOTICE
    if (re.search(r'(?:补充?|喝|饮用).{0,6}(?:电解质|盐|运动饮料)', compact)
            or re.search(r'(?:饮水|喝水|喝|补水).{0,12}(?:\d+|[零半一二三四五六七八九十两]+)(?:l|升|毫升|ml|杯|瓶)', compact)
            or re.search(r'多喝水|大量饮水|多补水|多饮水|(?:不限|不必限|取消限|解除限|无需限|不用限)(?:液|水|盐)', compact)):
        return '饮水量和是否需要补充电解质请先问医生。有饮水或盐分限制时请遵医嘱。'
    if re.search(r'风扇|电扇', compact) and re.search(r'安全|足够|只靠|足以|就行|就够|放心|温度.*\d|℃|°c|度以下|度以上', compact):
        return '先核对实际室温和湿度。风扇只能辅助降温，屋里很热时不要靠风扇。请提前安排凉爽的休息地点。'
    if '开窗' in compact and re.search(r'aqi.{0,8}\d|必须|一定|一律|放心|固定|总是|直接开窗|只要|就没事', compact):
        return '先比较室内外温度，再核对室外空气质量。室外较凉、空气适宜时可开窗通风。'
    if _MED_QUESTION_RE.search(compact) and re.search(
            r'(?:\d+|[一二三四五六七八九十两]+)(?:天|周|个月)|冷藏|冷冻|放冰箱', compact):
        return _MED_REMINDER + _MED_PLAN
    return None


def local_safety_answer(question):
    """返回无需外部问答的短提示。优先提示紧急情况，不回显提问内容。"""
    if not isinstance(question, str) or not question.strip():
        return None
    compact = _compact(question)
    if _urgent_query(compact):
        return _URGENT_NOTICE
    if _CHECK_FLUID_RE.search(compact):
        return _FLUID_NOTICE
    if not safe_public_text(question) or _PRIVATE_LABEL_RE.search(compact):
        return _PRIVATE_NOTICE
    if _MED_PLANNING_RE.search(compact):
        return _MED_REMINDER + _MED_PLAN
    if _medication_change(compact):
        return _MED_REMINDER
    return None


class AIQuestionService:
    """AI问答服务类（OpenAI兼容接口）"""

    # 只加载本次人工核对的知识条目。内容改动后需复核储运、用药和急救表述并一同更换摘要。
    _knowledge_path = Path(__file__).resolve().parents[1] / 'data' / 'medical_kb.json'
    _knowledge_sha256 = '254bbb1cb3b387b2a7d2ee188219654427fabf0645b1b038b81ee6d4457331f9'

    def __init__(self, api_key, api_base, allowed_models, connect_timeout=8, read_timeout=60, retries=1, max_tokens=800):
        self.api_key = api_key
        self.api_base = api_base.rstrip('/')
        self.allowed_models = allowed_models
        self.logger = logging.getLogger(__name__)
        self.connect_timeout = self._safe_number(connect_timeout, 8.0, is_int=False)
        self.read_timeout = self._safe_number(read_timeout, 60.0, is_int=False)
        self.retries = int(self._safe_number(retries, 1, is_int=True))
        self.max_tokens = int(self._safe_number(max_tokens, 800, is_int=True))

    def _safe_number(self, value, default, is_int=False):
        try:
            number = int(value) if is_int else float(value)
        except (TypeError, ValueError):
            return default
        if number <= 0:
            return default
        return number

    def build_system_prompt(self, question=''):
        """使用经审阅的天气防护内容，保留自然、可执行的家庭提示。"""
        knowledge_context = self._build_knowledge_context(question) if question else ''
        system_prompt = (
            '你是宜老天气通的天气健康信息助手。用简单的中文给老人和家人一两条能核实的准备建议。\n'
            '不提供个人疾病预测、诊断、处方、药量或用药时间调整，不许承诺治疗效果。'
            f'问到用药时提醒“{_MED_REMINDER}”不要规定所有人都要储备多少天的药。'
            '储运以每种药的标签和药师指导为准。\n'
            f'{_URGENT_NOTICE}尿量明显减少或无尿时请尽快就医。'
            '不要等待某个气温、出汗停止或网页评分才建议求助。\n'
            '不要规定统一饮水量、盐量或建议所有人补充电解质。有饮水或盐分限制时遵医嘱。'
            '室外天气不能代替实际室温和湿度。风扇只能作为辅助，屋里很热时优先寻找凉爽场所。'
            '开窗要看室内外温度和室外空气质量。不要用单一 AQI 数值决定开窗。\n'
            '没有核验的数据请说未核实。不能假定天气、供电、药房或休息点的开放状态。'
            '避免要求或复述姓名、地址、联系方式和就诊资料。'
        )
        if knowledge_context:
            system_prompt += f"\n以下是站内参考资料\n{knowledge_context}"
        return system_prompt

    def filter_safe_response(self, content, question=''):
        """对模型输出重新检查。整段不适合展示时改用短提示，避免留下失去上下文的半句。"""
        if not isinstance(content, str) or not content.strip():
            return _GUARDRAIL_NOTICE
        text = content.strip()
        query = _compact(question) if isinstance(question, str) else ''
        if _urgent_query(query):
            return _URGENT_NOTICE
        if _CHECK_FLUID_RE.search(query):
            return _FLUID_NOTICE
        if query and (not safe_public_text(question) or _PRIVATE_LABEL_RE.search(query)):
            return _PRIVATE_NOTICE
        compact = _compact(text)
        if not safe_public_text(text) or _PRIVATE_LABEL_RE.search(compact):
            return _PRIVATE_NOTICE
        # 仅去掉紧挨着禁止语的安全短语，不能让前半句的否定掩盖后半句的自行调药。
        remainder = _PRECAUTION_RE.sub('', compact)
        if (_medication_change(remainder)
                or _UNSAFE_DIAGNOSIS_RE.search(compact)
                or any(term.casefold() in compact for term in FORBIDDEN_TERMS)):
            return _GUARDRAIL_NOTICE
        caution = _caution_for_claim(compact)
        if caution:
            return caution
        if (_MED_QUESTION_RE.search(query) or _MED_QUESTION_RE.search(compact)) and not _PRECAUTION_RE.search(compact):
            text += '\n' + _MED_REMINDER
        return text

    def ask(self, question, model):
        """本地先检查，不向外部模型提交命中明确急症、用药调整或个人信息的提问。"""
        local = local_safety_answer(question)
        if local is not None:
            return local
        if requests is None:
            raise RuntimeError("缺少requests依赖，请安装requirements.txt")
        if not self.api_key:
            raise RuntimeError("未配置AI服务API Key")
        if model not in self.allowed_models:
            raise ValueError("不支持的模型")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("问题不能为空")

        url = f"{self.api_base}/chat/completions"
        headers = {
            'Authorization': f"Bearer {self.api_key}",
            'Content-Type': 'application/json'
        }
        system_prompt = self.build_system_prompt(question)

        payload = {
            'model': model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': question.strip()}
            ],
            'temperature': 0.2,
            'max_tokens': self.max_tokens
        }

        attempts = max(1, self.retries + 1)
        for attempt in range(attempts):
            try:
                start_ts = time.perf_counter()
                response = requests.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=(self.connect_timeout, self.read_timeout)
                )
                elapsed_ms = round((time.perf_counter() - start_ts) * 1000, 2)
                _record_external_api_timing('ai_chat', elapsed_ms, response.status_code)
                request_id = response.headers.get('X-Request-Id') or response.headers.get('x-request-id')
                if response.status_code in (401, 403):
                    self.logger.warning(
                        "AI鉴权失败: status=%s duration_ms=%s request_id=%s",
                        response.status_code,
                        elapsed_ms,
                        request_id
                    )
                    raise RuntimeError("AI鉴权失败，请检查API密钥")
                if response.status_code in (429, 500, 502, 503, 504):
                    self.logger.warning(
                        "AI服务暂不可用: status=%s duration_ms=%s request_id=%s",
                        response.status_code,
                        elapsed_ms,
                        request_id
                    )
                    if attempt < attempts - 1:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    raise RuntimeError("AI服务暂不可用")
                if response.status_code != 200:
                    self.logger.warning(
                        "AI请求失败: status=%s duration_ms=%s request_id=%s",
                        response.status_code,
                        elapsed_ms,
                        request_id
                    )
                    raise RuntimeError("AI服务暂不可用")

                try:
                    data = response.json()
                except Exception as json_error:
                    self.logger.warning(
                        "AI响应解析失败: %s status=%s duration_ms=%s request_id=%s",
                        json_error,
                        response.status_code,
                        elapsed_ms,
                        request_id
                    )
                    raise RuntimeError("AI响应解析失败")

                choices = data.get('choices', [])
                if not choices:
                    raise RuntimeError("AI返回为空")

                message = choices[0].get('message', {})
                content = message.get('content', '').strip()
                if not content:
                    raise RuntimeError("AI返回内容为空")

                return self.filter_safe_response(content, question=question)
            except requests.exceptions.Timeout as exc:
                self.logger.warning("AI请求超时: %s", exc)
                if attempt < attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError("AI请求超时") from exc
            except requests.exceptions.RequestException as exc:
                self.logger.warning("AI请求异常: %s", exc)
                if attempt < attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError("AI请求失败") from exc

    def _build_knowledge_context(self, question):
        """优先保留实际匹配的急救、用药与居家准备条目，不直接拼接提问原文。"""
        query = _compact(question)
        ranked = []
        topics = {'高温中暑与脱水急诊识别': 3, '慢病患者用药提醒': 2,
                  '补水与饮水限制': 1, '室内降温和风扇': 1, '湿热与开窗通风': 1}
        for item in self._load_knowledge_base():
            terms = [item['title'], *item['keywords'], *item['tags']]
            hits = [term for term in terms if _compact(term) in query]
            if hits:
                # 先看主题，再看匹配词数和最长短语。并列时保留文件顺序。
                rank = (topics.get(item['title'], 0), len(hits), max(map(len, hits)))
                ranked.append((rank, item))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return '\n'.join(f"- {item['title']}。{item['content']}" for _, item in ranked[:3])

    def _load_knowledge_base(self):
        """文件约数千字节，每次核对。无法确认版本时不向外部发送资料。"""
        try:
            raw = self._knowledge_path.read_bytes().replace(b'\r\n', b'\n')
        except OSError:
            raise RuntimeError('天气防护参考资料暂不可用。') from None
        if hashlib.sha256(raw).hexdigest() != self._knowledge_sha256:
            raise RuntimeError('天气防护参考资料版本待核。')
        return json.loads(raw)
