# -*- coding: utf-8 -*-
"""Shared application constants."""

GUEST_ID_PREFIX = 'guest:'

# Weather cache (minutes)
WEATHER_CACHE_TTL_MINUTES = 30

# Default city label
DEFAULT_CITY_LABEL = '都昌县'

# Profile options
RISK_TAG_OPTIONS = [
    '心脑血管敏感', '呼吸道敏感', '骨关节不适', '糖代谢关注', '睡眠情绪波动', '户外劳动者'
]
CHRONIC_OPTIONS = ['高血压', '糖尿病', '冠心病', '慢阻肺', '哮喘', '脑卒中', '关节炎']

# 风险标签与慢病同义词组映射（用于避免重复计分）
RISK_TAG_TO_CHRONIC_SYNONYMS = {
    '心脑血管敏感': frozenset({
        '高血压', '冠心病', '脑卒中', '心血管疾病', '脑卒中史', '心力衰竭', '心律失常',
    }),
    '糖代谢关注': frozenset({'糖尿病'}),
    '呼吸道敏感': frozenset({
        '慢阻肺', '哮喘', 'COPD', '慢性阻塞性肺病', '肺气肿', '支气管炎',
    }),
    '骨关节不适': frozenset({'关节炎'}),
}

# 闭合编码用药分类（14 类气候敏感核心药码 + NONE）
MEDICATION_CLASS_ORDER = (
    'MED_DIURETIC',
    'MED_RAAS',
    'MED_SGLT2I',
    'MED_METFORMIN',
    'MED_INSULIN',
    'MED_SULFONYLUREA',
    'MED_BB',
    'MED_CCB',
    'MED_ANTITHROMBOTIC',
    'MED_ANTICHOLINERGIC',
    'MED_PSYCHOTROPIC',
    'MED_INHALER',
    'MED_NSAID',
    'MED_NITRO_THYROID',
    'NONE',
)
MEDICATION_CLASS_CODES = frozenset(MEDICATION_CLASS_ORDER)
MEDICATION_CLASS_LABELS = {
    'MED_DIURETIC': '利尿剂（排钠/利尿降压）',
    'MED_RAAS': 'ACEI/ARB 类降压药（普利/沙坦）',
    'MED_SGLT2I': 'SGLT2 抑制剂（列净类降糖/护心肾）',
    'MED_METFORMIN': '二甲双胍',
    'MED_INSULIN': '胰岛素（需防高温失活/防冻与低血糖）',
    'MED_SULFONYLUREA': '磺脲类降糖药（格列类）',
    'MED_BB': 'β 受体阻滞剂（洛尔类）',
    'MED_CCB': '钙通道阻滞剂（地平类）',
    'MED_ANTITHROMBOTIC': '抗栓/抗凝药（阿司匹林/氯吡格雷/抗凝药）',
    'MED_ANTICHOLINERGIC': '抗胆碱能/抗组胺/解痉药（注意排汗受抑）',
    'MED_PSYCHOTROPIC': '精神神经系统用药（抗抑郁/抗精神病/镇静）',
    'MED_INHALER': '吸入支气管扩张剂/ICS（慢阻肺/哮喘雾化吸入）',
    'MED_NSAID': '非甾体抗炎镇痛药（布洛芬/塞来昔布等）',
    'MED_NITRO_THYROID': '硝酸甘油或左甲状腺素（高温/潮湿易降解）',
    'NONE': '暂无上述长期用药',
}
THERMOLABILE_MEDICATION_CODES = frozenset({
    'MED_INSULIN',
    'MED_INHALER',
    'MED_NITRO_THYROID',
})

# 药物储运环境闭合码
MED_STORAGE_ENV_CODES = frozenset({
    'ac_room',
    'cool_shaded',
    'evap_clay_pot',
    'uncooled_high_heat',
    'unheated_frost_risk',
    'unknown',
})
MED_STORAGE_ENV_LABELS = {
    'ac_room': '空调温控房间或家用冷藏条件',
    'cool_shaded': '阴凉避光通风处（无空调）',
    'evap_clay_pot': '蒸发降温罐/水冷储存（高湿环境降温效能受限）',
    'uncooled_high_heat': '无降温高热居室（夏季易超 30°C）',
    'unheated_frost_risk': '无取暖近零度居室（冬季防冻风险）',
    'unknown': '暂未确认储药环境',
}

# 常备余药缓冲闭合码
MED_SUPPLY_BUFFER_CODES = frozenset({
    'ge_14d',
    '7_to_13d',
    'lt_7d',
    'unknown',
})
MED_SUPPLY_BUFFER_LABELS = {
    'ge_14d': '常备药余量 ≥ 14 天',
    '7_to_13d': '常备药余量 7–13 天',
    'lt_7d': '常备药余量不足 7 天',
    'unknown': '暂未确认余药天数',
}

# 季节前医嘱复核状态闭合码
MED_CLIMATE_REVIEW_CODES = frozenset({
    'reviewed_within_90d',
    'pending_review',
    'unknown',
})
MED_CLIMATE_REVIEW_LABELS = {
    'reviewed_within_90d': '近 90 天内已由医师或药师复核用药',
    'pending_review': '待入夏/入冬前由医师或药师复核药单',
    'unknown': '暂未确认复核状态',
}

# 居家制冷微环境闭合码
INDOOR_COOLING_CODES = frozenset({
    'ac_available',
    'fan_only',
    'evap_or_shade',
    'none',
    'unknown',
})
INDOOR_COOLING_LABELS = {
    'ac_available': '室内有空调可用',
    'fan_only': '仅电风扇通风',
    'evap_or_shade': '仅遮阳/冷水湿敷条件',
    'none': '无降温设备',
    'unknown': '暂未确认制冷条件',
}

# 居家取暖微环境闭合码
INDOOR_HEATING_CODES = frozenset({
    'central_or_ac',
    'electric_heater',
    'brazier_or_coal',
    'none',
    'unknown',
})
INDOOR_HEATING_LABELS = {
    'central_or_ac': '空调制热或集中供暖',
    'electric_heater': '电取暖器/局部取暖',
    'brazier_or_coal': '炭盆或明火取暖（需警示通风防一氧化碳）',
    'none': '无主动取暖设备',
    'unknown': '暂未确认取暖条件',
}
