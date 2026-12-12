"""都昌历史地表热对照。三项正秩几何合成与连续权重范围检查，限离线构建使用。"""
from __future__ import annotations

import math
from itertools import groupby
from operator import gt, lt

BUDGETS = (50, 100, 200)
# 权重各在 20% 至 50%，且总和为 1。用同一分母 30 表示六边形的顶点和中心。
CENTER = (10, 10, 10)
VERTICES = ((6, 9, 15), (9, 6, 15), (15, 6, 9), (15, 9, 6), (9, 15, 6), (6, 15, 9))
DEPTH = 10


def require(value, message):
    if not value:
        raise ValueError(message)


def twice_rank(values):
    """升序平均秩的两倍。并列块首、末名相加，除以 2n 才是站内的秩百分位。"""
    require(len(values) > 1 and all(type(v) in (int, float) and math.isfinite(v) for v in values),
            "用于排序的指标不完整")
    require(min(values) != max(values), "常数列无法区分网格")
    order = sorted(range(len(values)), key=values.__getitem__)
    out = [0] * len(order)
    end = 0
    for _, block in groupby(order, key=values.__getitem__):
        members = list(block)
        start = end + 1
        end += len(members)
        for i in members:
            out[i] = start + end
    return out


def validate_ranks(column):
    """同值名次必须成块出现，并且等于首末名次之和。全并列仅用于单独的边界检验。"""
    require(len(column) > 1 and all(type(v) is int for v in column), "两倍秩须为整数")
    end = 0
    for value, block in groupby(sorted(column)):
        start = end + 1
        end += sum(1 for _ in block)
        require(value == start + end, "并列平均秩与可比格数不符")


def paired_rank(first, second):
    """两个等权分量用整数秩相加后重排，避免浮点舍入切断并列。"""
    validate_ranks(first)
    validate_ranks(second)
    return twice_rank([a + b for a, b in zip(first, second, strict=True)])


def _masks(values):
    """每个整数用第 i 位表示第 i 格，便于求多个顶点严格胜负集合的交集。"""
    n = len(values)
    order = sorted(range(n), key=values.__getitem__, reverse=True)
    above, below = [0] * n, [0] * n
    earlier = 0
    whole = (1 << n) - 1
    for _, block in groupby(order, key=values.__getitem__):
        members = list(block)
        for i in members:
            above[i] = earlier
        for i in members:
            earlier |= 1 << i
        for i in members:
            below[i] = whole ^ earlier
    return above, below


def _subset(columns, indices):
    return tuple([col[i] for i in indices] for col in columns)


def _multiply(a, b):
    return [x * y for x, y in zip(a, b, strict=True)]


def _refine(columns, need, favorable, depth):
    """首行为待判网格。检查在整个小三角形内能否保持至少 need 项严格有利比较。"""
    for col in columns:
        # 即使把所有并列判给本格仍不足，当前顶点即为换榜证据。
        if sum(favorable(x, col[0]) for x in col) >= len(col) - need:
            return "V"

    active = [0]
    for i in range(1, len(columns[0])):
        if all(favorable(col[0], col[i]) for col in columns):
            need -= 1
        elif not all(favorable(col[i], col[0]) for col in columns):
            active.append(i)
    if need <= 0:
        return ""
    if not depth:
        return "?"

    # 只递归尚不确定的对手。中点的分子是两顶点分子的乘积，原顶点自乘保持相同分母。
    a, b, c = _subset(columns, active)
    ab, ac, bc = _multiply(a, b), _multiply(a, c), _multiply(b, c)
    unknown = ""
    children = ((_multiply(a, a), ab, ac), (_multiply(b, b), ab, bc),
                (_multiply(c, c), ac, bc), (ab, ac, bc))
    for triangle in children:
        result = _refine(triangle, need, favorable, depth-1)
        if result == "V":
            return result
        unknown = unknown or result
    return unknown


def _membership(i, k, values, above, below, depth):
    n = len(values[0])
    # 必入要严格胜过至少 n-k 格。必出要有至少 k 格严格高于本格。
    if any(mask[i].bit_count() >= n-k for mask in below):
        status, required, favorable, win, loss = "I", n-k, gt, below, above
    elif any(mask[i].bit_count() >= k for mask in above):
        status, required, favorable, win, loss = "O", k, lt, above, below
    else:
        return "?"
    if any(mask[i].bit_count() >= n-required for mask in loss):
        return "V"
    for a in range(1, 7):
        b = a % 6 + 1
        fixed = win[0][i] & win[a][i] & win[b][i]
        need = required - fixed.bit_count()
        if need <= 0:
            continue
        if not depth:
            status = "?"
            continue
        impossible = loss[0][i] & loss[a][i] & loss[b][i]
        remaining = ((1 << n) - 1) ^ (fixed | impossible | (1 << i))
        indices = [i]
        while remaining:
            indices.append((remaining & -remaining).bit_length() - 1)
            remaining &= remaining - 1
        triangle = _subset((values[0], values[a], values[b]), indices)
        evidence = _refine(triangle, need, favorable, depth)
        if evidence == "V":
            return evidence
        status = evidence or status
    return status


def certify(triples, budgets=BUDGETS, depth=DEPTH):
    """I 必入、O 必出、V 已见切换、? 未定。各自是对连续权重的判断，不估计概率。

    任意两格的对数分差关于权重是线性的。一个三角形的三个顶点都严格成立的
    两两比较，在整个三角形内也成立。取中心和相邻端点组成六个三角形。
    未决处继续等分。并列跨线时，保证须对所有并列次序成立。
    """
    n = len(triples)
    budgets = tuple(budgets)
    require(type(depth) is int and 0 <= depth <= DEPTH, "细分深度错误")
    require(budgets and all(type(k) is int and 0 < k < n for k in budgets), "核查格数错误")
    require(all(len(row) == 3 for row in triples), "三项须为有效的两倍秩")
    for column in zip(*triples, strict=True):
        validate_ranks(column)
    # 全部顶点同分母。用任意精度整数幂直接比较，避免溢出或浮点打破并列。
    values = [[h**a * p**b * v**c for h, p, v in triples] for a, b, c in (CENTER, *VERTICES)]
    above, below = zip(*(_masks(col) for col in values), strict=True)
    return {
        str(k): "".join(_membership(i, k, values, above, below, depth) for i in range(n))
        for k in budgets
    }


def scenario(ids, h, p, v):
    """导出完整的等权位置与并列切点。按格号稳定截取恰好 K 格只用于对照。"""
    triples = list(zip(h, p, v, strict=True))
    require(len(ids) == len(set(ids)) == len(triples), "网格重复或缺项")
    values = [math.prod(row) for row in triples]
    order = sorted(range(len(ids)), key=lambda j: (-values[j], ids[j]))
    position = [0] * len(order)
    for index, i in enumerate(order, 1):
        position[i] = index
    ties = {}
    for k in BUDGETS:
        cutoff = values[order[k-1]]
        ties[str(k)] = [1 + sum(v > cutoff for v in values), sum(v >= cutoff for v in values)]
    return {"position": position, "cut": ties, "weight_check": certify(triples)}
