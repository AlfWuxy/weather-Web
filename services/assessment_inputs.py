"""个人自评的封闭选项和前置分流。不依赖天气、档案、模型或数据库。"""
from collections.abc import Mapping
from dataclasses import dataclass


OPTIONS = {
    'symptom_level': ('none', 'mild', 'moderate', 'severe'),
    'outdoor_exposure': ('low', 'medium', 'high'),
    'hydration': ('good', 'normal', 'poor'),
    'medication_adherence': ('good', 'partial', 'poor', 'not_applicable'),
    'sleep_quality': ('good', 'fair', 'poor'),
}


@dataclass(frozen=True)
class ScreeningCheck:
    status: str
    answers: dict[str, str] | None = None


def check_screening(raw):
    """不适先显示求助信息。即使重复提交或其余四项缺答，也不被平均分盖过。"""
    if not isinstance(raw, Mapping):
        return ScreeningCheck('incomplete')
    answers = {}
    for key, allowed in OPTIONS.items():
        values = raw.getlist(key) if hasattr(raw, 'getlist') else [raw.get(key)]
        if key == 'symptom_level' and any(
            isinstance(value, str) and value.strip().lower() in ('moderate', 'severe')
            for value in values
        ):
            return ScreeningCheck('care_first')
        if len(values) == 1 and isinstance(values[0], str) and values[0] in allowed:
            answers[key] = values[0]
    if len(answers) != len(OPTIONS):
        return ScreeningCheck('incomplete', answers)
    return ScreeningCheck('complete', answers)
