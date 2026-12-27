"""都昌县 24 个公开乡镇驻地参考点，WGS84。几何位置来自项目已有公开图层。

节点数据 © OpenStreetMap contributors，ODbL 1.0。
https://www.openstreetmap.org/copyright/en
https://opendatacommons.org/licenses/odbl/1-0/
源文件和复核步骤见 docs/research/trip_reference.md。
"""
from types import MappingProxyType
from typing import NamedTuple


class ReferencePoint(NamedTuple):
    code: str
    name: str
    lon: float
    lat: float
    osm_node: int


# 地图驻地近似位置，只供选择预报参考点，不代表行政边界或有人值守。
_POINTS = (
    ReferencePoint('duchang', '都昌镇', 116.1878539, 29.2654035, 3933373184),
    ReferencePoint('zhouxi', '周溪镇', 116.3889027, 29.1846038, 5428721707),
    ReferencePoint('sanchagang', '三汊港镇', 116.4011059, 29.282078, 3933370550),
    ReferencePoint('zhongguan', '中馆镇', 116.532636, 29.383794, 3877886850),
    ReferencePoint('dasha', '大沙镇', 116.3298712, 29.264839, 3933375559),
    ReferencePoint('wanhu', '万户镇', 116.5130723, 29.2470509, 3933370549),
    ReferencePoint('nanfeng', '南峰镇', 116.562757, 29.263683, 3933370554),
    ReferencePoint('tutang', '土塘镇', 116.4164304, 29.368466, 3488358955),
    ReferencePoint('dagang', '大港镇', 116.4799419, 29.5447024, 3488358514),
    ReferencePoint('cailing', '蔡岭镇', 116.4021849, 29.4783107, 3933375567),
    ReferencePoint('xubu', '徐埠镇', 116.3147782, 29.464485, 3933375561),
    ReferencePoint('zuoli', '左里镇', 116.1980708, 29.424453, 3933375560),
    ReferencePoint('hehe', '和合乡', 116.2959451, 29.23265, 3933370556),
    ReferencePoint('yangfeng', '阳峰乡', 116.3800383, 29.2906977, 3933375569),
    ReferencePoint('xiangxi', '芗溪乡', 116.5501631, 29.241112, 3933375565),
    ReferencePoint('shishan', '狮山乡', 116.4907566, 29.3311922, 3878548241),
    ReferencePoint('mingshan', '鸣山乡', 116.4681722, 29.4198421, 3878548240),
    ReferencePoint('chunqiao', '春桥乡', 116.281642, 29.540083, 3933389438),
    ReferencePoint('sushan', '苏山乡', 116.2081587, 29.5000604, 3933375566),
    ReferencePoint('duobao', '多宝乡', 116.1271012, 29.403765, 3933375557),
    ReferencePoint('wangdun', '汪墩乡', 116.2623346, 29.3334939, 5428706697),
    ReferencePoint('xiyuan', '西源乡', 116.423725, 29.2158119, 3933375568),
    ReferencePoint('beishan', '北山乡', 116.1905569, 29.291455, 3933370552),
    ReferencePoint('dashu', '大树乡', 116.263705, 29.279065, 3933375558),
)
POINTS = MappingProxyType({point.code: point for point in _POINTS})
