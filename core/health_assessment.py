"""个人即时筛查的问题、选项及评分规则，顺序与表单一致。"""
from typing import NamedTuple


class ScreeningOption(NamedTuple):
    label: str
    points: int


class ScreeningQuestion(NamedTuple):
    name: str
    prompt: str
    default: str
    weight: float
    options: dict[str, ScreeningOption]


SCREENING_QUESTIONS = (
    ScreeningQuestion('outdoor_exposure', '今日户外暴露情况', 'medium', 0.25, {
        'low': ScreeningOption('低,主要在室内', 15),
        'medium': ScreeningOption('中,约 1 到 3 小时', 35),
        'high': ScreeningOption('高,超过 3 小时', 60),
    }),
    ScreeningQuestion('symptom_level', '当前不适症状', 'none', 0.30, {
        'none': ScreeningOption('无明显不适', 0),
        'mild': ScreeningOption('轻微', 35),
        'moderate': ScreeningOption('中等', 70),
        'severe': ScreeningOption('明显或严重', 95),
    }),
    ScreeningQuestion('hydration', '今天的饮水情况', 'normal', 0.15, {
        'good': ScreeningOption('充足', 0),
        'normal': ScreeningOption('一般', 15),
        'poor': ScreeningOption('不足', 42),
    }),
    ScreeningQuestion('medication_adherence', '近期服药规律性', 'good', 0.20, {
        'good': ScreeningOption('规律', 0),
        'partial': ScreeningOption('偶尔漏服', 22),
        'poor': ScreeningOption('经常漏服', 45),
    }),
    ScreeningQuestion('sleep_quality', '最近睡眠质量', 'good', 0.10, {
        'good': ScreeningOption('较好', 0),
        'fair': ScreeningOption('一般', 15),
        'poor': ScreeningOption('较差', 35),
    }),
)
