"""家庭、照护和社区页面共用的行动选项。仅展示站内参考，不代替当地预警。"""

from core.heat_inputs import heat_notice, outdoor_notices


def action_plan(label, weather=None):
    if label not in ('低风险', '中风险', '高风险', '极高'):
        return []
    notices = outdoor_notices(weather)
    peak = heat_notice(weather)
    # 热环境低档并不能排除其他出行限制。过冷时不引导开窗降温。
    if 'cold' in notices and not peak:
        return [
            {'id': 'layers', 'title': '先备好保暖衣物', 'detail': '按出发和回家时的气温分层穿衣。'},
            {'id': 'footing', 'title': '确认路面能走', 'detail': '留意积水和结冰，需要时改期或找人陪同。'},
            {'id': 'check_in', 'title': '约好回程和联系时间', 'detail': '把来回时间告诉家人，到家后报个平安。'},
        ]
    if label == '极高':
        return [
            {'id': 'stay_cool', 'title': '留在有降温条件的室内', 'detail': '尽量避开最热时段，先确认能在哪里凉快下来。'},
            {'id': 'contact_now', 'title': '联系照护人或邻里', 'detail': '确认今天谁方便照看，何时再次联系。'},
            {'id': 'cooling_center', 'title': '需要外出避暑时先核实', 'detail': '确认场所开放、路上能遮阳，并安排接送。'},
        ]
    if label == '高风险':
        return [
            {'id': 'stay_indoor', 'title': '尽量待在阴凉通风处', 'detail': '避开最热时段，出发前核对回程和接送。'},
            {'id': 'hydrate', 'title': '按平时医嘱安排饮水', 'detail': '需要限水或正在服用利尿药时，请向医生确认饮水量。'},
            {'id': 'check_in', 'title': '安排每日确认', 'detail': '与家人或邻里约好联系时间。'},
        ]
    if 'wind' in notices and not peak:
        return [
            {'id': 'wind', 'title': '先核对当地大风预警', 'detail': '确认路况和交通，必要时调整出行安排。'},
            {'id': 'check_in', 'title': '说好接送和回家时间', 'detail': '行程有变化时告诉家人或邻里。'},
        ]
    if label == '中风险' or peak:
        return [
            {'id': 'avoid_sun', 'title': '先看返程时段', 'detail': '若回程赶上高温，考虑提前、改期或安排接送。'},
            {'id': 'cooling', 'title': '准备遮阳和休息的地方', 'detail': '分段活动，出发前确认有阴凉处可以停留。'},
            {'id': 'watch_signs', 'title': '关注身体的感受', 'detail': '身体不适时及时求助，无需等网页评分。'},
        ]
    return [
        {'id': 'timing', 'title': '再核对一遍来回天气', 'detail': '看本地预警和沿途状况，预留返程时间。'},
        {'id': 'check_in', 'title': '确认谁能帮忙', 'detail': '有需要时提前联系家人或邻里。'},
        {'id': 'watch_signs', 'title': '先看身体的感受', 'detail': '热环境分数低不能保证出行安全。'},
    ]
