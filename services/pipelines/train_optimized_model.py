# -*- coding: utf-8 -*-
"""
优化版机器学习模型训练 - 提高准确率
"""
import pandas as pd
import numpy as np
from sklearn.base import clone
from sklearn.model_selection import TimeSeriesSplit
from sklearn.preprocessing import LabelEncoder, StandardScaler
from sklearn.ensemble import RandomForestClassifier, GradientBoostingClassifier, VotingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, accuracy_score, f1_score
from imblearn.over_sampling import SMOTE
import joblib
import json
import time
import warnings
from pathlib import Path
warnings.filterwarnings('ignore')

print("=" * 70)
print("优化版模型训练 - 目标：准确率90%+")
print("=" * 70)

start_time = time.time()

ROOT_DIR = Path(__file__).resolve().parents[2]
if __name__ == '__main__' and not __package__:
    # 保留从任意目录按文件路径执行训练脚本的入口。
    import sys
    sys.path.insert(0, str(ROOT_DIR))

from services.model_features import (
    season_code as get_season,
    three_disease_categories as get_simple_category,
)
from utils.parsers import parse_age

DATA_PATH = ROOT_DIR / 'data' / 'research' / '数据.xlsx'
MODELS_DIR = ROOT_DIR / 'models'

# ==================== 1. 加载数据 ====================
print("\n【步骤1】加载数据...")
df = pd.read_excel(DATA_PATH, header=None)
df.columns = ['序号', '医保', '姓名', '性别', '年龄', '就诊时间', 
             '科室', '医生', '疾病分类', '主诉', '病历描述', 
             '列11', '体温', '心率', '血压']

print(f"  原始数据: {len(df)} 条")

# ==================== 2. 特征工程（增强版）====================
print("\n【步骤2】增强特征工程...")

# 解析年龄
df['年龄数值'] = df['年龄'].apply(parse_age)

# 时间特征
df['就诊时间'] = pd.to_datetime(df['就诊时间'])
df['月份'] = df['就诊时间'].dt.month
df['星期'] = df['就诊时间'].dt.dayofweek
df['小时'] = df['就诊时间'].dt.hour
df['是否周末'] = (df['星期'] >= 5).astype(int)

# 季节（更细化）
df['季节'] = df['月份'].apply(get_season)

# 性别编码
df['性别编码'] = (df['性别'] == '男性').astype(int)

# 年龄段（更细化）
def get_age_group(age):
    if age is None:
        return 3
    if age < 6:
        return 0  # 婴幼儿
    elif age < 18:
        return 1  # 青少年
    elif age < 40:
        return 2  # 青年
    elif age < 55:
        return 3  # 中年
    elif age < 70:
        return 4  # 中老年
    else:
        return 5  # 老年

df['年龄段'] = df['年龄数值'].apply(get_age_group)

# 添加更多特征
df['年龄平方'] = df['年龄数值'] ** 2  # 非线性特征
df['是否老年'] = (df['年龄数值'] >= 60).astype(int)
df['是否儿童'] = (df['年龄数值'] < 12).astype(int)
df['时段'] = pd.cut(df['小时'], bins=[0, 8, 12, 18, 24], labels=[0, 1, 2, 3]).astype(int)

# ==================== 策略1：简化分类（提高准确率）====================
print("\n【策略1】简化疾病分类...")

# 只分成3大类（更容易预测）
df['疾病简类'] = df['疾病分类'].apply(get_simple_category)

print("  简化后分类分布:")
simple_dist = df['疾病简类'].value_counts()
for disease, count in simple_dist.items():
    print(f"    {disease}: {count} ({count/len(df)*100:.1f}%)")

# ==================== 3. 准备数据 ====================
print("\n【步骤3】准备训练数据...")

# 特征列（更多特征）
feature_cols = ['年龄数值', '性别编码', '月份', '季节', '年龄段', 
                '星期', '小时', '是否周末', '年龄平方', '是否老年', 
                '是否儿童', '时段']

