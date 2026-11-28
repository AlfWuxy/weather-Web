"""冻结训练和线上分类的编码，使用合成数据即可验证。"""
import ast
import math
from pathlib import Path

import pytest

from services.model_features import (
    SEASON_NAMES, normalize_training_gender, nullable_training_age, season_code,
    three_disease_categories,
)
from utils.parsers import get_age_group, numeric_age_group, parse_age


def test_model_seasons_match_training_order():
    assert [season_code(i) for i in range(1, 13)] == [0, 0, 1, 1, 1, 2, 2, 2, 3, 3, 3, 0]
    assert SEASON_NAMES[season_code(None)] == '秋季'


def test_numeric_and_form_ages_keep_their_distinct_input_contracts():
    ages = [None, -1, 17.9, 18, 39, 40, 59, 60, 79.9, 80, float('nan')]
    assert list(map(numeric_age_group, ages)) == [2, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4]
    assert get_age_group('18') == 1
    with pytest.raises(TypeError):
        numeric_age_group('18')
    assert nullable_training_age(float('nan')) is None
    assert math.isnan(parse_age(float('nan')))
    assert nullable_training_age('6月') == 0


def test_training_categories_match_historical_labels():
    assert [normalize_training_gender(x) for x in ('M', '女性', '', None)] == ['男性', '女性', None, None]
    assert [three_disease_categories(x) for x in ('胃和肺', '肠', None)] == ['呼吸系统疾病', '消化系统疾病', '其他疾病']


@pytest.mark.parametrize('recipe', ['binary', 'real', 'multiclass', 'xgboost', 'optimized'])
def test_training_recipes_share_model_encodings(recipe):
    # 训练脚本导入时会读取私有样本并训练，静态检查其实际绑定。
    path = Path(__file__).resolve().parents[1] / 'services' / 'pipelines' / f'train_{recipe}_model.py'
    statements = ast.parse(path.read_text()).body
    bindings = {alias.asname or alias.name: (node.module, alias.name)
                for node in statements if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert ('services.model_features', 'season_code') in bindings.values()
    local_functions = {node.name for node in statements if isinstance(node, ast.FunctionDef)}
    if recipe == 'optimized':
        assert 'get_age_group' in local_functions
    else:
        assert bindings['get_age_group'] == ('utils.parsers', 'numeric_age_group')
        assert 'get_age_group' not in local_functions
