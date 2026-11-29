"""训练与在线分类共同使用的特征编码。"""
from utils.parsers import parse_age

SEASON_NAMES = ('冬季', '春季', '夏季', '秋季')
AGE_GROUP_NAMES = (
    '未成年人(0-17岁)', '青年人(18-39岁)', '中年人(40-59岁)',
    '老年人(60-79岁)', '高龄老人(80岁以上)',
)


def nullable_training_age(value):
    """二分类与真实数据训练过滤表格缺失值，其他训练配方保留 NaN。"""
    from pandas import isna

    return None if isna(value) else parse_age(value)


def season_code(month):
    if month in [12, 1, 2]:
        return 0
    elif month in [3, 4, 5]:
        return 1
    elif month in [6, 7, 8]:
        return 2
    else:
        return 3


def normalize_training_gender(value):
    value = str(value).strip()
    if value in ['男', '男性', 'M', 'm', 'male', 'Male']:
        return '男性'
    if value in ['女', '女性', 'F', 'f', 'female', 'Female']:
        return '女性'
    return None


def three_disease_categories(disease):
    disease = str(disease)
    if '呼吸' in disease or '支气管' in disease or '肺' in disease or '咳' in disease:
        return '呼吸系统疾病'
    elif '胃' in disease or '肠' in disease or '消化' in disease:
        return '消化系统疾病'
    else:
        return '其他疾病'
