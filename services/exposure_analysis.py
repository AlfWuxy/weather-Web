"""按日病例和天气序列计算复合暴露热图及温度滞后报告。"""
from dataclasses import dataclass
from datetime import date, timedelta

from services.analysis_statistics import build_quantile_bins, corr_with_ci, percentile, rr_with_ci

_TEMPERATURE_BINS = (-30, -10, 0, 10, 20, 30, 40, 55)
_HUMIDITY_BINS = (0, 20, 40, 60, 80, 100)


def _lag_exposure_for_date(target_date, lag_window, weather_by_date):
    temps = []
    humidities = []
    for offset in range(lag_window + 1):
        day = target_date - timedelta(days=offset)
        row = weather_by_date.get(day)
        if not row:
            return None
        temp = row.get('temperature')
        humidity = row.get('humidity')
        if temp is None or humidity is None:
            return None
        temps.append(temp)
        humidities.append(humidity)
    return {
        'temperature': sum(temps) / len(temps),
        'humidity': sum(humidities) / len(humidities)
    }


def _find_bin(value, bins):
    if value is None:
        return None
    for idx in range(len(bins) - 1):
        left = bins[idx]
        right = bins[idx + 1]
        if left <= value < right:
            return idx
    if value >= bins[-1]:
        return len(bins) - 2
    return None


def _format_bucket_label(left, right, unit):
    def fmt(num):
        if num is None:
            return '--'
        if abs(num - round(num)) < 0.05:
            return str(int(round(num)))
        return f"{num:.1f}"

    return f"{fmt(left)}~{fmt(right)}{unit}"


def _certainty_level(days, visits, ci_low, ci_high, min_days):
    if days < min_days:
        return 'insufficient'
    if ci_low is None or ci_high is None:
        return 'low'
    width = ci_high - ci_low
    if days >= max(10, min_days + 6) and visits >= 12 and width <= 1.2:
        return 'high'
    if days >= max(5, min_days + 2) and visits >= 4 and width <= 2.0:
        return 'medium'
    return 'low'


def _action_level(rr, significant, certainty, days, min_days):
    if rr is None or days < min_days:
        return '样本不足'
    if rr >= 1.6 and significant and certainty == 'high':
        return '立即行动'
    if rr >= 1.3 and (significant or certainty in {'high', 'medium'}):
        return '准备干预'
    if rr <= 0.75 and significant:
        return '观察（低风险）'
    return '观察'


def _significant(rr, low, high, days, min_days):
    return (rr is not None and days >= min_days and low is not None
            and high is not None and (low > 1 or high < 1))


def assess_signal(rr, ci_low, ci_high, days, visits, min_days):
    """同一组区间可用于原始比值或平滑后的社区信号，传入的比值决定行动。"""
    significant = _significant(rr, ci_low, ci_high, days, min_days)
    certainty = _certainty_level(days, visits, ci_low, ci_high, min_days)
    return {
        'significant': significant,
        'certainty': certainty,
        'action': _action_level(rr, significant, certainty, days, min_days),
    }


@dataclass
class _Cell:
    visits: int = 0
    days: int = 0
    expected: float = 0.0

    def add(self, visits, baseline):
        self.visits += visits
        self.expected += baseline
        self.days += 1

    def statistics(self, min_days):
        rr, low, high = rr_with_ci(self.visits, self.expected)
        return {
            'visits': self.visits, 'days': self.days,
            'rr': rr, 'ci_low': low, 'ci_high': high,
            **assess_signal(rr, low, high, self.days, self.visits, min_days),
        }


def _exposure_risks(samples, thresholds, *, min_days=None):
    """冷热阈值可以相等，同一样本此时同时进入两组。"""
    cold, heat = thresholds
    groups = {'heat': _Cell(), 'cold': _Cell()}
    for temp, visits, baseline in samples:
        if heat is not None and temp >= heat:
            groups['heat'].add(visits, baseline)
        if cold is not None and temp <= cold:
            groups['cold'].add(visits, baseline)

    result = {}
    for name, cell in groups.items():
        rr, low, high = rr_with_ci(cell.visits, cell.expected)
        result[f'{name}_rr'] = rr
        result[f'{name}_ci_low'] = low
        result[f'{name}_ci_high'] = high
        if min_days is not None:
            result[f'{name}_days'] = cell.days
            result[f'{name}_significant'] = _significant(rr, low, high, cell.days, min_days)
    return result