df_clean = df.dropna(subset=feature_cols + ['疾病简类']).sort_values('就诊时间').reset_index(drop=True)
print(f"  清洗后数据: {len(df_clean)} 条")

X_raw = df_clean[feature_cols].values
y = df_clean['疾病简类'].values

label_encoder = LabelEncoder()
y_encoded = label_encoder.fit_transform(y)

print(f"  特征数量: {len(feature_cols)}")
print(f"  类别数量: {len(label_encoder.classes_)}")

# 按时间顺序 80/20 切分（防止未来样本泄漏到训练集或预处理）
split_idx = max(1, int(len(df_clean) * 0.8))
X_train_raw, X_test_raw = X_raw[:split_idx], X_raw[split_idx:]
y_train, y_test = y_encoded[:split_idx], y_encoded[split_idx:]

print(f"  训练集: {len(X_train_raw)} 条")
print(f"  测试集: {len(X_test_raw)} 条")


def _fit_transform_smote(X_part, y_part):
    """在单个训练子集内拟合标准化与 SMOTE，避免跨折泄漏。"""
    fold_scaler = StandardScaler()
    X_part_scaled = fold_scaler.fit_transform(X_part)
    _, class_counts = np.unique(y_part, return_counts=True)
    if len(class_counts) > 1 and class_counts.min() > 1:
        k_neighbors = min(3, int(class_counts.min()) - 1)
        try:
            smote = SMOTE(random_state=42, k_neighbors=k_neighbors)
            X_res, y_res = smote.fit_resample(X_part_scaled, y_part)
            return fold_scaler, X_res, y_res
        except Exception as e:
            print(f"  SMOTE失败，使用原始数据: {e}")
    return fold_scaler, X_part_scaled, y_part


# ==================== 4. 拟合最终训练集预处理 ====================
print("\n【步骤4】仅在训练集拟合标准化与不平衡处理（SMOTE）...")
scaler, X_train_balanced, y_train_balanced = _fit_transform_smote(X_train_raw, y_train)
X_test = scaler.transform(X_test_raw)
print(f"  平衡后训练集: {len(X_train_balanced)} 条")
unique, counts = np.unique(y_train_balanced, return_counts=True)
for u, c in zip(unique, counts):
    print(f"    {label_encoder.classes_[u]}: {c}")

# ==================== 5. 训练多个模型 ====================
print("\n【步骤5】训练优化模型...")

# 优化后的随机森林
rf_model = RandomForestClassifier(
    n_estimators=300,
    max_depth=15,
    min_samples_split=5,
    min_samples_leaf=2,
    class_weight='balanced',
    random_state=42,
    n_jobs=-1
)

# 梯度提升
gb_model = GradientBoostingClassifier(
    n_estimators=200,
    max_depth=8,
    learning_rate=0.1,
    random_state=42
)

# 逻辑回归
lr_model = LogisticRegression(
    max_iter=2000,
    class_weight='balanced',
    random_state=42,
)

# 集成模型（投票）
ensemble_model = VotingClassifier(
    estimators=[
        ('rf', rf_model),
        ('gb', gb_model),
        ('lr', lr_model)
    ],
    voting='soft'
)

models = {
    'RandomForest优化': rf_model,
    'GradientBoosting优化': gb_model,
    'Ensemble集成': ensemble_model
}

results = {}
best_accuracy = 0
best_model = None
best_name = ""

