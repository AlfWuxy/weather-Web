"""按单次连续涉水长度筛查静态车行往返，完整保留方向和同院约束。"""

from __future__ import annotations

from collections import defaultdict
import heapq
import math
from types import SimpleNamespace

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from .route_evidence_sources import require

SCENARIOS = ("strict", "short", "medium", "all")


def within_limit(value, scenario):
    """判断对象是一段连续的待核交叠，不能给每条 OSM 边分别套上限。"""
    require(scenario in SCENARIOS and math.isfinite(value) and value >= 0, "无效涉水情景或里程")
    return {"strict": value == 0, "short": value < 30.0, "medium": value <= 100.0, "all": True}[scenario]


def prepare(network, terminals):
    """把只经待核段的有向最短路压成一次连续交叠。

    只在能接入干段的边界节点和起终点处，允许进入或离开这一段。
    对固定入口和出口，任何绕远的纯涉水路径都不优于这条最短路。
    """
    n = network.n
    uv = network.edges
    d = network.length
    wet = network.wet
    require(
        uv.shape == (len(d), 2)
        and d.shape == wet.shape
        and wet.dtype == bool
        and np.all(np.isfinite(d))
        and (d > 0).all()
        and (uv >= 0).all()
        and (uv < n).all()
        and (uv[:, 0] != uv[:, 1]).all(),
        "有向边损坏",
    )
    # 仅作路径展开后的复核矩阵。正数为待核交叠，负数为其他段，均不参与最短路求解。
    original = csr_matrix((np.where(wet, d, -d), uv.T), shape=(n, n))
    require(original.nnz == len(d), "有向边重复")
    sparse = defaultdict(list)
    for (u, v), length in zip(uv[wet].tolist(), d[wet].tolist(), strict=True):
        sparse[u].append((v, length))
    boundary = np.intersect1d(uv[wet], np.r_[uv[~wet].ravel(), terminals])
    gates = {int(v): i + n for i, v in enumerate(boundary)}
    arcs = {}
    for root in gates:
        queue = [(0.0, root)]
        dist = {root: 0.0}
        prev = {}
        while queue:
            length, u = heapq.heappop(queue)
            if length > dist[u]:
                continue
            if u != root and u in gates:
                reverse = [u]
                while reverse[-1] != root:
                    reverse.append(prev[reverse[-1]])
                arcs[root, u] = (length, tuple(reversed(reverse)))
            for v, cost in sparse.get(u, ()):
                if length + cost < dist.get(v, math.inf):
                    dist[v] = length + cost
                    prev[v] = u
                    heapq.heappush(queue, (length + cost, v))
    return SimpleNamespace(
        n=n,
        gates=gates,
        ids=np.r_[np.arange(n), boundary],
        dry=uv[~wet],
        length=d[~wet],
        arcs=arcs,
        original=original,
    )


def build_matrix(graph, scenario, reverse):
    """每个边界点增加一个刚经过水段的到达状态，该状态不能再直接接水段。"""
    require(scenario in SCENARIOS, "未知情景")
    u, v = graph.dry.T
    if reverse:
        u, v = v, u
    gate_state = np.arange(graph.n)
    for k, state in graph.gates.items():
        gate_state[k] = state
    twin = gate_state[u] != u
    a, b, cost = [], [], []
    for (src, dst), (d, _) in graph.arcs.items():
        if within_limit(d, scenario):
            if reverse:
                src, dst = dst, src
            a.append(src)
            b.append(graph.gates[dst])
            cost.append(d)
    m = len(graph.ids)
    # 把水段的到达状态单独列出。仅通过一段正长度的普通道路后才允许重置。
    x = np.concatenate((u, gate_state[u[twin]], np.asarray(a, dtype=int)))
    y = np.concatenate((v, v[twin], np.asarray(b, dtype=int)))
    z = np.concatenate((graph.length, graph.length[twin], np.asarray(cost)))
    csr = csr_matrix((z, (x, y)), shape=(m, m))
    require(csr.nnz == len(z), "状态图中出现重复边")
    return csr, gate_state


def solve(graph, scenario, origins, targets, reverse=False):
    """正图从卫生院展开得到回程。反向有向图给出去程。终点接受两种到达状态。"""
    matrix, gate_state = build_matrix(graph, scenario, reverse)
    d, pred = dijkstra(matrix, indices=targets, directed=True, return_predecessors=True)
    use_second = d[:, gate_state[origins]] < d[:, origins]
    where = np.where(use_second, gate_state[origins], origins)
    return SimpleNamespace(
        distance=d[np.arange(len(targets))[:, None], where].T,
        final=where.T,
        pred=pred,
        reverse=reverse,
        targets=targets,
    )