def _thresholds(temperatures):
    ordered = sorted(temperatures)
    return percentile(ordered, 0.1), percentile(ordered, 0.9)


def _lag_action(lag_results, min_days):
    # 相同峰值优先热暴露，同类相同峰值保留最早的滞后日。
    candidates = [
        (row[f'{kind}_rr'], label, row['lag'], row[f'{kind}_significant'])
        for kind, label in [('heat', '热暴露'), ('cold', '冷暴露')]
        for row in lag_results
        if row[f'{kind}_rr'] is not None and row[f'{kind}_days'] >= min_days
    ]
    peak_rr, peak_type, peak_lag, peak_significant = max(
        candidates, key=lambda item: item[0], default=(None, None, None, False),
    )

    if peak_rr is None:
        severity = 'Minor'
    elif peak_rr >= 2.0:
        severity = 'Extreme'
    elif peak_rr >= 1.6:
        severity = 'Severe'
    elif peak_rr >= 1.3:
        severity = 'Moderate'
    else:
        severity = 'Minor'

    if peak_rr is None:
        certainty = 'Possible'
    elif peak_significant and peak_lag == 0:
        certainty = 'Observed'
    elif peak_significant:
        certainty = 'Likely'
    else:
        certainty = 'Possible'

    if peak_lag is None:
        urgency = 'Future'
    elif peak_lag <= 2:
        urgency = 'Immediate'
    elif peak_lag <= 5:
        urgency = 'Expected'
    else:
        urgency = 'Future'

    if severity in {'Severe', 'Extreme'} and urgency in {'Immediate', 'Expected'}:
        action_text = '立即行动'
    elif severity in {'Moderate', 'Severe'}:
        action_text = '准备干预'
    else:
        action_text = '持续观察'

    return {
        'severity': severity,
        'certainty': certainty,
        'urgency': urgency,
        'action': action_text,
        'peak_type': peak_type,
        'peak_lag': peak_lag,
        'peak_rr': peak_rr
    }