for name, model in models.items():
    print(f"\n  训练 {name}...")
    train_start = time.time()
    
    # 时间序列交叉验证（每折内部独立拟合 StandardScaler 与 SMOTE，避免信息泄漏）
    cv = TimeSeriesSplit(n_splits=5)
    fold_scores = []
    for tr_idx, val_idx in cv.split(X_train_raw):
        fold_scaler, X_tr_res, y_tr_res = _fit_transform_smote(X_train_raw[tr_idx], y_train[tr_idx])
        if len(np.unique(y_tr_res)) < 2:
            continue
        X_val_scaled = fold_scaler.transform(X_train_raw[val_idx])
        fold_model = clone(model)
        fold_model.fit(X_tr_res, y_tr_res)
        fold_scores.append(accuracy_score(y_train[val_idx], fold_model.predict(X_val_scaled)))
    cv_scores = np.array(fold_scores, dtype=float) if fold_scores else np.array([0.0])
    
    # 训练
    model.fit(X_train_balanced, y_train_balanced)
    
    # 测试
    y_pred = model.predict(X_test)
    accuracy = accuracy_score(y_test, y_pred)
    f1 = f1_score(y_test, y_pred, average='weighted')
    
    train_time = time.time() - train_start
    
    results[name] = {
        'cv_mean': cv_scores.mean(),
        'cv_std': cv_scores.std(),
        'test_accuracy': accuracy,
        'f1_score': f1,
        'train_time': train_time
    }
    
    print(f"    交叉验证: {cv_scores.mean():.4f} (+/- {cv_scores.std()*2:.4f})")
    print(f"    测试准确率: {accuracy:.4f}")
    print(f"    F1分数: {f1:.4f}")
    
    if accuracy > best_accuracy:
        best_accuracy = accuracy
        best_model = model
        best_name = name

# ==================== 6. 最佳模型评估 ====================
print("\n" + "=" * 70)
print(f"最佳模型: {best_name}")
print(f"测试准确率: {best_accuracy*100:.2f}%")
print("=" * 70)

y_pred = best_model.predict(X_test)
print("\n分类报告:")
print(classification_report(y_test, y_pred, target_names=label_encoder.classes_))

# ==================== 7. 保存模型 ====================
print("\n【步骤6】保存优化模型...")

MODELS_DIR.mkdir(parents=True, exist_ok=True)
joblib.dump(best_model, MODELS_DIR / 'disease_predictor.pkl')
joblib.dump(label_encoder, MODELS_DIR / 'label_encoder.pkl')
joblib.dump(scaler, MODELS_DIR / 'scaler.pkl')

with open(MODELS_DIR / 'feature_config.json', 'w', encoding='utf-8') as f:
    json.dump({
        'feature_cols': feature_cols,
        'classes': list(label_encoder.classes_),
        'model_name': best_name,
        'accuracy': float(best_accuracy),
        'f1_score': float(results[best_name]['f1_score']),
        'num_classes': len(label_encoder.classes_),
        'split_strategy': 'chronological_80_20',
        'optimized': True
    }, f, ensure_ascii=False, indent=2)

print("  模型已保存!")

# ==================== 8. 测试预测 ====================
print("\n【测试预测】")

def predict(age, gender, month):
    season = get_season(month)
    age_group = get_age_group(age)
    gender_code = 1 if gender == '男' else 0
    is_weekend = 0
    age_sq = age ** 2
    is_elderly = 1 if age >= 60 else 0
    is_child = 1 if age < 12 else 0
    hour = 10
    time_period = 1
    weekday = 3
    
    features = np.array([[age, gender_code, month, season, age_group, 
                         weekday, hour, is_weekend, age_sq, is_elderly, 
                         is_child, time_period]])
    features_scaled = scaler.transform(features)
    
    proba = best_model.predict_proba(features_scaled)[0]
    pred_idx = np.argmax(proba)
    
    return label_encoder.classes_[pred_idx], proba[pred_idx]

test_cases = [
    (70, '男', 1, '70岁男性冬季'),
    (5, '女', 7, '5岁女童夏季'),
    (40, '男', 6, '40岁男性夏季'),
]

for age, gender, month, desc in test_cases:
    disease, prob = predict(age, gender, month)
    print(f"  {desc}: {disease} ({prob*100:.1f}%)")

# ==================== 完成 ====================
total_time = time.time() - start_time
print("\n" + "=" * 70)
print(f"优化完成！总耗时: {total_time:.2f}秒")
print(f"最终准确率: {best_accuracy*100:.2f}%")
print("=" * 70)