def replay_paths(graph, solution, pairs, scenario):
    """把每条入选路径展开回独立有向弧，检查路段方向、里程与无重复节点。"""
    # 再次检查最长连续交叠，不能把同一路段上的两个起点分割当成重置。
    peaks = []
    for i, j in pairs:
        current = int(solution.final[i, j])
        pred = solution.pred[j]
        route = [int(graph.ids[current])]
        high = 0.0
        while current != solution.targets[j]:
            previous = int(pred[current])
            require(previous >= 0 and len(route) <= graph.n, "前驱链断开")
            if current >= graph.n:
                node = route[-1]
                key = (node, previous) if solution.reverse else (previous, node)
                length, piece = graph.arcs[key]
                high = max(high, length)
                route.extend(piece[1:] if solution.reverse else piece[-2::-1])
            else:
                route.append(int(graph.ids[previous]))
            current = previous
        require(len(set(route)) == len(route), "入选路径出现原地绕圈重置，需单独复核")
        if not solution.reverse:
            route.reverse()
        if len(route) > 1:
            signed = np.asarray(graph.original[route[:-1], route[1:]]).ravel()
            require((signed != 0).all(), "原图方向不一致")
            length = np.abs(signed).sum()
            positives = signed > 0
            cuts = np.flatnonzero(np.r_[True, positives[:-1] != positives[1:]])
            measured = np.add.reduceat(np.maximum(0.0, signed), cuts).max()
            require(abs(measured - high) < 1e-6, "原始道路上的连续交叠不一致")
        else:
            length = 0.0
        require(
            abs(length - solution.distance[i, j]) < 1e-5 and within_limit(high, scenario),
            "原始弧重放里程或阈值错误",
        )
        peaks.append(high)
    return np.asarray(peaks)


def same_facility(out, back):
    """先逐列相加再最小化，不允许去回拆到不同机构。"""
    require(
        out.ndim == 2
        and back.shape == out.shape
        and out.shape[1] > 0
        and (out >= 0).all()
        and (back >= 0).all(),
        "往返矩阵不合法",
    )
    with np.errstate(over="ignore"):
        total = out + back
    require(np.array_equal(np.isfinite(total), np.isfinite(out) & np.isfinite(back)), "往返里程溢出")
    ordered = np.sort(total, axis=1)
    usable = np.isfinite(ordered[:, 0])
    if total.shape[1] > 1:
        require(((ordered[usable, 1] - ordered[usable, 0]) > 0.001).all(), "不同机构往返里程并列，待复核")
    rows = np.flatnonzero(usable)
    return rows, np.argmin(total[rows], axis=1)


def verify_distances(network, scenario, origins, solution):
    """在未压缩图上按总距离递增出队，逐次累计连续交叠，独立复核所有有向距离。

    先到节点的状态若连续交叠也更短，就不会比后者更差。较晚到达但连续交叠
    更短的状态仍有机会通过下个路段，保留继续搜索。
    """
    require(scenario in SCENARIOS, "未知情景")
    adj = [[] for _ in range(network.n)]
    u, v = network.edges.T
    if solution.reverse:
        u, v = v, u
    for a, b, d, w in zip(u.tolist(), v.tolist(), network.length.tolist(), network.wet.tolist(), strict=True):
        adj[a].append((b, d, w))
    for j, target in enumerate(solution.targets):
        shortest = [math.inf] * network.n
        best_run = [math.inf] * network.n
        queue = [(0.0, 0.0, int(target))]
        while queue:
            total, run, k = heapq.heappop(queue)
            if run >= best_run[k]:
                continue
            best_run[k] = run
            shortest[k] = min(shortest[k], total)
            for dst, length, wet in adj[k]:
                next_run = run + length if wet else 0.0
                if next_run >= best_run[dst]:
                    continue
                if wet and (
                    scenario == "strict"
                    or (scenario == "short" and next_run >= 30)
                    or (scenario == "medium" and next_run > 100)
                ):
                    continue
                heapq.heappush(queue, (total + length, next_run, dst))
        require(
            np.allclose(np.asarray(shortest)[origins], solution.distance[:, j], rtol=0, atol=1e-6),
            "独立复核不一致",
        )