@dataclass(frozen=True)
class ExposureSeries:
    """日期均为就诊地本地日期。天气允许包含分析期之前的滞后样本。"""

    start: date
    end: date
    visits: dict[date, int]
    weather: dict[date, dict]

    def _days(self):
        return [self.start + timedelta(days=i) for i in range((self.end - self.start).days + 1)]

    def _baseline(self, days):
        # 热图只传入满足温湿度窗口的日期，滞后分析传入完整日历。
        buckets: dict[tuple[int, int], list[int]] = {}
        for day in days:
            buckets.setdefault((day.month, day.weekday()), []).append(self.visits.get(day, 0))
        rates = {key: sum(values) / len(values) for key, values in buckets.items()}
        return {day: rates[day.month, day.weekday()] for day in days}

    def heatmap(self, lag_window: int, binning: str, min_days: int) -> dict:
        points = {}
        for day in self._days():
            exposure = _lag_exposure_for_date(day, lag_window, self.weather)
            if exposure is not None:
                points[day] = exposure

        temp_bins, hum_bins = _TEMPERATURE_BINS, _HUMIDITY_BINS
        if binning == 'quantile':
            temps = [point['temperature'] for point in points.values()]
            hums = [point['humidity'] for point in points.values()]
            temp_bins = build_quantile_bins(temps, len(temp_bins) - 1, temp_bins)
            hum_bins = build_quantile_bins(hums, len(hum_bins) - 1, hum_bins)
        temp_labels = _labels(temp_bins, '°C')
        hum_labels = _labels(hum_bins, '%')
        matrix = [[_Cell() for _ in hum_labels] for _ in temp_labels]
        baseline = self._baseline(points)
        for day, point in points.items():
            i = _find_bin(point['temperature'], temp_bins)
            j = _find_bin(point['humidity'], hum_bins)
            if i is not None and j is not None:
                matrix[i][j].add(self.visits.get(day, 0), baseline[day])

        counts = {'high': 0, 'medium': 0, 'low': 0, 'insufficient': 0}
        rows = []
        top = []
        max_rr = 0.0
        max_visits = 0
        for i, row in enumerate(matrix):
            cells = []
            for j, bucket in enumerate(row):
                cell = {
                    'temp_idx': i, 'hum_idx': j, 'temp_label': temp_labels[i], 'hum_label': hum_labels[j],
                    'expected': bucket.expected, 'rate': bucket.visits / bucket.days if bucket.days else None,
                    **bucket.statistics(min_days),
                }
                cells.append(cell)
                counts[cell['certainty']] += 1
                max_visits = max(max_visits, bucket.visits)
                if cell['rr'] is not None and bucket.days >= min_days:
                    max_rr = max(max_rr, cell['rr'])
                    if cell['rr'] >= 1.2:
                        top.append(cell)
            rows.append(cells)
        top.sort(key=lambda cell: (cell['rr'], cell['visits'], cell['days']), reverse=True)

        total_days = (self.end - self.start).days + 1
        total_visits = sum(self.visits.values())
        observed = {day for day in self.weather if self.start <= day <= self.end}
        return {
            'temp_labels': temp_labels, 'hum_labels': hum_labels, 'heatmap_rows': rows,
            'certainty_counts': counts, 'top_risk_cells': top[:5], 'max_visits': max_visits,
            'data_summary': {
                'total_days': total_days, 'visit_days': len(self.visits), 'total_visits': total_visits,
                'weather_days': len(observed), 'overlap_days': len(observed.intersection(self.visits)),
                'valid_exposure_days': len(points), 'missing_exposure_days': max(0, total_days - len(points)),
                'baseline_daily_rate': total_visits / len(points) if points else 0.0,
                'max_rr': max_rr, 'high_risk_cells': len(top), 'filtered_record_count': total_visits,
            },
        }

    def lag(self, max_lag: int, min_days: int) -> tuple[dict, tuple[float | None, float | None]]:
        days = self._days()
        baseline = self._baseline(days)
        first = self.start - timedelta(days=max_lag)
        temperatures = {
            day: row['temperature'] for day, row in self.weather.items()
            if first <= day <= self.end and row.get('temperature') is not None
        }
        thresholds = _thresholds(temperatures.values())
        axis = list(range(max_lag + 1))
        labels = _labels(_TEMPERATURE_BINS, '°C')
        matrix = [[_Cell() for _ in axis] for _ in labels]
        results = []
        for lag in axis:
            delay = timedelta(days=lag)
            samples = []
            for day in days:
                temp = temperatures.get(day - delay)
                if temp is None:
                    continue
                visits = self.visits.get(day, 0)
                samples.append((temp, visits, baseline[day]))
                i = _find_bin(temp, _TEMPERATURE_BINS)
                if i is not None:
                    matrix[i][lag].add(visits, baseline[day])
            corr, low, high = corr_with_ci([s[0] for s in samples], [s[1] for s in samples])
            results.append({
                'lag': lag, 'n': len(samples), 'corr': corr, 'corr_low': low, 'corr_high': high,
                **_exposure_risks(samples, thresholds, min_days=min_days),
            })

        cumulative = []
        for window in (0, 3, 7, 14, 21):
            if window > max_lag:
                break
            samples = []
            for day in days:
                values = []
                for offset in range(window + 1):
                    temp = temperatures.get(day - timedelta(days=offset))
                    if temp is None:
                        break
                    values.append(temp)
                else:
                    samples.append((sum(values) / len(values), self.visits.get(day, 0), baseline[day]))
            # 累积阈值按每个窗口的完整样本单独估计，不复用单日分位。
            cumulative.append({
                'window': window, 'sample_days': len(samples),
                **_exposure_risks(samples, _thresholds(s[0] for s in samples)),
            })

        heatmap = [
            [dict(lag=lag, temp_label=label, **cell.statistics(min_days)) for lag, cell in enumerate(row)]
            for label, row in zip(labels, matrix)
        ]
        action = _lag_action(results, min_days)
        observed = set(days).intersection(temperatures)
        total_visits = sum(self.visits.get(day, 0) for day in days)
        return {
            'lag_axis': axis, 'temp_labels': labels, 'lag_results': results, 'lag_heatmap': heatmap,
            'cumulative_results': cumulative, 'action_semantics': action,
            'data_summary': {
                'total_days': len(days), 'visit_days': len(self.visits), 'total_visits': total_visits,
                'weather_days': len(observed), 'overlap_days': len(observed.intersection(self.visits)),
                'filtered_record_count': sum(self.visits.values()),
                'overall_baseline': total_visits / len(days) if days else 0.0,
                'max_lag': max_lag, 'max_heatmap_rr': max((c['rr'] or 0.0 for row in heatmap for c in row), default=0.0),
                'peak_type': action['peak_type'], 'peak_lag': action['peak_lag'], 'peak_rr': action['peak_rr'],
            },
        }, thresholds


def _labels(edges, unit):
    return [_format_bucket_label(left, right, unit) for left, right in zip(edges, edges[1:])]
